# -*- coding: utf-8 -*-
"""
The qualification work queue (spec 12.2) and its runner.

An opportunity is queued for qualification when it is complete and the user
has an approved profile and search policy. The work item holds only IDs.
Its idempotency key is the exact inputs (snapshot, profile version, policy
version, prompt, schema and formula versions), so queuing the same
evaluation twice is a no-op.

Running an item:
  claim (conditional UPDATE with a lease; an expired lease can be retaken)
  -> load the exact versions -> spend.reserve() -> one model call
  -> spend.settle() -> validate evidence IDs -> deterministic scores
  -> store the assessment -> complete.
The network call happens outside any transaction. Every write after the
claim checks the lease token (fencing), so a worker whose lease expired
can't overwrite the one that took over.

Failures:
  - spend refused (AI off, no model/price, paused, budget): back to pending
    for later, the attempt not counted;
  - an API error: retry_wait with backoff, dead_letter after MAX_ATTEMPTS;
    a 4xx that would repeat (bad request, unknown model, bad key) goes
    straight to dead_letter as api_rejected;
  - an invalid answer: billed and settled, then retried the same way.
Today items run right after the request that queued them (a FastAPI
background task). The scheduled worker CLI arrives in E4.

Author:
    Mike Ryan
    MIT Licensed
"""

import hashlib
import json
import random
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import httpx
from loguru import logger
from sqlalchemy import Select, func, or_, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ...db_init import async_db
from ...db_tables import (
    CareerAssessments,
    CareerJobSnapshots,
    CareerOpportunities,
    CareerWorkItems,
)
from ...settings import settings
from ..encrypt import decrypt_text, encrypt_text
from ..module_access import ModuleUser
from . import resume_service, spend
from .job_text import MIN_DESCRIPTION_CHARS
from .opportunity_service import get_opportunity
from .policy_service import policy_store
from .profile_service import profile_store
from .qualification import (
    PROMPT_HASH,
    PROMPT_VERSION,
    PROVIDER,
    InvalidModelOutput,
    OutputLimitReached,
    build_envelope,
    call_model,
)
from .qualification_schema import (
    SCHEMA_VERSION,
    QualificationOutput,
    evidence_problems,
)
from .review_service import alert_high_priority
from .scoring import FORMULA_VERSION, eligibility, fit_score, priority

KIND_QUALIFY = "qualify"
MAX_ATTEMPTS = 3
LEASE = timedelta(minutes=5)
# After attempt 1, 2, 3 (spec 12.2), each +/-20% jitter so items that
# failed together don't all retry in the same second.
BACKOFF_MINUTES = (1, 5, 15)
SPEND_RETRY = timedelta(hours=1)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class QueueResult(StrEnum):
    QUEUED = "queued"
    ALREADY_QUEUED = "already_queued"
    ALREADY_ASSESSED = "already_assessed"
    NOT_FOUND = "not_found"
    INCOMPLETE = "incomplete"
    NO_PROFILE = "no_profile"
    NO_POLICY = "no_policy"


QUEUE_MESSAGES = {
    QueueResult.QUEUED: "Queued for assessment.",
    QueueResult.ALREADY_QUEUED: "Already queued for assessment.",
    QueueResult.ALREADY_ASSESSED: "Already assessed with your current profile and policy.",
    QueueResult.INCOMPLETE: "It can't be assessed until it's complete.",
    QueueResult.NO_PROFILE: "Approve your profile first: assessments use it.",
    QueueResult.NO_POLICY: "Approve your search policy first: assessments use it.",
}


