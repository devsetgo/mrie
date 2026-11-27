# -*- coding: utf-8 -*-
"""
Applications the user made themselves (FR-07): record one, move it through
stages, and keep a timeline of interviews, calls, follow-ups and notes.

Nothing here contacts anyone or submits anything (AC-37); it's a record.
Every change and its event are written in one transaction (AC-26). Stages
can move in any direction (real hiring isn't linear, and corrections
happen), and each move is an event. A vacancy closing never changes an
application.

Every function takes the user_id from the route's ModuleUser and filters on
it, the résumé and opportunity included (E0_ASSESSMENT.md section 7).

Author:
    Mike Ryan
    MIT Licensed
"""

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import Select, func, update

from ...db_init import async_db
from ...db_tables import (
    CareerApplications,
    CareerCompanies,
    CareerEvents,
    CareerOpportunities,
    CareerResumes,
)
from ..encrypt import decrypt_text, encrypt_text

STAGES = {
    "draft": "Not submitted yet",
    "submitted": "Submitted",
    "recruiter_screen": "Recruiter screen",
    "interviewing": "Interviewing",
    "offer": "Offer",
    "accepted": "Accepted",
    "declined": "Declined",
    "rejected": "Rejected",
    "withdrawn": "Withdrawn",
    "no_response": "No response",
}
CLOSED_STAGES = {"accepted", "declined", "rejected", "withdrawn", "no_response"}
CHANNELS = {
    "direct": "Applied directly",
    "referral": "Referral",
    "recruiter": "Recruiter",
    "other": "Other",
}
EVENT_KINDS = {
    "interview": "Interview",
    "call": "Call",
    "follow_up": "Follow-up",
    "note": "Note",
}
MAX_TEXT = 2000


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _enc(text: str | None) -> bytes | None:
    text = (text or "").strip()[:MAX_TEXT]
    return encrypt_text(text) if text else None


def _dec(token: bytes | None) -> str | None:
    return decrypt_text(token) if token is not None else None


def _event(user_id, opportunity_id, application_id, event_type, event_at, details):
    return CareerEvents(
        pkid=str(uuid.uuid4()),
        user_id=user_id,
        opportunity_id=opportunity_id,
        application_id=application_id,
        event_type=event_type,
        event_at=event_at,
        encrypted_details=encrypt_text(json.dumps(details)),
        key_version=1,
    )


class RecordResult(StrEnum):
    DONE = "done"
    NOT_FOUND = "not_found"
    RESUME_NOT_APPROVED = "resume_not_approved"
    ALREADY_APPLIED = "already_applied"
    REASON_REQUIRED = "reason_required"


@dataclass(frozen=True)
class NewApplication:
    resume_id: str | None
    submitted_at: datetime | None  # None = not submitted yet (draft)
    channel: str
    confirmation: str | None = None
    notes: str | None = None
    next_followup_at: datetime | None = None
    another_attempt: bool = False
    attempt_reason: str | None = None


async def approved_resumes(user_id: str) -> list[tuple[str, str, bool]]:
    """(pkid, label, is_default) of résumés that can be recorded as sent."""
    async with async_db.get_db_session() as session:
        rows = (
            await session.execute(
                Select(
                    CareerResumes.pkid,
                    CareerResumes.version_label,
                    CareerResumes.is_default,
                )
                .where(
                    CareerResumes.user_id == user_id,
                    CareerResumes.approved_at.is_not(None),
                    CareerResumes.retired_at.is_(None),
                )
                .order_by(CareerResumes.is_default.desc(), CareerResumes.version_label)
            )
        ).all()
    return [tuple(r) for r in rows]


