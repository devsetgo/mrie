# -*- coding: utf-8 -*-
"""
Your answer on a fit gap, reviewed (E9e, docs/career/E9_RESUME_GAPS.md).

Not every gap is "I have this" or "I don't". The owner writes, in their own
words, what experience they have for one theme. One JSON call (spend.py,
CAREER_GAP_COACH_MODEL) reviews it: a verdict (covers / partly /
not_covered, suggesting have_it / partial / real_gap), what is still
missing, questions that would strengthen it, résumé lines to add or reword,
and facts the owner can add to the profile draft through E9c's form.

What the model sees, by the owner's decision (2026-12-18): the theme label,
the gap texts with short posting quotes, the answer, the profile's role
labels, and the default résumé's text. No job title, employer of a posting,
note or assessment result. One call per click: the owner revises the
answer and asks again; there is no chat and no transcript.

The answer and the latest review are stored encrypted on the theme. Nothing
the model says goes into the profile or the résumé without the owner
submitting it; an answer that breaks a rule is rejected, not repaired.
"""

import hashlib
import json
import math
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from loguru import logger

from ...db_init import async_db
from ...db_tables import CareerGapThemes
from ...settings import settings
from .. import openai_api
from ..encrypt import encrypt_text
from . import spend, work_queue
from .gap_facts import STATEMENT_MAX, UNIT_MAX, role_label
from .gap_resume import default_resume
from .gap_service import GapGroup, ensure_theme, gap_report
from .profile_service import profile_store

TASK = "career_gap_coaching"
PROMPT = (Path(__file__).parent / "prompts" / "gap_coaching_v1.txt").read_text(
    encoding="utf-8"
)
PROMPT_HASH = hashlib.sha256(PROMPT.encode("utf-8")).hexdigest()

ANSWER_MAX = 4000
RESUME_MAX = 30_000  # characters of résumé text sent; a résumé is far shorter
MAX_TEXTS = 20  # distinct gap texts sent for one theme
QUOTES_PER_TEXT = 2
LIST_MAX = 5
FACTS_MAX = 3
LINE_MAX = 600
SUMMARY_MAX = 1500

# verdict -> the status it suggests
VERDICTS = {"covers": "have_it", "partly": "partial", "not_covered": "real_gap"}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class Outcome(StrEnum):
    NOT_FOUND = "not_found"
    EMPTY = "answer_empty"
    SAVED = "answer_saved"
    ANALYZED = "answer_analyzed"
    REFUSED = "refused"  # the route adds the spend reason
    INVALID = "answer_invalid"
    API_ERROR = "answer_api_error"
    TIMEOUT = "answer_timeout"


def answer_hash(answer: str) -> str:
    return hashlib.sha256(answer.encode("utf-8")).hexdigest()


def clean_answer(answer: str | None) -> str:
    """Keeps paragraphs; trims each line's spacing and the whole length."""
    lines = [" ".join(line.split()) for line in (answer or "").splitlines()]
    return "\n".join(lines).strip()[:ANSWER_MAX].strip()


# --- input ------------------------------------------------------------------------


def build_input(
    group: GapGroup, answer: str, roles: list[str], resume_text: str | None
) -> str:
    asked: dict[str, dict] = {}
    for item in group.items:
        entry = asked.get(item.key)
        if entry is None:
            if len(asked) >= MAX_TEXTS:
                continue
            entry = asked[item.key] = {
                "text": item.text,
                "how_it_matched": item.detail,
                "posting_quotes": [],
            }
        for quote in item.evidence:
            quotes = entry["posting_quotes"]
            if len(quotes) < QUOTES_PER_TEXT and quote not in quotes:
                quotes.append(quote)
    if not asked:  # a decided theme no current job asks for
        asked["label"] = {
            "text": group.label,
            "how_it_matched": "",
            "posting_quotes": [],
        }
    return json.dumps(
        {
            "theme": group.label,
            "asked_for": list(asked.values()),
            "answer": answer,
            "roles": [{"id": f"r{i}", "label": label} for i, label in enumerate(roles)],
            "resume": resume_text[:RESUME_MAX] if resume_text else None,
        },
        ensure_ascii=False,
    )


# --- answer validation (pure) -----------------------------------------------------


