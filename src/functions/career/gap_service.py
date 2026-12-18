# -*- coding: utf-8 -*-
"""
Fit gaps across a user's assessments (E9a, docs/career/E9_RESUME_GAPS.md).

Gap items are not stored. They are read from each open opportunity's newest
assessment every time (results are encrypted, and a re-assessment or
dismissal should change the report with no copy to keep in step). Only the
user's triage is stored: CareerGapThemes holds the decision and
CareerGapThemeTexts maps each normalized gap text to its theme.

What counts as a gap:
- a mandatory requirement whose match is not_met, partially_met or unknown;
- an education requirement the candidate doesn't meet;
- every barrier;
- a fit dimension rated 0 or 1, or with no rating (not enough evidence).
Dismissed jobs are left out. Work authorization isn't a résumé gap, so it is left out.

E9a groups items by their exact normalized text. E9b adds AI grouping: one
JSON call (spend.py, CAREER_GAP_MODEL) that sees only the loose gap texts
and existing theme labels, plus manual merge, ungroup and rename. All
queries filter on user_id.
"""

import hashlib
import json
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from loguru import logger
from sqlalchemy import Select, and_, func, update

from ...db_init import async_db
from ...db_tables import (
    CareerAssessments,
    CareerCompanies,
    CareerGapGroupingRuns,
    CareerGapThemes,
    CareerGapThemeTexts,
    CareerJobSnapshots,
    CareerOpportunities,
)
from ...settings import settings
from .. import openai_api
from ..encrypt import decrypt_text, encrypt_text
from . import spend, work_queue
from .policy_domain import FIT_DIMENSIONS
from .qualification_schema import QualificationOutput

# partial (E9e): the owner has some of it. It takes profile facts like
# have_it, and stays on the learning list like real_gap.
STATUSES = ("open", "have_it", "partial", "real_gap", "not_relevant")
HAS_EXPERIENCE = ("have_it", "partial")
TO_LEARN = ("real_gap", "partial")
NOTE_MAX = 500
EVIDENCE_MAX = 3
EVIDENCE_CHARS = 300

MATCH_LABELS = {
    "not_met": "not met",
    "partially_met": "partly met",
    "unknown": "no evidence",
}
_ASKED = {"not_met", "partially_met", "unknown"}
_SPACES = re.compile(r"\s+")


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def normalize(text: str) -> str:
    """Case, spacing and end punctuation don't make a different gap."""
    return _SPACES.sub(" ", text).strip().strip(" .;:,").casefold()


def text_hash(user_id: str, text: str) -> str:
    """Per user, so the same text can't be matched across users."""
    return hashlib.sha256(f"{user_id}\0{normalize(text)}".encode()).hexdigest()


@dataclass(frozen=True)
class GapItem:
    key: str  # text_hash of its text
    kind: str  # requirement, education, barrier, dimension
    text: str
    detail: str
    opportunity_id: str
    job_title: str
    company: str | None
    evidence: tuple[str, ...]
    assessed_at: datetime
    profile_version_id: str | None = None


@dataclass
class GapGroup:
    key: str  # text_hash of the first item's text
    label: str
    items: list[GapItem] = field(default_factory=list)
    status: str = "open"
    note: str | None = None
    reopened: bool = False
    theme_id: str | None = None
    answer: str | None = None  # E9e, the owner's own words
    analysis: dict | None = None  # E9e, the latest AI review of the answer
    analyzed_at: datetime | None = None

    @property
    def job_count(self) -> int:
        return len({i.opportunity_id for i in self.items})

    @property
    def jobs(self) -> list[GapItem]:
        """One item per job, for listing the jobs that ask for this."""
        seen: dict[str, GapItem] = {}
        for item in self.items:
            seen.setdefault(item.opportunity_id, item)
        return list(seen.values())

    @property
    def texts(self) -> list[tuple[str, str]]:
        """(key, text) for each distinct gap text in this group."""
        seen: dict[str, str] = {}
        for item in self.items:
            seen.setdefault(item.key, item.text)
        return list(seen.items())


@dataclass
class GapReport:
    jobs_assessed: int
    groups: list[GapGroup]

    def with_status(self, *statuses: str) -> list[GapGroup]:
        return [g for g in self.groups if g.status in statuses]


# --- extraction (pure) ------------------------------------------------------------


