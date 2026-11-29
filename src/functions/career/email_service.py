# -*- coding: utf-8 -*-
"""
Career email alerts (spec 13.1, E7b): the user's address and its one-time
code, preferences, queueing alerts and the daily digest, and delivery.

Policy:
- Opt-in. Nothing is queued or sent until the user has confirmed their
  address with a code sent to it, and while CAREER_EMAIL_ENABLED is off.
  Alerts that happened before that are never sent later.
- Generic text by default: "New item in MRIE - sign in to review", with a
  link to the dashboard. No employer, title, salary, résumé or search
  detail, ever. With "include counts" on, numbers only.
- An immediate email for new high-priority matches (several pending at
  once go as one message), and an optional daily digest at the user's
  chosen local hour, sent only when there's something in it.
- Quiet hours (local, may wrap midnight) hold mail until they end. High-
  priority alerts may break them if the user says so; the digest never does.
- Delivery is at-least-once: a row is leased while sending, and a crash
  between the server accepting it and the row being marked sent can send it
  again. Failures retry after 5, 15, 60 and 240 minutes, then the row is
  "failed" and shown on the page with a Retry button. An alert still unsent
  after 48 hours (a digest after 24) expires instead of arriving stale; the
  in-app alert is unaffected.
- The worker sends alerts and digests. The web app sends only the code and
  a test message the user asks for, at most one a minute.

Every function takes the user_id from the route's ModuleUser (or the
worker's eligible users) and filters on it.

Author:
    Mike Ryan
    MIT Licensed
"""

import hashlib
import hmac
import math
import re
import secrets
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loguru import logger
from sqlalchemy import Select, delete, func, or_, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ...db_init import async_db
from ...db_tables import (
    CareerApplications,
    CareerEmailSettings,
    CareerNotificationOutbox,
    CareerOpportunities,
)
from ...settings import settings
from ..encrypt import decrypt_text, encrypt_text
from . import mailer
from .application_service import CLOSED_STAGES

CHANNEL = "email"
ALERT = "high_priority"
DIGEST = "digest"
CODE_TTL = timedelta(minutes=15)
CODE_MAX_ATTEMPTS = 5
MANUAL_SEND_GAP = timedelta(seconds=60)
BACKOFF_MINUTES = (5, 15, 60, 240)
MAX_ATTEMPTS = len(BACKOFF_MINUTES) + 1
LEASE = timedelta(minutes=10)
EXPIRES_AFTER = {ALERT: timedelta(hours=48), DIGEST: timedelta(hours=24)}
MAX_ADDRESS = 254
_ADDRESS = re.compile(r"^[^@\s<>,;:\"()\[\]\\]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")

STATE_LABELS = {
    "pending": "Waiting",
    "sending": "Sending",
    "sent": "Sent",
    "failed": "Failed",
    "expired": "Expired (too old to send)",
    "cancelled": "Cancelled",
}
EVENT_LABELS = {ALERT: "New high-priority match", DIGEST: "Daily digest"}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except ZoneInfoNotFoundError, ValueError:
        return ZoneInfo("UTC")


def _local(now: datetime, tz: str | None) -> datetime:
    return now.replace(tzinfo=UTC).astimezone(_zone(tz))


def _code_hash(user_id: str, code: str) -> str:
    return hashlib.sha256(f"{user_id}|{code}".encode()).hexdigest()


def valid_address(address: str) -> bool:
    return len(address) <= MAX_ADDRESS and bool(_ADDRESS.fullmatch(address))


def site_url(path: str = "/career") -> str:
    return settings.webauthn_origin.rstrip("/") + path


# --- quiet hours ----------------------------------------------------------------