def _line(value, limit: int = LINE_MAX) -> str | None:
    """A non-empty single-spaced string within limit, else None."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text if text and len(text) <= limit else None


def _lines(value) -> list[str] | None:
    if not isinstance(value, list) or len(value) > LIST_MAX:
        return None
    lines = [_line(v) for v in value]
    return None if any(v is None for v in lines) else lines


def _role(value, roles: list[str]) -> tuple[bool, str | None]:
    """(valid, role label or None)."""
    if value is None:
        return True, None
    if isinstance(value, str) and value.startswith("r") and value[1:].isdigit():
        index = int(value[1:])
        if index < len(roles):
            return True, roles[index]
    return False, None


def _edit(entry, roles: list[str]) -> dict | None:
    if not isinstance(entry, dict):
        return None
    current = entry.get("current")
    current = None if current is None else _line(current)
    suggested = _line(entry.get("suggested"))
    ok, role = _role(entry.get("role_id"), roles)
    if (
        suggested is None
        or not ok
        or (entry.get("current") is not None and not current)
    ):
        return None
    return {"current": current, "suggested": suggested, "role": role}


def _fact(entry, roles: list[str]) -> dict | None:
    if not isinstance(entry, dict):
        return None
    statement = _line(entry.get("statement"), STATEMENT_MAX)
    ok, role = _role(entry.get("role_id"), roles)
    value, unit = entry.get("metric_value"), entry.get("metric_unit")
    if statement is None or not ok:
        return None
    if value is not None and (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        return None
    if unit is not None and _line(unit, UNIT_MAX) is None:
        return None
    return {
        "statement": statement,
        "role": role,
        "metric_value": value,
        "metric_unit": _line(unit, UNIT_MAX) if value is not None and unit else None,
    }


def _entries(value, limit: int, parse) -> list[dict] | None:
    if not isinstance(value, list) or len(value) > limit:
        return None
    parsed = [parse(v) for v in value]
    return None if any(p is None for p in parsed) else parsed


def parse_analysis(text: str, roles: list[str]) -> dict | None:
    """
    The review, with role ids turned into the role labels they named, or
    None when the answer breaks any rule (not JSON, an unknown verdict or
    role, a list too long, a line empty or too long).
    """
    try:
        data = json.loads(text or "")
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("verdict") not in VERDICTS:
        return None
    summary = _line(data.get("summary"), SUMMARY_MAX)
    missing, questions = _lines(data.get("missing")), _lines(data.get("questions"))
    edits = _entries(data.get("resume_edits"), LIST_MAX, lambda e: _edit(e, roles))
    facts = _entries(data.get("facts"), FACTS_MAX, lambda f: _fact(f, roles))
    if None in (summary, missing, questions, edits, facts):
        return None
    return {
        "verdict": data["verdict"],
        "summary": summary,
        "missing": missing,
        "questions": questions,
        "resume_edits": edits,
        "facts": facts,
    }


# --- cost -------------------------------------------------------------------------


def estimate_micros(resume_chars: int) -> int | None:
    """Most one review could cost, or None when it can't run (no model/price)."""
    model = openai_api.model_for(TASK)
    price = settings.openai_model_prices.get(model) if model else None
    if price is None:
        return None
    # Room for a full answer and a big theme on top of the résumé.
    chars = len(PROMPT) + min(resume_chars, RESUME_MAX) + ANSWER_MAX + 6000
    tokens = spend.estimate_tokens(chars)
    return spend.cost_micros(price, tokens, settings.career_max_output_tokens)


# --- storing and calling ----------------------------------------------------------


async def _store(user_id: str, theme_id: str, **values) -> None:
    async with async_db.get_db_session() as session:
        theme = await session.get(CareerGapThemes, theme_id)
        if theme is not None and theme.user_id == user_id:
            for name, value in values.items():
                setattr(theme, name, value)
            await session.commit()


async def call_model(model: str, payload: str, max_output_tokens: int):
    """One JSON-mode call; tests replace this."""
    return await openai_api.respond(
        TASK,
        instructions=PROMPT,
        input=payload,
        model=model,
        text_format=openai_api.JSON_OBJECT,
        max_output_tokens=max_output_tokens,
    )


def _usage(response) -> tuple[int, int]:
    usage = getattr(response, "usage", None)
    return (
        getattr(usage, "input_tokens", 0) or 0,
        getattr(usage, "output_tokens", 0) or 0,
    )


async def _call(user, payload: str) -> tuple[Outcome | str, str | None]:
    """Reserve, call, settle: (outcome, the answer's text when billed)."""
    try:
        reservation = await spend.reserve(
            user, "gap_coaching", len(PROMPT) + len(payload)
        )
    except spend.SpendRefused as refused:
        return f"{Outcome.REFUSED.value}_{refused.reason.value}", None
    try:
        response = await call_model(
            reservation.model, payload, reservation.max_output_tokens
        )
    except Exception as exc:  # the API: network, rate limit, server error
        if work_queue.is_timeout(exc):
            await spend.mark_uncertain(reservation)  # possibly billed
            return Outcome.TIMEOUT, None
        await spend.release(reservation, "api_error")
        logger.warning(f"career gap coaching call failed: {type(exc).__name__}")
        return Outcome.API_ERROR, None
    await spend.settle(reservation, *_usage(response))
    return reservation.model, getattr(response, "output_text", "") or ""


async def submit(user, key: str, answer: str | None, analyze: bool) -> Outcome | str:
    """
    Saves the owner's answer on the gap's theme (making the theme when the
    gap has none), then, when asked, reviews it. A failed or refused review
    keeps the answer and the previous review. Returns an Outcome, or
    "refused_<reason>" for a spend refusal.
    """
    uid = user.user_id
    answer = clean_answer(answer)
    if not answer:
        return Outcome.EMPTY
    theme_id = await ensure_theme(uid, key)
    if theme_id is None:
        return Outcome.NOT_FOUND
    await _store(uid, theme_id, encrypted_answer=encrypt_text(answer))
    if not analyze:
        return Outcome.SAVED

    report = await gap_report(uid)
    group = next((g for g in report.groups if g.theme_id == theme_id), None)
    if group is None:
        return Outcome.NOT_FOUND
    state = await profile_store.get_state(uid)
    profile = state.draft or state.active
    roles = [role_label(r) for r in (profile.employment if profile else ())]
    resume = await default_resume(uid)
    payload = build_input(
        group, answer, roles, resume.extracted_text if resume else None
    )

    model, text = await _call(user, payload)
    if text is None:
        return model
    analysis = parse_analysis(text, roles)
    if analysis is None:
        return Outcome.INVALID
    analysis.update(
        resume_label=resume.version_label if resume else None,
        answer_hash=answer_hash(answer),
        model=model,
        prompt_hash=PROMPT_HASH,
    )
    await _store(
        uid,
        theme_id,
        encrypted_analysis=encrypt_text(json.dumps(analysis, ensure_ascii=False)),
        analyzed_at=_now(),
    )
    return Outcome.ANALYZED