def _dimension_text(dimension: str, match: int | None) -> str:
    label = FIT_DIMENSIONS.get(dimension, (dimension, 0))[0]
    if match is None:
        return f"Not enough evidence: {label}"
    return f"Weak fit: {label}"


def extract(output: QualificationOutput) -> list[tuple[str, str, str, list[str]]]:
    """(kind, text, detail, job evidence ids) for each gap in one assessment."""
    gaps: list[tuple[str, str, str, list[str]]] = []
    req = output.job_requirements
    for item in req.mandatory_requirements:
        if item.match in _ASKED:
            gaps.append(
                (
                    "requirement",
                    item.requirement,
                    MATCH_LABELS[item.match],
                    list(item.job_evidence_ids),
                )
            )
    if req.education.candidate_meets == "not_met":
        wanted = req.education.required_discipline or req.education.classification
        gaps.append(
            (
                "education",
                f"Education: {wanted.replace('_', ' ')}",
                "not met",
                list(req.education.evidence_ids),
            )
        )
    gaps.extend(
        ("barrier", b.claim, f"barrier ({b.severity})", list(b.job_evidence_ids))
        for b in output.barriers
    )
    for dim in output.dimensions:
        if dim.match is None or dim.match <= 1:
            detail = "no rating" if dim.match is None else f"rated {dim.match} of 4"
            gaps.append(
                (
                    "dimension",
                    _dimension_text(dim.dimension, dim.match),
                    detail,
                    list(dim.job_evidence_ids),
                )
            )
    return gaps


def _evidence(paragraphs: list[dict], ids: list[str]) -> tuple[str, ...]:
    by_id = {p.get("id"): p.get("text", "") for p in paragraphs or []}
    found = [by_id[i] for i in ids if i in by_id][:EVIDENCE_MAX]
    return tuple(
        t if len(t) <= EVIDENCE_CHARS else t[: EVIDENCE_CHARS - 1].rstrip() + "…"
        for t in found
    )


# --- reading ----------------------------------------------------------------------


async def _latest_rows(user_id: str) -> list:
    """
    Newest assessment of each opportunity that isn't dismissed. A job that
    may have closed still shows what employers ask for, so it stays.
    """
    newest = (
        Select(
            CareerAssessments.opportunity_id,
            func.max(CareerAssessments.date_created).label("newest"),
        )
        .where(CareerAssessments.user_id == user_id)
        .group_by(CareerAssessments.opportunity_id)
        .subquery()
    )
    query = (
        Select(
            CareerAssessments.encrypted_result,
            CareerAssessments.date_created,
            CareerAssessments.profile_version_id,
            CareerOpportunities.pkid,
            CareerOpportunities.title,
            CareerOpportunities.company_confidential,
            CareerCompanies.display_name,
            CareerJobSnapshots.paragraphs_json,
        )
        .join(newest, newest.c.opportunity_id == CareerAssessments.opportunity_id)
        .join(
            CareerOpportunities,
            and_(
                CareerOpportunities.pkid == CareerAssessments.opportunity_id,
                CareerOpportunities.user_id == user_id,
            ),
        )
        .outerjoin(
            CareerCompanies,
            and_(
                CareerCompanies.pkid == CareerOpportunities.company_id,
                CareerCompanies.user_id == user_id,
            ),
        )
        .outerjoin(
            CareerJobSnapshots,
            and_(
                CareerJobSnapshots.pkid == CareerAssessments.snapshot_id,
                CareerJobSnapshots.user_id == user_id,
            ),
        )
        .where(
            CareerAssessments.user_id == user_id,
            CareerAssessments.date_created == newest.c.newest,
            CareerOpportunities.review_state != "dismissed",
        )
    )
    async with async_db.get_db_session() as session:
        return list((await session.execute(query)).all())


async def _themes(user_id: str) -> tuple[dict[str, str], dict[str, CareerGapThemes]]:
    """text_hash -> theme id, and theme id -> theme."""
    async with async_db.get_db_session() as session:
        texts = (
            await session.execute(
                Select(
                    CareerGapThemeTexts.text_hash, CareerGapThemeTexts.theme_id
                ).where(CareerGapThemeTexts.user_id == user_id)
            )
        ).all()
        themes = (
            (
                await session.execute(
                    Select(CareerGapThemes).where(CareerGapThemes.user_id == user_id)
                )
            )
            .scalars()
            .all()
        )
    return {t.text_hash: t.theme_id for t in texts}, {t.pkid: t for t in themes}