def in_quiet_hours(hour: int, start: int | None, end: int | None) -> bool:
    """[start, end) in local hours; wraps midnight when start > end."""
    if start is None or end is None or start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def quiet_ends_at(now: datetime, tz: str | None, end: int) -> datetime:
    """The next local `end`:00 after now, as naive UTC."""
    local = _local(now, tz)
    target = local.replace(hour=end, minute=0, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target.astimezone(UTC).replace(tzinfo=None)


# --- settings rows --------------------------------------------------------------


@dataclass(frozen=True)
class EmailStatus:
    address: str | None
    verified: bool
    code_pending: bool
    alerts_enabled: bool
    digest_enabled: bool
    digest_hour: int
    quiet_start_hour: int | None
    quiet_end_hour: int | None
    alerts_break_quiet: bool
    include_counts: bool
    # The confirmation code and the last email sent on request.
    code_sent_at: datetime | None = None
    code_expires_at: datetime | None = None
    attempts_left: int = CODE_MAX_ATTEMPTS
    last_send_result: str | None = None
    resend_in: int = 0  # seconds until another code or test email may be sent
    sending_from: str | None = None


def _wait_seconds(row: CareerEmailSettings | None, now: datetime) -> int:
    """Seconds left of the one-email-a-minute limit (0 = may send now)."""
    if row is None or row.last_manual_send_at is None:
        return 0
    left = MANUAL_SEND_GAP - (now - row.last_manual_send_at)
    return max(0, math.ceil(left.total_seconds()))


async def _settings_row(session, user_id: str) -> CareerEmailSettings | None:
    return (
        await session.execute(
            Select(CareerEmailSettings).where(CareerEmailSettings.user_id == user_id)
        )
    ).scalar_one_or_none()


async def _ensure_row(session, user_id: str) -> CareerEmailSettings:
    await session.execute(
        sqlite_insert(CareerEmailSettings)
        .values(pkid=str(uuid.uuid4()), user_id=user_id)
        .on_conflict_do_nothing(index_elements=["user_id"])
    )
    return await _settings_row(session, user_id)


def _address(row: CareerEmailSettings | None) -> str | None:
    if row is None or row.encrypted_address is None:
        return None
    return decrypt_text(row.encrypted_address)


async def get_status(user_id: str) -> EmailStatus:
    async with async_db.get_db_session() as session:
        row = await _settings_row(session, user_id)
    sending_from = mailer.sender() if mailer.configured() else None
    if row is None:
        return EmailStatus(
            None, False, False, True, False, 7, None, None, False, False,
            sending_from=sending_from,
        )  # fmt: skip
    now = _now()
    return EmailStatus(
        address=_address(row),
        verified=row.address_verified_at is not None,
        code_pending=row.code_hash is not None
        and row.code_expires_at is not None
        and row.code_expires_at > _now(),
        alerts_enabled=row.alerts_enabled,
        digest_enabled=row.digest_enabled,
        digest_hour=row.digest_hour,
        quiet_start_hour=row.quiet_start_hour,
        quiet_end_hour=row.quiet_end_hour,
        alerts_break_quiet=row.alerts_break_quiet,
        include_counts=row.include_counts,
        code_sent_at=row.last_manual_send_at if row.code_hash else None,
        code_expires_at=row.code_expires_at,
        attempts_left=max(0, CODE_MAX_ATTEMPTS - row.code_attempts),
        last_send_result=row.last_send_result,
        resend_in=_wait_seconds(row, now),
        sending_from=sending_from,
    )


async def _cancel_pending(session, user_id: str, event_type: str | None = None):
    query = update(CareerNotificationOutbox).where(
        CareerNotificationOutbox.user_id == user_id,
        CareerNotificationOutbox.channel == CHANNEL,
        CareerNotificationOutbox.state.in_(("pending", "failed")),
    )
    if event_type:
        query = query.where(CareerNotificationOutbox.event_type == event_type)
    await session.execute(query.values(state="cancelled", next_attempt_at=None))


class CodeResult(StrEnum):
    SENT = "code_sent"
    BAD_ADDRESS = "bad_address"
    TOO_SOON = "too_soon"
    EMAIL_OFF = "email_off"
    SEND_FAILED = "send_failed"
    NOTHING_TO_RESEND = "nothing_to_resend"


def _code_body(code: str) -> str:
    return (
        f"Your MRIE confirmation code is {code}\n\n"
        f"Enter it on the email alerts page within 15 minutes:\n"
        f"{site_url('/career/email')}\n\n"
        "If you didn't ask for this, ignore this message: nothing will be "
        "sent to this address unless the code is entered.\n"
    )


async def _issue_code(session, user_id: str, address: str, now: datetime) -> str:
    """A new code for `address` (the old one stops working), not yet sent."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    await session.execute(
        update(CareerEmailSettings)
        .where(CareerEmailSettings.user_id == user_id)
        .values(
            encrypted_address=encrypt_text(address),
            address_verified_at=None,
            code_hash=_code_hash(user_id, code),
            code_expires_at=now + CODE_TTL,
            code_attempts=0,
            last_manual_send_at=now,
            last_send_result=None,
        )
    )
    await session.commit()
    return code


async def _record_send(user_id: str, kind: str, error: str | None) -> None:
    """Keeps what the mail service said, for the page and the log."""
    async with async_db.get_db_session() as session:
        await session.execute(
            update(CareerEmailSettings)
            .where(CareerEmailSettings.user_id == user_id)
            .values(last_send_result=error or "accepted")
        )
        await session.commit()
    if error:
        logger.warning("career email: {} not sent ({})", kind, error)
    else:
        logger.info("career email: {} accepted by the mail service", kind)


async def _send_code(user_id: str, address: str, code: str) -> str | None:
    error = await mailer.send(address, "MRIE: your confirmation code", _code_body(code))
    await _record_send(user_id, "confirmation code", error)
    return error


async def set_address(user_id: str, address: str) -> tuple[CodeResult, str | None]:
    """
    Stores the new address unconfirmed and emails it a code. Changing the
    address cancels anything still queued for the old one. The second value
    is the error code when sending failed, or the seconds to wait.
    """
    address = (address or "").strip()
    if not valid_address(address):
        return CodeResult.BAD_ADDRESS, None
    if not settings.career_email_enabled:
        return CodeResult.EMAIL_OFF, None
    now = _now()
    async with async_db.get_db_session() as session:
        row = await _ensure_row(session, user_id)
        wait = _wait_seconds(row, now)
        if wait:
            await session.rollback()
            return CodeResult.TOO_SOON, str(wait)
        await _cancel_pending(session, user_id)
        code = await _issue_code(session, user_id, address, now)
    error = await _send_code(user_id, address, code)
    return (CodeResult.SEND_FAILED, error) if error else (CodeResult.SENT, None)


async def resend_code(user_id: str) -> tuple[CodeResult, str | None]:
    """A new code to the address waiting to be confirmed (earlier codes stop working)."""
    if not settings.career_email_enabled:
        return CodeResult.EMAIL_OFF, None
    now = _now()
    async with async_db.get_db_session() as session:
        row = await _settings_row(session, user_id)
        address = _address(row)
        if address is None or row.address_verified_at is not None:
            return CodeResult.NOTHING_TO_RESEND, None
        wait = _wait_seconds(row, now)
        if wait:
            return CodeResult.TOO_SOON, str(wait)
        code = await _issue_code(session, user_id, address, now)
    error = await _send_code(user_id, address, code)
    return (CodeResult.SEND_FAILED, error) if error else (CodeResult.SENT, None)


class VerifyResult(StrEnum):
    VERIFIED = "verified"
    WRONG = "wrong_code"
    EXPIRED = "code_expired"
    LOCKED = "code_locked"
    NO_CODE = "no_code"


async def verify_code(
    user_id: str, code: str, timezone: str | None = None
) -> VerifyResult:
    code = re.sub(r"\s", "", code or "")
    now = _now()
    async with async_db.get_db_session() as session:
        row = await _settings_row(session, user_id)
        if row is None or row.code_hash is None:
            return VerifyResult.NO_CODE
        if row.code_attempts >= CODE_MAX_ATTEMPTS:
            return VerifyResult.LOCKED
        if row.code_expires_at is None or row.code_expires_at <= now:
            return VerifyResult.EXPIRED
        if not hmac.compare_digest(row.code_hash, _code_hash(user_id, code)):
            # Read before the UPDATE: it refreshes `row`, which would count
            # this attempt twice.
            attempts = row.code_attempts + 1
            await session.execute(
                update(CareerEmailSettings)
                .where(CareerEmailSettings.user_id == user_id)
                .values(code_attempts=CareerEmailSettings.code_attempts + 1)
            )
            await session.commit()
            locked = attempts >= CODE_MAX_ATTEMPTS
            return VerifyResult.LOCKED if locked else VerifyResult.WRONG
        await session.execute(
            update(CareerEmailSettings)
            .where(CareerEmailSettings.user_id == user_id)
            .values(
                address_verified_at=now,
                code_hash=None,
                code_expires_at=None,
                code_attempts=0,
                # A digest starts tomorrow, not with today's backlog.
                last_digest_on=_local(now, timezone).date(),
            )
        )
        await session.commit()
    return VerifyResult.VERIFIED


async def remove_address(user_id: str) -> None:
    async with async_db.get_db_session() as session:
        await _cancel_pending(session, user_id)
        await session.execute(
            delete(CareerEmailSettings).where(CareerEmailSettings.user_id == user_id)
        )
        await session.commit()


@dataclass(frozen=True)
class Preferences:
    alerts_enabled: bool
    digest_enabled: bool
    digest_hour: int
    quiet_start_hour: int | None
    quiet_end_hour: int | None
    alerts_break_quiet: bool
    include_counts: bool


async def save_preferences(user_id: str, prefs: Preferences) -> bool:
    """False when there's no confirmed address to attach them to."""
    async with async_db.get_db_session() as session:
        row = await _settings_row(session, user_id)
        if row is None or row.address_verified_at is None:
            return False
        if not prefs.alerts_enabled:
            await _cancel_pending(session, user_id, ALERT)
        if not prefs.digest_enabled:
            await _cancel_pending(session, user_id, DIGEST)
        await session.execute(
            update(CareerEmailSettings)
            .where(CareerEmailSettings.user_id == user_id)
            .values(**prefs.__dict__)
        )
        await session.commit()
    return True


class TestResult(StrEnum):
    SENT = "test_sent"
    NOT_VERIFIED = "not_verified"
    TOO_SOON = "too_soon"
    EMAIL_OFF = "email_off"
    SEND_FAILED = "send_failed"


async def send_test(user_id: str) -> tuple[TestResult, str | None]:
    if not settings.career_email_enabled:
        return TestResult.EMAIL_OFF, None
    now = _now()
    async with async_db.get_db_session() as session:
        row = await _settings_row(session, user_id)
        if row is None or row.address_verified_at is None:
            return TestResult.NOT_VERIFIED, None
        wait = _wait_seconds(row, now)
        if wait:
            return TestResult.TOO_SOON, str(wait)
        await session.execute(
            update(CareerEmailSettings)
            .where(CareerEmailSettings.user_id == user_id)
            .values(last_manual_send_at=now)
        )
        await session.commit()
        address = _address(row)
    error = await mailer.send(
        address,
        "MRIE: test message",
        "This is a test of your MRIE career email alerts. It works.\n\n"
        f"Change or stop them here: {site_url('/career/email')}\n",
    )
    await _record_send(user_id, "test email", error)
    return (TestResult.SEND_FAILED, error) if error else (TestResult.SENT, None)


# --- queueing -------------------------------------------------------------------


async def queue_alert(session, user_id: str, opportunity_id: str, key: str) -> None:
    """
    Called in the transaction that writes the in-app alert. Queues an email
    only for a confirmed address with alerts on, while site email is on.
    """
    if not settings.career_email_enabled:
        return
    row = await _settings_row(session, user_id)
    if row is None or row.address_verified_at is None or not row.alerts_enabled:
        return
    await session.execute(
        sqlite_insert(CareerNotificationOutbox)
        .values(
            pkid=str(uuid.uuid4()),
            user_id=user_id,
            opportunity_id=opportunity_id,
            event_type=ALERT,
            channel=CHANNEL,
            dedupe_key=key,
            state="pending",
        )
        .on_conflict_do_nothing(index_elements=["user_id", "channel", "dedupe_key"])
    )


@dataclass(frozen=True)
class DigestCounts:
    high: int
    found: int
    followups: int

    @property
    def empty(self) -> bool:
        return not (self.high or self.found or self.followups)


async def digest_counts(session, user_id: str, now: datetime) -> DigestCounts:
    since = now - timedelta(hours=24)
    high = (
        await session.execute(
            Select(func.count()).where(
                CareerNotificationOutbox.user_id == user_id,
                CareerNotificationOutbox.channel == "in_app",
                CareerNotificationOutbox.event_type == ALERT,
                CareerNotificationOutbox.date_created >= since,
            )
        )
    ).scalar_one()
    found = (
        await session.execute(
            Select(func.count()).where(
                CareerOpportunities.user_id == user_id,
                CareerOpportunities.first_seen_at >= since,
            )
        )
    ).scalar_one()
    followups = (
        await session.execute(
            Select(func.count()).where(
                CareerApplications.user_id == user_id,
                CareerApplications.stage.not_in(CLOSED_STAGES),
                CareerApplications.next_followup_at.is_not(None),
                CareerApplications.next_followup_at <= now,
            )
        )
    ).scalar_one()
    return DigestCounts(high, found, followups)


async def queue_digests(users: dict, now: datetime) -> int:
    """
    For each eligible user (user_id -> ModuleUser) whose digest hour has
    come today (local), queue today's digest once, if it has anything in it.
    """
    queued = 0
    async with async_db.get_db_session() as session:
        rows = (
            (
                await session.execute(
                    Select(CareerEmailSettings).where(
                        CareerEmailSettings.user_id.in_(set(users)),
                        CareerEmailSettings.digest_enabled.is_(True),
                        CareerEmailSettings.address_verified_at.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            local = _local(now, users[row.user_id].timezone)
            today = local.date()
            if local.hour < row.digest_hour or row.last_digest_on == today:
                continue
            row.last_digest_on = today
            if (await digest_counts(session, row.user_id, now)).empty:
                continue  # nothing to say today: mark it done, send nothing
            await session.execute(
                sqlite_insert(CareerNotificationOutbox)
                .values(
                    pkid=str(uuid.uuid4()),
                    user_id=row.user_id,
                    opportunity_id=None,
                    event_type=DIGEST,
                    channel=CHANNEL,
                    dedupe_key=hashlib.sha256(
                        f"digest|{today.isoformat()}".encode()
                    ).hexdigest(),
                    state="pending",
                )
                .on_conflict_do_nothing(
                    index_elements=["user_id", "channel", "dedupe_key"]
                )
            )
            queued += 1
        await session.commit()
    return queued


# --- delivery -------------------------------------------------------------------


def _due(now: datetime):
    return (CareerNotificationOutbox.channel == CHANNEL) & or_(
        (CareerNotificationOutbox.state == "pending")
        & or_(
            CareerNotificationOutbox.next_attempt_at.is_(None),
            CareerNotificationOutbox.next_attempt_at <= now,
        ),
        # A sender that died mid-send: its lease ran out.
        (CareerNotificationOutbox.state == "sending")
        & (CareerNotificationOutbox.lease_expires_at < now),
    )


async def users_with_due_mail(now: datetime) -> set[str]:
    async with async_db.get_db_session() as session:
        return set(
            (
                await session.execute(
                    Select(CareerNotificationOutbox.user_id).where(_due(now)).distinct()
                )
            )
            .scalars()
            .all()
        )


async def users_with_digest_on() -> set[str]:
    async with async_db.get_db_session() as session:
        return set(
            (
                await session.execute(
                    Select(CareerEmailSettings.user_id).where(
                        CareerEmailSettings.digest_enabled.is_(True),
                        CareerEmailSettings.address_verified_at.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )


def _alert_message(count: int, counts: bool) -> tuple[str, str]:
    if counts:
        noun = "match" if count == 1 else "matches"
        subject = f"MRIE: {count} new high-priority {noun}"
        lead = f"You have {count} new high-priority {noun} in MRIE."
    else:
        subject = "MRIE: new item to review"
        lead = "New item in MRIE."
    return subject, (
        f"{lead} Sign in to review:\n{site_url()}\n\n"
        f"Change or stop these emails: {site_url('/career/email')}\n"
    )


def _digest_message(c: DigestCounts | None) -> tuple[str, str]:
    if c is None:
        body = "Your MRIE daily summary is ready."
    else:
        body = (
            "Your MRIE daily summary (last 24 hours):\n"
            f"- New high-priority matches: {c.high}\n"
            f"- New jobs found: {c.found}\n"
            f"- Follow-ups due: {c.followups}"
        )
    return "MRIE: daily summary", (
        f"{body}\n\nSign in to review:\n{site_url()}\n\n"
        f"Change or stop these emails: {site_url('/career/email')}\n"
    )


def _backoff(attempts: int) -> timedelta:
    return timedelta(minutes=BACKOFF_MINUTES[min(attempts, len(BACKOFF_MINUTES)) - 1])


async def _finish(ids: list[str], token_now: datetime, error: str | None) -> None:
    async with async_db.get_db_session() as session:
        if error is None:
            values = {
                "state": "sent",
                "delivered_at": token_now,
                "lease_expires_at": None,
                "next_attempt_at": None,
                "last_error_code": None,
            }
            await session.execute(
                update(CareerNotificationOutbox)
                .where(CareerNotificationOutbox.pkid.in_(ids))
                .values(**values)
            )
        else:
            rows = (
                (
                    await session.execute(
                        Select(CareerNotificationOutbox).where(
                            CareerNotificationOutbox.pkid.in_(ids)
                        )
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                row.attempts += 1
                row.last_error_code = error
                row.lease_expires_at = None
                if row.attempts >= MAX_ATTEMPTS:
                    row.state, row.next_attempt_at = "failed", None
                else:
                    row.state = "pending"
                    row.next_attempt_at = token_now + _backoff(row.attempts)
        await session.commit()


def _sort_due(rows, prefs, user, now: datetime) -> tuple[dict[str, list[str]], Counter]:
    """
    Expires stale rows and holds rows for quiet hours (in place), and returns
    the rest as batches by event type, plus counts of what it did.
    """
    quiet = in_quiet_hours(
        _local(now, user.timezone).hour, prefs.quiet_start_hour, prefs.quiet_end_hour
    )
    batches: dict[str, list[str]] = {}
    done: Counter = Counter()
    for row in rows:
        if now - row.date_created > EXPIRES_AFTER.get(
            row.event_type, EXPIRES_AFTER[ALERT]
        ):
            row.state, row.next_attempt_at = "expired", None
            done["expired"] += 1
        elif quiet and not (row.event_type == ALERT and prefs.alerts_break_quiet):
            row.state = "pending"
            row.next_attempt_at = quiet_ends_at(
                now, user.timezone, prefs.quiet_end_hour
            )
            done["held_quiet"] += 1
        else:
            batches.setdefault(row.event_type, []).append(row.pkid)
    return batches, done


async def deliver_for_user(user, now: datetime) -> dict[str, int]:
    """
    Sends a user's due mail: one message for their pending alerts, one for
    a pending digest. Returns counts by outcome.
    """
    async with async_db.get_db_session() as session:
        prefs = await _settings_row(session, user.user_id)
        due = (
            (
                await session.execute(
                    Select(CareerNotificationOutbox).where(
                        CareerNotificationOutbox.user_id == user.user_id, _due(now)
                    )
                )
            )
            .scalars()
            .all()
        )
        if not due:
            return {}
        if prefs is None or prefs.address_verified_at is None:
            for row in due:
                row.state, row.next_attempt_at = "cancelled", None
            await session.commit()
            return {"cancelled": len(due)}
        batches, done = _sort_due(due, prefs, user, now)
        # Claim what will be sent now, so a second sender can't take it.
        for ids in batches.values():
            await session.execute(
                update(CareerNotificationOutbox)
                .where(CareerNotificationOutbox.pkid.in_(ids))
                .values(state="sending", lease_expires_at=now + LEASE)
            )
        await session.commit()
        address = _address(prefs)
        counts = (
            await digest_counts(session, user.user_id, now)
            if DIGEST in batches and prefs.include_counts
            else None
        )

    for event_type, ids in batches.items():
        if event_type == DIGEST:
            subject, body = _digest_message(counts)
        else:
            subject, body = _alert_message(len(ids), prefs.include_counts)
        error = await mailer.send(address, subject, body)
        await _finish(ids, now, error)
        done["sent" if error is None else f"failed_{error}"] += len(ids)
    return dict(done)


@dataclass(frozen=True)
class Delivery:
    pkid: str
    event_type: str
    created_at: datetime
    state: str
    attempts: int
    last_error_code: str | None
    delivered_at: datetime | None


async def recent_deliveries(user_id: str, limit: int = 20) -> list[Delivery]:
    async with async_db.get_db_session() as session:
        rows = (
            await session.execute(
                Select(
                    CareerNotificationOutbox.pkid,
                    CareerNotificationOutbox.event_type,
                    CareerNotificationOutbox.date_created,
                    CareerNotificationOutbox.state,
                    CareerNotificationOutbox.attempts,
                    CareerNotificationOutbox.last_error_code,
                    CareerNotificationOutbox.delivered_at,
                )
                .where(
                    CareerNotificationOutbox.user_id == user_id,
                    CareerNotificationOutbox.channel == CHANNEL,
                )
                .order_by(CareerNotificationOutbox.date_created.desc())
                .limit(limit)
            )
        ).all()
    return [Delivery(*r) for r in rows]


async def retry_failed(user_id: str) -> int:
    """Failed email back to pending, due now. Returns how many."""
    async with async_db.get_db_session() as session:
        result = await session.execute(
            update(CareerNotificationOutbox)
            .where(
                CareerNotificationOutbox.user_id == user_id,
                CareerNotificationOutbox.channel == CHANNEL,
                CareerNotificationOutbox.state == "failed",
            )
            .values(
                state="pending",
                attempts=0,
                next_attempt_at=None,
                last_error_code=None,
                # A retry is a fresh try: don't let it expire for its age.
                date_created=_now(),
            )
        )
        await session.commit()
    return result.rowcount
