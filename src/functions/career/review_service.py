# -*- coding: utf-8 -*-
"""
Review decisions on opportunities, their history, and in-app alerts.

Review state is the user's decision (new, shortlisted, reviewed,
dismissed), kept apart from the job's availability and from its
assessment. Only an explicit action here changes it. Re-importing a posting
or assessing it again never does, so a dismissed job stays dismissed until
reopened (AC-40). Every change appends a CareerEvents row with the reason,
encrypted.

Alerts (spec 13.1): a job that's assessed as high priority gets one
in-app alert per posting text, and none while it's dismissed. The same
alert is queued as an email when the user has set that up
(email_service).

Every function takes the user_id from the route's ModuleUser and filters on
it (E0_ASSESSMENT.md section 7).

Author:
    Mike Ryan
    MIT Licensed
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import Select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ...db_init import async_db
from ...db_tables import CareerEvents, CareerNotificationOutbox, CareerOpportunities
from ..encrypt import decrypt_text, encrypt_text
from . import email_service

MAX_REASON_CHARS = 500

# action -> the state it leads to
ACTIONS = {
    "shortlist": "shortlisted",
    "reviewed": "reviewed",
    "dismiss": "dismissed",
    "reopen": "new",
}
STATE_LABELS = {
    "new": "New",
    "shortlisted": "Shortlisted",
    "reviewed": "Reviewed",
    "dismissed": "Dismissed",
}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class ReviewResult(StrEnum):
    DONE = "done"
    UNCHANGED = "unchanged"
    NOT_FOUND = "not_found"
    REASON_REQUIRED = "reason_required"
    BAD_ACTION = "bad_action"


async def set_review(
    user_id: str, opportunity_id: str, action: str, reason: str | None
) -> ReviewResult:
    """Applies a review action and records it, in one transaction."""
    if action not in ACTIONS:
        return ReviewResult.BAD_ACTION
    reason = (reason or "").strip()[:MAX_REASON_CHARS] or None
    if action == "dismiss" and not reason:
        return ReviewResult.REASON_REQUIRED
    target = ACTIONS[action]
    async with async_db.get_db_session() as session:
        current = (
            await session.execute(
                Select(CareerOpportunities.review_state).where(
                    CareerOpportunities.user_id == user_id,
                    CareerOpportunities.pkid == opportunity_id,
                )
            )
        ).scalar_one_or_none()
        if current is None:
            return ReviewResult.NOT_FOUND
        if current == target:
            return ReviewResult.UNCHANGED
        now = _now()
        await session.execute(
            update(CareerOpportunities)
            .where(
                CareerOpportunities.user_id == user_id,
                CareerOpportunities.pkid == opportunity_id,
            )
            .values(review_state=target)
        )
        session.add(
            CareerEvents(
                pkid=str(uuid.uuid4()),
                user_id=user_id,
                opportunity_id=opportunity_id,
                event_type="review",
                event_at=now,
                encrypted_details=encrypt_text(
                    json.dumps({"from": current, "to": target, "reason": reason})
                ),
                key_version=1,
            )
        )
        await session.commit()
    return ReviewResult.DONE


@dataclass(frozen=True)
class ReviewEvent:
    event_at: datetime
    from_state: str
    to_state: str
    reason: str | None


async def review_history(user_id: str, opportunity_id: str) -> list[ReviewEvent]:
    """Newest first."""
    async with async_db.get_db_session() as session:
        rows = (
            await session.execute(
                Select(CareerEvents.event_at, CareerEvents.encrypted_details)
                .where(
                    CareerEvents.user_id == user_id,
                    CareerEvents.opportunity_id == opportunity_id,
                    CareerEvents.event_type == "review",
                )
                .order_by(CareerEvents.event_at.desc())
            )
        ).all()
    events = []
    for event_at, details in rows:
        d = json.loads(decrypt_text(details))
        events.append(ReviewEvent(event_at, d["from"], d["to"], d.get("reason")))
    return events


# --- alerts ------------------------------------------------------------------

HIGH_PRIORITY_TIERS = ("high", "high_investigate")


async def alert_high_priority(
    session, user_id: str, opportunity_id: str, snapshot_id: str, tier: str
) -> None:
    """
    Called in the transaction that stores an assessment. One alert per
    posting text: re-assessing the same text never alerts again, and a
    changed posting that's still high priority does. Not while dismissed.
    """
    if tier not in HIGH_PRIORITY_TIERS:
        return
    state = (
        await session.execute(
            Select(CareerOpportunities.review_state).where(
                CareerOpportunities.user_id == user_id,
                CareerOpportunities.pkid == opportunity_id,
            )
        )
    ).scalar_one_or_none()
    if state in (None, "dismissed"):
        return
    key = hashlib.sha256(
        f"{opportunity_id}|{snapshot_id}|high_priority".encode()
    ).hexdigest()
    await session.execute(
        sqlite_insert(CareerNotificationOutbox)
        .values(
            pkid=str(uuid.uuid4()),
            user_id=user_id,
            opportunity_id=opportunity_id,
            event_type="high_priority",
            channel="in_app",
            dedupe_key=key,
            state="pending",
        )
        .on_conflict_do_nothing(index_elements=["user_id", "channel", "dedupe_key"])
    )
    # The email copy, only for a confirmed address with alerts on (E7b).
    await email_service.queue_alert(session, user_id, opportunity_id, key)


@dataclass(frozen=True)
class Alert:
    pkid: str
    opportunity_id: str
    title: str
    event_type: str
    created_at: datetime


async def unread_alerts(user_id: str, limit: int = 20) -> list[Alert]:
    async with async_db.get_db_session() as session:
        rows = (
            await session.execute(
                Select(
                    CareerNotificationOutbox.pkid,
                    CareerNotificationOutbox.opportunity_id,
                    CareerOpportunities.title,
                    CareerNotificationOutbox.event_type,
                    CareerNotificationOutbox.date_created,
                )
                .join(
                    CareerOpportunities,
                    (
                        CareerOpportunities.pkid
                        == CareerNotificationOutbox.opportunity_id
                    )
                    & (CareerOpportunities.user_id == user_id),
                )
                .where(
                    CareerNotificationOutbox.user_id == user_id,
                    CareerNotificationOutbox.channel == "in_app",
                    CareerNotificationOutbox.state == "pending",
                )
                .order_by(CareerNotificationOutbox.date_created.desc())
                .limit(limit)
            )
        ).all()
    return [Alert(*row) for row in rows]


async def mark_alert_read(user_id: str, alert_id: str | None = None) -> int:
    """Marks one alert (or all of this user's) read. Returns how many."""
    query = update(CareerNotificationOutbox).where(
        CareerNotificationOutbox.user_id == user_id,
        CareerNotificationOutbox.channel == "in_app",
        CareerNotificationOutbox.state == "pending",
    )
    if alert_id is not None:
        query = query.where(CareerNotificationOutbox.pkid == alert_id)
    async with async_db.get_db_session() as session:
        result = await session.execute(
            query.values(state="delivered", delivered_at=_now())
        )
        await session.commit()
    return result.rowcount