def _items(user_id: str, rows: list) -> dict[str, list[GapItem]]:
    """text_hash -> its items, across all rows."""
    by_hash: dict[str, list[GapItem]] = defaultdict(list)
    for row in rows:
        output = QualificationOutput.model_validate_json(
            decrypt_text(row.encrypted_result)
        )
        company = None if row.company_confidential else row.display_name
        for kind, text, detail, ids in extract(output):
            key = text_hash(user_id, text)
            by_hash[key].append(
                GapItem(
                    key=key,
                    kind=kind,
                    text=text,
                    detail=detail,
                    opportunity_id=row.pkid,
                    job_title=row.title,
                    company=company,
                    evidence=_evidence(row.paragraphs_json, ids),
                    assessed_at=row.date_created,
                    profile_version_id=row.profile_version_id,
                )
            )
    return by_hash


def _apply_theme(group: GapGroup, theme: CareerGapThemes) -> None:
    group.theme_id = theme.pkid
    group.status = theme.status
    group.note = decrypt_text(theme.encrypted_note) if theme.encrypted_note else None
    if theme.encrypted_answer:
        group.answer = decrypt_text(theme.encrypted_answer)
    if theme.encrypted_analysis:
        group.analysis = json.loads(decrypt_text(theme.encrypted_analysis))
        group.analyzed_at = theme.analyzed_at
    # A new assessment that still finds a dismissed gap brings it back.
    if theme.status == "not_relevant" and theme.decided_at is not None:
        if any(i.assessed_at > theme.decided_at for i in group.items):
            group.status = "open"
            group.reopened = True


async def gap_report(user_id: str) -> GapReport:
    rows = await _latest_rows(user_id)
    by_hash = _items(user_id, rows)
    hash_theme, themes = await _themes(user_id)

    groups: dict[str, GapGroup] = {}  # by theme id, or text hash if untriaged
    for key, items in by_hash.items():
        theme_id = hash_theme.get(key)
        group_key = theme_id or key
        group = groups.get(group_key)
        if group is None:
            label = items[0].text
            if theme_id:
                label = decrypt_text(themes[theme_id].encrypted_label)
            group = groups[group_key] = GapGroup(key=key, label=label)
        group.items.extend(items)
    # Decided themes stay listed (with 0 jobs) when no current job asks.
    for theme_id, theme in themes.items():
        if theme_id not in groups and theme.status != "open":
            key = next((h for h, t in hash_theme.items() if t == theme_id), "")
            groups[theme_id] = GapGroup(
                key=key, label=decrypt_text(theme.encrypted_label)
            )
    for theme_id, group in groups.items():
        if theme_id in themes:
            _apply_theme(group, themes[theme_id])

    ordered = sorted(groups.values(), key=lambda g: (-g.job_count, g.label.casefold()))
    return GapReport(jobs_assessed=len(rows), groups=ordered)


# --- triage -----------------------------------------------------------------------


async def set_status(
    user_id: str, key: str, status: str, note: str | None = None
) -> bool:
    """
    Records the user's decision on the gap whose text hashes to `key`.
    False when there is no such gap (not in the current report and never
    triaged), so the route can 404.
    """
    if status not in STATUSES:
        raise ValueError(status)
    note = (note or "").strip()[:NOTE_MAX] or None
    theme_id = await ensure_theme(user_id, key)
    if theme_id is None:
        return False
    async with async_db.get_db_session() as session:
        theme = await session.get(CareerGapThemes, theme_id)
        if theme is None or theme.user_id != user_id:
            return False
        theme.status = status
        theme.encrypted_note = encrypt_text(note) if note else None
        theme.decided_at = _now()
        await session.commit()
    return True


async def ensure_theme(user_id: str, key: str) -> str | None:
    """
    The theme id for the gap whose text hashes to `key`, making an open
    theme for it when it has none (a decision or an answer needs a row).
    None when there is no such gap.
    """
    hash_theme, _ = await _themes(user_id)
    if key in hash_theme:
        return hash_theme[key]
    report = await gap_report(user_id)
    group = next((g for g in report.groups if g.key == key), None)
    if group is None:
        return None
    async with async_db.get_db_session() as session:
        theme = _new_theme(user_id, group.label)
        session.add(theme)
        await session.flush()
        session.add(_map(user_id, key, theme.pkid))
        await session.commit()
        return theme.pkid


