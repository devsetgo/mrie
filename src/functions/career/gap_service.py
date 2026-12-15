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

E9a groups items by their exact normalized text; E9b adds AI grouping. All
queries filter on user_id.
"""

import hashlib
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import Select, and_, func

from ...db_init import async_db
from ...db_tables import (
    CareerAssessments,
    CareerCompanies,
    CareerGapThemes,
    CareerGapThemeTexts,
    CareerJobSnapshots,
    CareerOpportunities,
)
from ..encrypt import decrypt_text, encrypt_text
from .policy_domain import FIT_DIMENSIONS
from .qualification_schema import QualificationOutput

STATUSES = ("open", "have_it", "real_gap", "not_relevant")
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
    kind: str  # requirement, education, barrier, dimension
    text: str
    detail: str
    opportunity_id: str
    job_title: str
    company: str | None
    evidence: tuple[str, ...]
    assessed_at: datetime


@dataclass
class GapGroup:
    key: str  # text_hash of the first item's text
    label: str
    items: list[GapItem] = field(default_factory=list)
    status: str = "open"
    note: str | None = None
    reopened: bool = False

    @property
    def job_count(self) -> int:
        return len({i.opportunity_id for i in self.items})


@dataclass
class GapReport:
    jobs_assessed: int
    groups: list[GapGroup]

    def with_status(self, status: str) -> list[GapGroup]:
        return [g for g in self.groups if g.status == status]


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
            by_hash[text_hash(user_id, text)].append(
                GapItem(
                    kind=kind,
                    text=text,
                    detail=detail,
                    opportunity_id=row.pkid,
                    job_title=row.title,
                    company=company,
                    evidence=_evidence(row.paragraphs_json, ids),
                    assessed_at=row.date_created,
                )
            )
    return by_hash


def _apply_theme(group: GapGroup, theme: CareerGapThemes) -> None:
    group.status = theme.status
    group.note = decrypt_text(theme.encrypted_note) if theme.encrypted_note else None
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
    hash_theme, _ = await _themes(user_id)
    theme_id = hash_theme.get(key)
    now = _now()
    async with async_db.get_db_session() as session:
        if theme_id is not None:
            theme = await session.get(CareerGapThemes, theme_id)
            if theme is None or theme.user_id != user_id:
                return False
            theme.status = status
            theme.encrypted_note = encrypt_text(note) if note else None
            theme.decided_at = now
            await session.commit()
            return True
        report = await gap_report(user_id)
        group = next((g for g in report.groups if g.key == key), None)
        if group is None:
            return False
        theme = CareerGapThemes(
            pkid=str(uuid.uuid4()),
            user_id=user_id,
            encrypted_label=encrypt_text(group.label),
            status=status,
            encrypted_note=encrypt_text(note) if note else None,
            decided_at=now,
        )
        session.add(theme)
        await session.flush()
        session.add(
            CareerGapThemeTexts(
                pkid=str(uuid.uuid4()),
                user_id=user_id,
                text_hash=key,
                theme_id=theme.pkid,
            )
        )
        await session.commit()
    return True