async def record_application(
    user_id: str, opportunity_id: str, new: NewApplication
) -> tuple[RecordResult, str | None]:
    """Creates the application and its first event. Returns (result, application id)."""
    async with async_db.get_db_session() as session:
        found = (
            await session.execute(
                Select(CareerOpportunities.pkid).where(
                    CareerOpportunities.user_id == user_id,
                    CareerOpportunities.pkid == opportunity_id,
                )
            )
        ).scalar_one_or_none()
        if found is None:
            return RecordResult.NOT_FOUND, None
        if new.resume_id is not None:
            resume_ok = (
                await session.execute(
                    Select(CareerResumes.pkid).where(
                        CareerResumes.user_id == user_id,
                        CareerResumes.pkid == new.resume_id,
                        CareerResumes.approved_at.is_not(None),
                        CareerResumes.retired_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if resume_ok is None:
                return RecordResult.RESUME_NOT_APPROVED, None
        latest = (
            await session.execute(
                Select(func.max(CareerApplications.attempt_no)).where(
                    CareerApplications.user_id == user_id,
                    CareerApplications.opportunity_id == opportunity_id,
                )
            )
        ).scalar_one()
        reason = (new.attempt_reason or "").strip()[:MAX_TEXT] or None
        if latest is not None:
            if not new.another_attempt:
                return RecordResult.ALREADY_APPLIED, None
            if not reason:
                return RecordResult.REASON_REQUIRED, None
        stage = "submitted" if new.submitted_at else "draft"
        pkid = str(uuid.uuid4())
        now = _now()
        session.add(
            CareerApplications(
                pkid=pkid,
                user_id=user_id,
                opportunity_id=opportunity_id,
                attempt_no=(latest or 0) + 1,
                resume_id=new.resume_id,
                submitted_at=new.submitted_at,
                stage=stage,
                channel=new.channel if new.channel in CHANNELS else "other",
                encrypted_confirmation=_enc(new.confirmation),
                encrypted_notes=_enc(new.notes),
                next_followup_at=new.next_followup_at,
                revision=1,
                key_version=1,
            )
        )
        session.add(
            _event(
                user_id,
                opportunity_id,
                pkid,
                "stage",
                new.submitted_at or now,
                {"from": None, "to": stage, "note": reason},
            )
        )
        await session.commit()
    return RecordResult.DONE, pkid


class StageResult(StrEnum):
    DONE = "done"
    UNCHANGED = "unchanged"
    STALE = "stale"  # changed in another tab since this page was loaded
    NOT_FOUND = "not_found"
    BAD_STAGE = "bad_stage"


async def set_stage(
    user_id: str,
    application_id: str,
    stage: str,
    expected_revision: int,
    note: str | None = None,
    event_at: datetime | None = None,
) -> StageResult:
    if stage not in STAGES:
        return StageResult.BAD_STAGE
    async with async_db.get_db_session() as session:
        row = (
            await session.execute(
                Select(CareerApplications).where(
                    CareerApplications.user_id == user_id,
                    CareerApplications.pkid == application_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            return StageResult.NOT_FOUND
        if row.stage == stage:
            return StageResult.UNCHANGED
        before = row.stage
        when = event_at or _now()
        values = {
            "stage": stage,
            "revision": CareerApplications.revision + 1,
            "closed_at": when if stage in CLOSED_STAGES else None,
        }
        if stage != "draft" and row.submitted_at is None:
            values["submitted_at"] = when
        result = await session.execute(
            update(CareerApplications)
            .where(
                CareerApplications.user_id == user_id,
                CareerApplications.pkid == application_id,
                CareerApplications.revision == expected_revision,
            )
            .values(**values)
        )
        if result.rowcount != 1:
            await session.rollback()
            return StageResult.STALE
        session.add(
            _event(
                user_id,
                row.opportunity_id,
                application_id,
                "stage",
                when,
                {
                    "from": before,
                    "to": stage,
                    "note": (note or "").strip()[:MAX_TEXT] or None,
                },
            )
        )
        await session.commit()
    return StageResult.DONE


async def add_event(
    user_id: str,
    application_id: str,
    kind: str,
    event_at: datetime,
    summary: str | None,
    with_whom: str | None = None,
    next_followup_at: datetime | None = None,
    clear_followup: bool = False,
) -> bool:
    """Records an interview, call, follow-up or note. False if not found."""
    if kind not in EVENT_KINDS:
        return False
    async with async_db.get_db_session() as session:
        row = (
            await session.execute(
                Select(CareerApplications).where(
                    CareerApplications.user_id == user_id,
                    CareerApplications.pkid == application_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            return False
        session.add(
            _event(
                user_id,
                row.opportunity_id,
                application_id,
                kind,
                event_at,
                {
                    "summary": (summary or "").strip()[:MAX_TEXT] or None,
                    "with": (with_whom or "").strip()[:200] or None,
                },
            )
        )
        if next_followup_at is not None:
            row.next_followup_at = next_followup_at
        elif clear_followup:
            row.next_followup_at = None
        await session.commit()
    return True


# --- reads -------------------------------------------------------------------


@dataclass(frozen=True)
class ApplicationRow:
    pkid: str
    opportunity_id: str
    title: str
    company: str | None
    attempt_no: int
    stage: str
    channel: str
    submitted_at: datetime | None
    next_followup_at: datetime | None
    resume_label: str | None
    revision: int


def _rows_query(user_id: str):
    return (
        Select(
            CareerApplications.pkid,
            CareerApplications.opportunity_id,
            CareerOpportunities.title,
            CareerCompanies.display_name,
            CareerApplications.attempt_no,
            CareerApplications.stage,
            CareerApplications.channel,
            CareerApplications.submitted_at,
            CareerApplications.next_followup_at,
            CareerResumes.version_label,
            CareerApplications.revision,
        )
        .join(
            CareerOpportunities,
            (CareerOpportunities.pkid == CareerApplications.opportunity_id)
            & (CareerOpportunities.user_id == user_id),
        )
        .outerjoin(
            CareerCompanies,
            (CareerCompanies.pkid == CareerOpportunities.company_id)
            & (CareerCompanies.user_id == user_id),
        )
        .outerjoin(
            CareerResumes,
            (CareerResumes.pkid == CareerApplications.resume_id)
            & (CareerResumes.user_id == user_id),
        )
        .where(CareerApplications.user_id == user_id)
    )


async def list_applications(user_id: str) -> list[ApplicationRow]:
    """Open ones first (by next follow-up), then closed ones (newest first)."""
    async with async_db.get_db_session() as session:
        rows = (await session.execute(_rows_query(user_id))).all()
    apps = [ApplicationRow(*r) for r in rows]
    far = datetime.max
    open_ = sorted(
        (a for a in apps if a.stage not in CLOSED_STAGES),
        key=lambda a: (a.next_followup_at or far, a.title),
    )
    closed = sorted(
        (a for a in apps if a.stage in CLOSED_STAGES),
        key=lambda a: a.submitted_at or datetime.min,
        reverse=True,
    )
    return open_ + closed


async def for_opportunity(user_id: str, opportunity_id: str) -> list[ApplicationRow]:
    async with async_db.get_db_session() as session:
        rows = (
            await session.execute(
                _rows_query(user_id)
                .where(CareerApplications.opportunity_id == opportunity_id)
                .order_by(CareerApplications.attempt_no)
            )
        ).all()
    return [ApplicationRow(*r) for r in rows]


async def followups_due(user_id: str, until: datetime) -> list[ApplicationRow]:
    """Open applications whose follow-up date is on or before `until`."""
    async with async_db.get_db_session() as session:
        rows = (
            await session.execute(
                _rows_query(user_id)
                .where(
                    CareerApplications.next_followup_at.is_not(None),
                    CareerApplications.next_followup_at <= until,
                    CareerApplications.stage.not_in(CLOSED_STAGES),
                )
                .order_by(CareerApplications.next_followup_at)
            )
        ).all()
    return [ApplicationRow(*r) for r in rows]


@dataclass(frozen=True)
class TimelineEntry:
    event_at: datetime
    kind: str  # "stage" or an EVENT_KINDS key
    summary: str | None
    with_whom: str | None
    from_stage: str | None
    to_stage: str | None


@dataclass(frozen=True)
class ApplicationDetail:
    row: ApplicationRow
    confirmation: str | None
    notes: str | None
    timeline: list[TimelineEntry]


async def get_application(
    user_id: str, application_id: str
) -> ApplicationDetail | None:
    async with async_db.get_db_session() as session:
        found = (
            await session.execute(
                _rows_query(user_id).where(CareerApplications.pkid == application_id)
            )
        ).first()
        if found is None:
            return None
        secrets_row = (
            await session.execute(
                Select(
                    CareerApplications.encrypted_confirmation,
                    CareerApplications.encrypted_notes,
                ).where(
                    CareerApplications.user_id == user_id,
                    CareerApplications.pkid == application_id,
                )
            )
        ).one()
        events = (
            await session.execute(
                Select(
                    CareerEvents.event_at,
                    CareerEvents.event_type,
                    CareerEvents.encrypted_details,
                )
                .where(
                    CareerEvents.user_id == user_id,
                    CareerEvents.application_id == application_id,
                )
                .order_by(
                    CareerEvents.event_at.desc(), CareerEvents.date_created.desc()
                )
            )
        ).all()
    timeline = []
    for event_at, kind, details in events:
        d = json.loads(decrypt_text(details)) if details else {}
        timeline.append(
            TimelineEntry(
                event_at=event_at,
                kind=kind,
                summary=d.get("summary") or d.get("note"),
                with_whom=d.get("with"),
                from_stage=d.get("from"),
                to_stage=d.get("to"),
            )
        )
    return ApplicationDetail(
        row=ApplicationRow(*found),
        confirmation=_dec(secrets_row.encrypted_confirmation),
        notes=_dec(secrets_row.encrypted_notes),
        timeline=timeline,
    )