# --- manual grouping ------------------------------------------------------------


async def _theme_texts(session, user_id: str, theme_id: str) -> list:
    return list(
        (
            await session.execute(
                Select(CareerGapThemeTexts).where(
                    CareerGapThemeTexts.user_id == user_id,
                    CareerGapThemeTexts.theme_id == theme_id,
                )
            )
        )
        .scalars()
        .all()
    )


async def _drop_if_empty(session, user_id: str, theme_id: str) -> None:
    if not await _theme_texts(session, user_id, theme_id):
        theme = await session.get(CareerGapThemes, theme_id)
        if theme is not None and theme.user_id == user_id:
            await session.delete(theme)


def _new_theme(user_id: str, label: str, status: str = "open") -> CareerGapThemes:
    return CareerGapThemes(
        pkid=str(uuid.uuid4()),
        user_id=user_id,
        encrypted_label=encrypt_text(label),
        status=status,
        decided_at=None if status == "open" else _now(),
    )


def _map(user_id: str, key: str, theme_id: str) -> CareerGapThemeTexts:
    return CareerGapThemeTexts(
        pkid=str(uuid.uuid4()), user_id=user_id, text_hash=key, theme_id=theme_id
    )


async def merge(user_id: str, key: str, target_key: str) -> bool:
    """
    Moves the gap (or its whole theme) into the target gap's theme, making
    one for the target if it has none. It takes the target's status. False
    when either isn't one of this user's gaps.
    """
    if key == target_key:
        return False
    report = await gap_report(user_id)
    by_key = {k: g for g in report.groups for k, _ in g.texts}
    by_key.update({g.key: g for g in report.groups if g.key})
    source, target = by_key.get(key), by_key.get(target_key)
    if source is None or target is None or source is target:
        return False
    async with async_db.get_db_session() as session:
        target_id = target.theme_id
        if target_id is None:
            theme = _new_theme(user_id, target.label)
            session.add(theme)
            await session.flush()
            target_id = theme.pkid
            session.add(_map(user_id, target.key, target_id))
        if source.theme_id is None:
            session.add(_map(user_id, source.key, target_id))
        else:
            await _carry_answer(session, source.theme_id, target_id)
            for row in await _theme_texts(session, user_id, source.theme_id):
                row.theme_id = target_id
            await session.flush()
            await _drop_if_empty(session, user_id, source.theme_id)
        await session.commit()
    return True


async def _carry_answer(session, source_id: str, target_id: str) -> None:
    """A merged-away theme's answer moves over unless the target has one."""
    source = await session.get(CareerGapThemes, source_id)
    target = await session.get(CareerGapThemes, target_id)
    if source is None or target is None or not source.encrypted_answer:
        return
    if target.encrypted_answer:
        return
    target.encrypted_answer = source.encrypted_answer
    target.encrypted_analysis = source.encrypted_analysis
    target.analyzed_at = source.analyzed_at