async def _latest_snapshot(session, user_id: str, opportunity_id: str):
    result = await session.execute(
        Select(CareerJobSnapshots)
        .where(
            CareerJobSnapshots.user_id == user_id,
            CareerJobSnapshots.opportunity_id == opportunity_id,
        )
        .order_by(CareerJobSnapshots.captured_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


def _key(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


async def enqueue_qualification(
    user_id: str,
    opportunity_id: str,
    *,
    retry_failed: bool = False,
    alert: bool = True,
) -> tuple[QueueResult, str | None]:
    """
    Queues the evaluation of the opportunity's current snapshot against the
    current approved profile and policy. Returns (result, work item id).
    retry_failed=True (an explicit "assess" click) re-opens a dead item and
    makes a waiting one due now. alert=False (a feed's first, baseline run)
    assesses without raising a high-priority alert, so following a big
    board doesn't flood the dashboard (spec 8.5).
    """
    async with async_db.get_db_session() as session:
        # Ownership first: another user's opportunity is "not found" whatever
        # this user's own setup is (E0_ASSESSMENT.md section 7, I2).
        state = (
            await session.execute(
                Select(CareerOpportunities.completeness).where(
                    CareerOpportunities.user_id == user_id,
                    CareerOpportunities.pkid == opportunity_id,
                )
            )
        ).scalar_one_or_none()
    if state is None:
        return QueueResult.NOT_FOUND, None
    profile = await profile_store.active_version(user_id)
    if profile is None:
        return QueueResult.NO_PROFILE, None
    policy = await policy_store.active_version(user_id)
    if policy is None:
        return QueueResult.NO_POLICY, None

    async with async_db.get_db_session() as session:
        snapshot = await _latest_snapshot(session, user_id, opportunity_id)
        if state != "complete" or snapshot is None:
            return QueueResult.INCOMPLETE, None

        key = _key(
            snapshot.pkid,
            profile[0],
            policy[0],
            PROMPT_VERSION,
            SCHEMA_VERSION,
            FORMULA_VERSION,
        )
        now = _now()
        inserted = await session.execute(
            sqlite_insert(CareerWorkItems)
            .values(
                pkid=str(uuid.uuid4()),
                user_id=user_id,
                kind=KIND_QUALIFY,
                idempotency_key=key,
                payload_json={
                    "opportunity_id": opportunity_id,
                    "snapshot_id": snapshot.pkid,
                    "profile_version_id": profile[0],
                    "policy_version_id": policy[0],
                    "alert": alert,
                },
                state="pending",
                available_at=now,
                attempt_count=0,
            )
            .on_conflict_do_nothing(
                index_elements=["user_id", "kind", "idempotency_key"]
            )
        )
        item = (
            await session.execute(
                Select(CareerWorkItems).where(
                    CareerWorkItems.user_id == user_id,
                    CareerWorkItems.kind == KIND_QUALIFY,
                    CareerWorkItems.idempotency_key == key,
                )
            )
        ).scalar_one()
        result = QueueResult.QUEUED
        if inserted.rowcount == 0:
            if item.state == "completed":
                result = QueueResult.ALREADY_ASSESSED
            elif item.state == "dead_letter" and retry_failed:
                item.state, item.attempt_count, item.available_at = "pending", 0, now
                item.last_error_code = None
            else:
                result = QueueResult.ALREADY_QUEUED
                if retry_failed and item.state in ("pending", "retry_wait"):
                    # An explicit "assess" means now, not after the backoff.
                    item.available_at = now
                    result = QueueResult.QUEUED
        await session.commit()
        return result, item.pkid


async def _claim(user_id: str, item_id: str) -> tuple[str, dict] | None:
    """(lease token, payload) if this call won the item, else None."""
    now = _now()
    token = str(uuid.uuid4())
    async with async_db.get_db_session() as session:
        result = await session.execute(
            update(CareerWorkItems)
            .where(
                CareerWorkItems.user_id == user_id,
                CareerWorkItems.pkid == item_id,
                due_condition(now),
            )
            .values(
                state="leased",
                lease_token=token,
                lease_expires_at=now + LEASE,
                attempt_count=CareerWorkItems.attempt_count + 1,
            )
        )
        if result.rowcount != 1:
            await session.rollback()
            return None
        payload = (
            await session.execute(
                Select(CareerWorkItems.payload_json).where(
                    CareerWorkItems.user_id == user_id, CareerWorkItems.pkid == item_id
                )
            )
        ).scalar_one()
        await session.commit()
    return token, payload


async def _finish(user_id: str, item_id: str, token: str, **values) -> bool:
    """Updates the item only while this worker still holds its lease."""
    async with async_db.get_db_session() as session:
        result = await session.execute(
            update(CareerWorkItems)
            .where(
                CareerWorkItems.user_id == user_id,
                CareerWorkItems.pkid == item_id,
                CareerWorkItems.lease_token == token,
            )
            .values(lease_token=None, lease_expires_at=None, **values)
        )
        await session.commit()
        return result.rowcount == 1


def retry_delay(attempts: int) -> timedelta:
    """The wait before the next try, after `attempts` tries (1-based)."""
    minutes = BACKOFF_MINUTES[min(max(attempts, 1), len(BACKOFF_MINUTES)) - 1]
    return timedelta(minutes=minutes * random.uniform(0.8, 1.2))


def is_timeout(exc: BaseException) -> bool:
    """A timeout means the provider may still have run (and billed) the call."""
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return True
    return type(exc).__name__ == "APITimeoutError"  # openai's, without importing it


# 408 (timeout), 409 (conflict) and 429 (rate limit) can pass on a retry.
_RETRYABLE_4XX = {408, 409, 429}


def _status_code(exc: BaseException) -> int | None:
    code = getattr(exc, "status_code", None)  # openai's APIStatusError
    return code if isinstance(code, int) else None


def is_permanent(exc: BaseException) -> bool:
    """A 4xx the API will give again for the same request."""
    code = _status_code(exc)
    return code is not None and 400 <= code < 500 and code not in _RETRYABLE_4XX


def api_error_detail(exc: BaseException) -> str:
    """
    The error class, HTTP status and the API's own message, for the log.
    The message describes the request (a parameter, the model), not the
    prompt, so it's safe to log; it's capped anyway.
    """
    parts = [type(exc).__name__]
    if (code := _status_code(exc)) is not None:
        parts.append(str(code))
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    parts.append(str(message or exc)[:300])
    return " ".join(parts)


async def _retry_later(user_id: str, item_id: str, token: str, error_code: str) -> None:
    async with async_db.get_db_session() as session:
        attempts = (
            await session.execute(
                Select(CareerWorkItems.attempt_count).where(
                    CareerWorkItems.user_id == user_id, CareerWorkItems.pkid == item_id
                )
            )
        ).scalar_one()
    if attempts >= MAX_ATTEMPTS:
        await _finish(
            user_id, item_id, token, state="dead_letter", last_error_code=error_code
        )
    else:
        await _finish(
            user_id,
            item_id,
            token,
            state="retry_wait",
            available_at=_now() + retry_delay(attempts),
            last_error_code=error_code,
        )


class RunResult(StrEnum):
    ASSESSED = "assessed"
    NOT_CLAIMED = "not_claimed"  # someone else has it, or it isn't due
    WAITING_FOR_SPEND = "waiting_for_spend"
    RETRYING = "retrying"
    INPUTS_GONE = "inputs_gone"
    OUTPUT_LIMIT = "output_limit"
    API_REJECTED = "api_rejected"


async def run_item(user: ModuleUser, item_id: str) -> RunResult:
    claimed = await _claim(user.user_id, item_id)
    if claimed is None:
        return RunResult.NOT_CLAIMED
    token, payload = claimed
    uid = user.user_id

    profile = await profile_store.version_by_id(uid, payload["profile_version_id"])
    policy = await policy_store.version_by_id(uid, payload["policy_version_id"])
    detail = await get_opportunity(uid, payload["opportunity_id"])
    async with async_db.get_db_session() as session:
        snapshot = (
            await session.execute(
                Select(CareerJobSnapshots).where(
                    CareerJobSnapshots.user_id == uid,
                    CareerJobSnapshots.pkid == payload["snapshot_id"],
                )
            )
        ).scalar_one_or_none()
    if None in (profile, policy, detail, snapshot):
        await _finish(
            uid, item_id, token, state="dead_letter", last_error_code="inputs_gone"
        )
        return RunResult.INPUTS_GONE

    resumes = [
        r.version_label
        for r in await resume_service.list_resumes(uid)
        if r.approved_at and not r.retired_at
    ]
    row = detail.row
    envelope = build_envelope(
        job={
            "title": row.title,
            "company": row.company
            or ("confidential" if row.company_confidential else None),
            "location": row.location_text,
            "work_mode": row.remote_mode,
            "requisition_id": row.requisition_id,
        },
        paragraphs=snapshot.paragraphs_json,
        profile=profile,
        policy=policy,
        resume_labels=resumes,
    )

    try:
        reservation = await spend.reserve(user, "qualification", len(envelope.text))
    except spend.SpendRefused as refused:
        # Not this item's fault: put it back without counting the attempt.
        await _finish(
            uid,
            item_id,
            token,
            state="pending",
            available_at=_now() + SPEND_RETRY,
            attempt_count=CareerWorkItems.attempt_count - 1,
            last_error_code=refused.reason.value,
        )
        return RunResult.WAITING_FOR_SPEND

    try:
        answer = await call_model(
            reservation.model,
            envelope,
            reservation.max_output_tokens,
            timeout_seconds=settings.career_model_timeout_seconds,
        )
    except OutputLimitReached as cut:
        await spend.settle(reservation, cut.input_tokens, cut.output_tokens)
        logger.warning(
            f"career qualification answer was cut off at "
            f"{reservation.max_output_tokens} output tokens; not retrying"
        )
        # Every retry would be billed and cut off the same way.
        await _finish(
            uid, item_id, token, state="dead_letter", last_error_code="output_limit"
        )
        return RunResult.OUTPUT_LIMIT
    except InvalidModelOutput as bad:
        await spend.settle(reservation, bad.input_tokens, bad.output_tokens)
        logger.warning(f"career qualification answer didn't match the schema: {bad}")
        await _retry_later(uid, item_id, token, "invalid_output")
        return RunResult.RETRYING
    except Exception as exc:  # the API: network, rate limit, server error
        if is_timeout(exc):
            # Possibly billed: keep counting it, and retry (bounded) rather
            # than assume it failed (spec 12.2).
            await spend.mark_uncertain(reservation)
            logger.warning("career qualification call timed out")
            await _retry_later(uid, item_id, token, "timeout")
            return RunResult.RETRYING
        await spend.release(reservation, "api_error")
        logger.warning(f"career qualification call failed: {api_error_detail(exc)}")
        if is_permanent(exc):
            # A rejected request (bad parameter, unknown model, bad key) is
            # rejected the same way every time: retrying only hides it.
            await _finish(
                uid, item_id, token, state="dead_letter", last_error_code="api_rejected"
            )
            return RunResult.API_REJECTED
        await _retry_later(uid, item_id, token, "api_error")
        return RunResult.RETRYING
    cost = await spend.settle(reservation, answer.input_tokens, answer.output_tokens)

    problems = evidence_problems(
        answer.output, envelope.paragraph_ids, envelope.fact_ids, envelope.resume_labels
    )
    if problems:
        # Not stored: an answer citing evidence it wasn't given can't be trusted.
        logger.warning(f"career qualification evidence rejected: {problems[:3]}")
        await _retry_later(uid, item_id, token, "invalid_evidence")
        return RunResult.RETRYING

    output = answer.output
    score = fit_score(output, policy)
    elig = eligibility(
        output, profile, policy, company=row.company, remote_mode=row.remote_mode
    )
    text_len = sum(len(p["text"]) for p in snapshot.paragraphs_json)
    tier = priority(
        score,
        elig,
        policy,
        output,
        description_adequate=text_len >= MIN_DESCRIPTION_CHARS,
        description_truncated=snapshot.truncated,
    )
    evaluation_key = _key(
        snapshot.pkid,
        payload["profile_version_id"],
        payload["policy_version_id"],
        reservation.model,
        PROMPT_VERSION,
        SCHEMA_VERSION,
        FORMULA_VERSION,
    )
    async with async_db.get_db_session() as session:
        await session.execute(
            sqlite_insert(CareerAssessments)
            .values(
                pkid=str(uuid.uuid4()),
                user_id=uid,
                opportunity_id=payload["opportunity_id"],
                snapshot_id=snapshot.pkid,
                profile_version_id=payload["profile_version_id"],
                policy_version_id=payload["policy_version_id"],
                evaluation_key=evaluation_key,
                provider=PROVIDER,
                model=reservation.model,
                prompt_version=PROMPT_VERSION,
                prompt_hash=PROMPT_HASH,
                output_schema_version=SCHEMA_VERSION,
                formula_version=FORMULA_VERSION,
                encrypted_result=encrypt_text(output.model_dump_json()),
                candidate_fit=score.fit,
                fit_coverage=score.coverage,
                eligibility=elig.status,
                encrypted_eligibility_reasons=encrypt_text(
                    json.dumps(list(elig.reasons))
                ),
                priority=tier,
                input_tokens=answer.input_tokens,
                output_tokens=answer.output_tokens,
                cost_micros=cost,
                key_version=1,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "evaluation_key"])
        )
        # Same transaction: the alert exists exactly when the assessment does.
        if payload.get("alert", True):
            await alert_high_priority(
                session, uid, payload["opportunity_id"], snapshot.pkid, tier
            )
        await session.commit()
    await _finish(uid, item_id, token, state="completed", last_error_code=None)
    return RunResult.ASSESSED


def due_condition(now: datetime):
    """
    Items a worker may take now: waiting ones that are due, and leased ones
    whose lease expired (their worker crashed or was killed). Must match the
    conditions _claim() accepts.
    """
    return or_(
        (CareerWorkItems.state.in_(("pending", "retry_wait")))
        & (CareerWorkItems.available_at <= now),
        (CareerWorkItems.state == "leased") & (CareerWorkItems.lease_expires_at < now),
    )


async def due_item_ids(
    user_id: str | None = None, limit: int = 100
) -> list[tuple[str, str]]:
    """(user_id, item id) of due items, oldest first; one user's or everyone's."""
    query = Select(CareerWorkItems.user_id, CareerWorkItems.pkid).where(
        due_condition(_now())
    )
    if user_id is not None:
        query = query.where(CareerWorkItems.user_id == user_id)
    async with async_db.get_db_session() as session:
        rows = (
            await session.execute(
                query.order_by(
                    CareerWorkItems.available_at, CareerWorkItems.pkid
                ).limit(limit)
            )
        ).all()
    return [(u, i) for u, i in rows]


async def run_due_items(user: ModuleUser, limit: int = 3) -> None:
    """Runs a few of this user's due items. Errors are logged, never raised."""
    for _, item_id in await due_item_ids(user.user_id, limit):
        try:
            await run_item(user, item_id)
        except Exception:
            logger.exception("career work item failed unexpectedly")


@dataclass(frozen=True)
class QueueStatus:
    state: str
    last_error_code: str | None
    available_at: datetime


async def queue_status(user_id: str, opportunity_id: str) -> QueueStatus | None:
    """The newest work item for this opportunity, to explain a missing assessment."""
    async with async_db.get_db_session() as session:
        row = (
            await session.execute(
                Select(
                    CareerWorkItems.state,
                    CareerWorkItems.last_error_code,
                    CareerWorkItems.available_at,
                )
                .where(
                    CareerWorkItems.user_id == user_id,
                    CareerWorkItems.kind == KIND_QUALIFY,
                    func.json_extract(CareerWorkItems.payload_json, "$.opportunity_id")
                    == opportunity_id,
                )
                .order_by(CareerWorkItems.date_created.desc())
                .limit(1)
            )
        ).first()
    return QueueStatus(*row) if row else None


@dataclass(frozen=True)
class AssessmentView:
    output: QualificationOutput
    fit: int | None
    coverage: int
    eligibility: str
    reasons: list[str]
    priority: str
    model: str
    created_at: datetime
    current: bool  # made with the current snapshot, profile and policy


async def latest_assessment(user_id: str, opportunity_id: str) -> AssessmentView | None:
    """The newest assessment of this opportunity, decrypted."""
    async with async_db.get_db_session() as session:
        row = (
            await session.execute(
                Select(CareerAssessments)
                .where(
                    CareerAssessments.user_id == user_id,
                    CareerAssessments.opportunity_id == opportunity_id,
                )
                .order_by(CareerAssessments.date_created.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        snapshot = await _latest_snapshot(session, user_id, opportunity_id)
    if row is None:
        return None
    profile = await profile_store.active_version(user_id)
    policy = await policy_store.active_version(user_id)
    current = (
        snapshot is not None
        and row.snapshot_id == snapshot.pkid
        and profile is not None
        and row.profile_version_id == profile[0]
        and policy is not None
        and row.policy_version_id == policy[0]
    )
    return AssessmentView(
        output=QualificationOutput.model_validate_json(
            decrypt_text(row.encrypted_result)
        ),
        fit=row.candidate_fit,
        coverage=row.fit_coverage,
        eligibility=row.eligibility,
        reasons=json.loads(decrypt_text(row.encrypted_eligibility_reasons)),
        priority=row.priority,
        model=row.model,
        created_at=row.date_created,
        current=current,
    )


@dataclass(frozen=True)
class ScoreSummary:
    priority: str
    fit: int | None
    coverage: int


async def latest_scores(user_id: str) -> dict[str, ScoreSummary]:
    """opportunity id -> its newest assessment's scores, for the list page."""
    async with async_db.get_db_session() as session:
        rows = (
            await session.execute(
                Select(
                    CareerAssessments.opportunity_id,
                    CareerAssessments.priority,
                    CareerAssessments.candidate_fit,
                    CareerAssessments.fit_coverage,
                )
                .where(CareerAssessments.user_id == user_id)
                .order_by(CareerAssessments.date_created)
            )
        ).all()
    # Oldest first, so each opportunity ends up with its newest.
    return {opp: ScoreSummary(tier, fit, cov) for opp, tier, fit, cov in rows}