async def ungroup(user_id: str, key: str) -> bool:
    """Takes one gap text out of its theme (only when others remain)."""
    async with async_db.get_db_session() as session:
        row = (
            await session.execute(
                Select(CareerGapThemeTexts).where(
                    CareerGapThemeTexts.user_id == user_id,
                    CareerGapThemeTexts.text_hash == key,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            return False
        if len(await _theme_texts(session, user_id, row.theme_id)) < 2:
            return False  # the last text: that would drop the decision too
        await session.delete(row)
        await session.commit()
    return True


async def rename(user_id: str, key: str, label: str) -> bool:
    label = _SPACES.sub(" ", label or "").strip()[:LABEL_MAX]
    hash_theme, _ = await _themes(user_id)
    theme_id = hash_theme.get(key)
    if not label or theme_id is None:
        return False
    async with async_db.get_db_session() as session:
        theme = await session.get(CareerGapThemes, theme_id)
        if theme is None or theme.user_id != user_id:
            return False
        theme.encrypted_label = encrypt_text(label)
        await session.commit()
    return True


# --- AI grouping (E9b) ------------------------------------------------------------

GROUPING_TASK = "career_gap_grouping"
GROUPING_PROMPT = (Path(__file__).parent / "prompts" / "gap_grouping_v1.txt").read_text(
    encoding="utf-8"
)
GROUPING_PROMPT_HASH = hashlib.sha256(GROUPING_PROMPT.encode("utf-8")).hexdigest()
MAX_GROUP_ITEMS = 150  # per run; the rest wait for the next one
LABEL_MAX = 120
RUN_STALE = timedelta(minutes=10)  # a "running" row older than this is abandoned


@dataclass(frozen=True)
class GroupingInput:
    payload: str  # what the model sees: gap texts and theme labels only
    gaps: dict[str, str]  # "g1" -> text_hash
    themes: dict[str, str]  # "t1" -> theme id


def grouping_input(report: GapReport) -> GroupingInput:
    """
    Untriaged open gaps, plus every existing theme's label so new gaps can
    join one. Only gap and theme text is sent: no profile, résumé, job
    title, employer or note.
    """
    loose = [g for g in report.groups if g.theme_id is None and g.status == "open"]
    gaps = {f"g{n}": g for n, g in enumerate(loose[:MAX_GROUP_ITEMS], 1)}
    themed = [g for g in report.groups if g.theme_id is not None]
    themes = {f"t{n}": g for n, g in enumerate(themed, 1)}
    payload = json.dumps(
        {
            "gaps": [{"id": i, "text": g.label} for i, g in gaps.items()],
            "themes": [{"id": i, "label": g.label} for i, g in themes.items()],
        },
        ensure_ascii=False,
    )
    return GroupingInput(
        payload=payload,
        gaps={i: g.key for i, g in gaps.items()},
        themes={i: g.theme_id for i, g in themes.items()},
    )


def estimate_micros(input_chars: int) -> int | None:
    """Most a run could cost, or None when grouping can't run (no model/price)."""
    model = openai_api.model_for(GROUPING_TASK)
    price = settings.openai_model_prices.get(model) if model else None
    if price is None:
        return None
    tokens = spend.estimate_tokens(input_chars + len(GROUPING_PROMPT))
    return spend.cost_micros(price, tokens, settings.career_max_output_tokens)


async def call_model(model: str, payload: str, max_output_tokens: int):
    """One JSON-mode call; tests replace this."""
    return await openai_api.respond(
        GROUPING_TASK,
        instructions=GROUPING_PROMPT,
        input=payload,
        model=model,
        text_format=openai_api.JSON_OBJECT,
        max_output_tokens=max_output_tokens,
    )


Grouped = list[tuple[str | None, str | None, list[str]]]


def _theme_entry(
    entry, gap_ids: set[str], theme_ids: set[str], seen: set[str]
) -> tuple[str | None, str | None, list[str]] | None:
    if not isinstance(entry, dict):
        return None
    existing, label, ids = (
        entry.get("existing"),
        entry.get("label"),
        entry.get("gap_ids"),
    )
    if not isinstance(ids, list) or not ids or len(set(map(str, ids))) != len(ids):
        return None
    if any(not isinstance(i, str) or i not in gap_ids or i in seen for i in ids):
        return None
    seen.update(ids)
    if existing is not None:
        return (existing, None, ids) if existing in theme_ids else None
    if not isinstance(label, str) or not _SPACES.sub(" ", label).strip():
        return None
    return None, _SPACES.sub(" ", label).strip()[:LABEL_MAX], ids


def parse_grouping(text: str, gap_ids: set[str], theme_ids: set[str]) -> Grouped | None:
    """
    The model's themes, or None when the answer breaks any rule (not JSON,
    an unknown or repeated id, a gap left out, a new theme without a label).
    Rejected, not repaired.
    """
    try:
        data = json.loads(text or "")
    except ValueError:
        return None
    entries = data.get("themes") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return None
    seen: set[str] = set()
    grouped: Grouped = []
    for entry in entries:
        parsed = _theme_entry(entry, gap_ids, theme_ids, seen)
        if parsed is None:
            return None
        grouped.append(parsed)
    return grouped if seen == gap_ids else None


async def _apply_grouping(user_id: str, grouped: Grouped, given: GroupingInput) -> int:
    """
    Maps the gaps into themes. A gap alone in a new theme stays loose (its
    own text is a better label). A gap triaged while the call ran keeps
    its decision. Returns how many themes gained gaps.
    """
    hash_theme, _ = await _themes(user_id)
    changed = 0
    async with async_db.get_db_session() as session:
        for existing, label, ids in grouped:
            keys = [given.gaps[i] for i in ids if given.gaps[i] not in hash_theme]
            if not keys or (existing is None and len(keys) < 2):
                continue
            theme_id = given.themes.get(existing) if existing else None
            if theme_id is None:
                theme = _new_theme(user_id, label or "")
                session.add(theme)
                await session.flush()
                theme_id = theme.pkid
            session.add_all(_map(user_id, k, theme_id) for k in keys)
            changed += 1
        await session.commit()
    return changed


async def last_run(user_id: str) -> CareerGapGroupingRuns | None:
    async with async_db.get_db_session() as session:
        return (
            await session.execute(
                Select(CareerGapGroupingRuns)
                .where(CareerGapGroupingRuns.user_id == user_id)
                .order_by(CareerGapGroupingRuns.started_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def start_run(user_id: str) -> str | None:
    """A new run row, or None while another run of this user's is going."""
    now = _now()
    latest = await last_run(user_id)
    if (
        latest is not None
        and latest.outcome == "running"
        and latest.started_at > now - RUN_STALE
    ):
        return None
    run = CareerGapGroupingRuns(
        pkid=str(uuid.uuid4()),
        user_id=user_id,
        started_at=now,
        prompt_hash=GROUPING_PROMPT_HASH,
    )
    async with async_db.get_db_session() as session:
        session.add(run)
        await session.commit()
    return run.pkid


async def _finish(user_id: str, run_id: str, outcome: str, **values) -> None:
    async with async_db.get_db_session() as session:
        await session.execute(
            update(CareerGapGroupingRuns)
            .where(
                CareerGapGroupingRuns.pkid == run_id,
                CareerGapGroupingRuns.user_id == user_id,
            )
            .values(outcome=outcome, ended_at=_now(), **values)
        )
        await session.commit()


def _usage(response) -> tuple[int, int]:
    usage = getattr(response, "usage", None)
    return (
        getattr(usage, "input_tokens", 0) or 0,
        getattr(usage, "output_tokens", 0) or 0,
    )


async def _call(user, run_id: str, given: GroupingInput) -> str | None:
    """Reserve, call, settle. The answer's text, or None (run finished)."""
    uid = user.user_id
    try:
        reservation = await spend.reserve(
            user, "gap_grouping", len(GROUPING_PROMPT) + len(given.payload)
        )
    except spend.SpendRefused as refused:
        await _finish(uid, run_id, "refused", error_code=f"spend_{refused.reason}")
        return None
    ledger = {"model": reservation.model, "ledger_id": reservation.pkid}
    try:
        response = await call_model(
            reservation.model, given.payload, reservation.max_output_tokens
        )
    except Exception as exc:  # the API: network, rate limit, server error
        if work_queue.is_timeout(exc):
            await spend.mark_uncertain(reservation)  # possibly billed
            await _finish(uid, run_id, "timeout", **ledger)
        else:
            await spend.release(reservation, "api_error")
            logger.warning(f"career gap grouping call failed: {type(exc).__name__}")
            await _finish(uid, run_id, "api_error", error_code="api_error", **ledger)
        return None
    await spend.settle(reservation, *_usage(response))
    await _finish(uid, run_id, "running", **ledger)  # billed; still applying
    return getattr(response, "output_text", "") or ""


async def run_grouping(user, run_id: str) -> None:
    """The background run started by start_run(). Never raises."""
    uid = user.user_id
    try:
        given = grouping_input(await gap_report(uid))
        if not given.gaps:
            await _finish(uid, run_id, "succeeded")
            return
        text = await _call(user, run_id, given)
        if text is None:
            return
        grouped = parse_grouping(text, set(given.gaps), set(given.themes))
        if grouped is None:
            await _finish(uid, run_id, "invalid_output", item_count=len(given.gaps))
            return
        changed = await _apply_grouping(uid, grouped, given)
        await _finish(
            uid, run_id, "succeeded", item_count=len(given.gaps), theme_count=changed
        )
    except Exception:
        logger.exception("career gap grouping failed")
        await _finish(uid, run_id, "failed", error_code="internal")
