# -*- coding: utf-8 -*-
"""
The career spend gate (E0_ASSESSMENT.md section 10). Every paid model call
in the module is wrapped as:

    reservation = await reserve(user, "qualification", input_chars)
    ... call the model with reservation.model ...
    await settle(reservation, input_tokens, output_tokens)   # or release()

reserve() refuses, without writing anything, when CAREER_AI_ENABLED is off,
no model or price is configured for the operation, or the user is paused.
Then it writes the reservation only if it fits under the user's monthly
cap and the site's daily and monthly caps, with one INSERT ... SELECT ...
WHERE statement, so the check and the write can't be separated.

Concurrency, across the uvicorn workers and (later) the worker CLI:
- On the WAL file database, a write whose snapshot went stale (another
  reservation committed in between) is refused by SQLite with "busy"
  instead of writing, and is retried here. So the caps hold either way;
  tests/test_career_spend_race.py races four processes to prove it.
- BEGIN IMMEDIATE takes the write lock before the totals are read, so
  concurrent reservations queue (busy_timeout) instead of failing and
  retrying.
- An asyncio.Lock serializes reservations within one process. The
  shared-cache in-memory DB the tests use has no file lock and doesn't
  refuse stale writes, so without it a burst there could overspend.

The admin can't be paused and has no per-user cap; the site caps still
apply to the admin, as protection against a runaway loop.

Amounts are micro-dollars (1e-6 USD). A reservation assumes the full
output-token limit, so the real cost is never above it. An unsettled
reservation keeps counting at its reserved amount, which is the
conservative choice after a crash.

Author:
    Mike Ryan
    MIT Licensed
"""

import asyncio
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from sqlalchemy import DateTime, Select, bindparam, func, text, update
from sqlalchemy.exc import OperationalError

from ...db_init import async_db
from ...db_tables import CareerAccounts, CareerUsageLedger
from ...settings import ModelPrice, settings
from ..module_access import ModuleUser

Operation = Literal["qualification", "extraction", "triage", "discovery"]
_MODEL_SETTING = {
    "qualification": "career_qualification_model",
    "extraction": "career_extraction_model",
    "triage": "career_triage_model",
    "discovery": "career_discovery_model",
}
# Conservative for English: real tokenizers average nearer 4 characters.
CHARS_PER_TOKEN = 3
# "uncertain": the call timed out, so it may have been billed. It keeps
# counting at its reserved amount (spec 12.2), never freed automatically.
_COUNTED = ("reserved", "settled", "uncertain")
_LOCK_RETRIES = 40
_PROCESS_LOCK = asyncio.Lock()
_LOCK_BACKOFF_SECONDS = 0.02


class Refusal(StrEnum):
    AI_DISABLED = "ai_disabled"
    NO_MODEL = "no_model"
    NO_PRICE = "no_price"
    USER_PAUSED = "user_paused"
    USER_BUDGET = "user_budget"
    SITE_DAILY_BUDGET = "site_daily_budget"
    SITE_MONTHLY_BUDGET = "site_monthly_budget"


REFUSAL_MESSAGES = {
    Refusal.AI_DISABLED: "AI analysis is switched off on this site.",
    Refusal.NO_MODEL: "No AI model is configured for this.",
    Refusal.NO_PRICE: "The AI model has no price configured, so its cost can't be capped.",
    Refusal.USER_PAUSED: "AI analysis is paused for your account.",
    Refusal.USER_BUDGET: "Your monthly AI budget is used up.",
    Refusal.SITE_DAILY_BUDGET: "Today's AI budget for the site is used up. Try tomorrow.",
    Refusal.SITE_MONTHLY_BUDGET: "This month's AI budget for the site is used up.",
}


class SpendRefused(Exception):
    def __init__(self, reason: Refusal):
        super().__init__(reason.value)
        self.reason = reason

    @property
    def message(self) -> str:
        return REFUSAL_MESSAGES[self.reason]


@dataclass(frozen=True)
class Reservation:
    pkid: str
    user_id: str
    operation: str
    model: str
    price: ModelPrice
    reserved_micros: int
    max_output_tokens: int


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def usd_to_micros(usd: float) -> int:
    return int(round(usd * 1_000_000))


def cost_micros(price: ModelPrice, input_tokens: int, output_tokens: int) -> int:
    """USD per million tokens x tokens = micro-dollars, rounded up."""
    return math.ceil(
        input_tokens * price.input_per_mtok + output_tokens * price.output_per_mtok
    )


def estimate_tokens(chars: int) -> int:
    return math.ceil(max(chars, 0) / CHARS_PER_TOKEN)


async def _account(session, user_id: str) -> CareerAccounts | None:
    result = await session.execute(
        Select(CareerAccounts).where(CareerAccounts.user_id == user_id)
    )
    return result.scalar_one_or_none()


def _model_for(operation: Operation) -> str | None:
    return getattr(settings, _MODEL_SETTING[operation])


async def reserve(
    user: ModuleUser,
    operation: Operation,
    input_chars: int,
    *,
    extra_input_tokens: int = 0,
    extra_micros: int = 0,
) -> Reservation:
    """
    Raises SpendRefused, or returns a reservation that must be settled or
    released. extra_input_tokens covers input the caller can't measure up
    front (web search results); extra_micros covers per-call fees (web
    search calls), so the caps see the worst case before the call.
    """
    if not settings.career_ai_enabled:
        raise SpendRefused(Refusal.AI_DISABLED)
    model = _model_for(operation)
    if not model:
        raise SpendRefused(Refusal.NO_MODEL)
    price = settings.career_model_prices.get(model)
    if price is None:
        raise SpendRefused(Refusal.NO_PRICE)

    max_output = settings.career_max_output_tokens
    amount = (
        cost_micros(
            price, estimate_tokens(input_chars) + extra_input_tokens, max_output
        )
        + extra_micros
    )
    now = _now()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = day_start.replace(day=1)

    for attempt in range(_LOCK_RETRIES):
        try:
            async with _PROCESS_LOCK:
                pkid = await _reserve_once(
                    user, operation, model, amount, now, day_start, month_start
                )
            break
        except OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
            if attempt == _LOCK_RETRIES - 1:
                raise
            await asyncio.sleep(_LOCK_BACKOFF_SECONDS * (attempt + 1))
    return Reservation(
        pkid=pkid,
        user_id=user.user_id,
        operation=operation,
        model=model,
        price=price,
        reserved_micros=amount,
        max_output_tokens=max_output,
    )


async def _reserve_once(
    user: ModuleUser,
    operation: str,
    model: str,
    amount: int,
    now: datetime,
    day_start: datetime,
    month_start: datetime,
) -> str:
    """One attempt: lock, check every cap, insert. Returns the reservation id."""
    site_daily = usd_to_micros(settings.career_daily_ai_budget_usd)
    site_monthly = usd_to_micros(settings.career_monthly_ai_budget_usd)
    async with async_db.get_db_session() as session:
        # Take the write lock before reading anything (see module docstring).
        connection = await session.connection()
        await connection.exec_driver_sql("BEGIN IMMEDIATE")
        account = await _account(session, user.user_id)
        user_cap = None
        if not user.is_admin:
            if account is not None and account.ai_paused:
                raise SpendRefused(Refusal.USER_PAUSED)
            user_cap = (
                account.monthly_ai_budget_micros
                if account is not None and account.monthly_ai_budget_micros is not None
                else site_monthly
            )

        pkid = str(uuid.uuid4())
        spent = (
            "(SELECT COALESCE(SUM(COALESCE(actual_micros, reserved_micros)), 0) "
            "FROM career_usage_ledger WHERE status IN ('reserved', 'settled', 'uncertain') "
            "AND reserved_at >= {since}{who})"
        )
        result = await session.execute(
            text(
                "INSERT INTO career_usage_ledger (pkid, user_id, operation, model, "
                "reserved_micros, status, reserved_at, date_created, date_updated) "
                "SELECT :pkid, :user_id, :operation, :model, :amount, 'reserved', "
                ":now, :now, :now WHERE "
                + spent.format(since=":day_start", who="")
                + " + :amount <= :site_daily AND "
                + spent.format(since=":month_start", who="")
                + " + :amount <= :site_monthly AND (:user_cap IS NULL OR "
                + spent.format(since=":month_start", who=" AND user_id = :user_id")
                + " + :amount <= :user_cap)"
            ).bindparams(
                # Same storage format as rows the ORM writes, so the
                # reserved_at comparisons are like for like.
                bindparam("now", type_=DateTime),
                bindparam("day_start", type_=DateTime),
                bindparam("month_start", type_=DateTime),
            ),
            {
                "pkid": pkid,
                "user_id": user.user_id,
                "operation": operation,
                "model": model,
                "amount": amount,
                "now": now,
                "day_start": day_start,
                "month_start": month_start,
                "site_daily": site_daily,
                "site_monthly": site_monthly,
                "user_cap": user_cap,
            },
        )
        if result.rowcount != 1:
            await session.rollback()
            raise SpendRefused(
                await _which_cap(
                    session, user.user_id, user_cap, amount, day_start, month_start
                )
            )
        await session.commit()
    return pkid


async def _spent(session, since: datetime, user_id: str | None = None) -> int:
    query = Select(
        func.coalesce(
            func.sum(
                func.coalesce(
                    CareerUsageLedger.actual_micros, CareerUsageLedger.reserved_micros
                )
            ),
            0,
        )
    ).where(
        CareerUsageLedger.status.in_(_COUNTED), CareerUsageLedger.reserved_at >= since
    )
    if user_id is not None:
        query = query.where(CareerUsageLedger.user_id == user_id)
    return (await session.execute(query)).scalar_one()


async def _which_cap(
    session, user_id, user_cap, amount, day_start, month_start
) -> Refusal:
    """Only to word the refusal: the insert above already decided."""
    if (
        user_cap is not None
        and await _spent(session, month_start, user_id) + amount > user_cap
    ):
        return Refusal.USER_BUDGET
    if await _spent(session, day_start) + amount > usd_to_micros(
        settings.career_daily_ai_budget_usd
    ):
        return Refusal.SITE_DAILY_BUDGET
    return Refusal.SITE_MONTHLY_BUDGET


async def settle(
    reservation: Reservation,
    input_tokens: int,
    output_tokens: int,
    extra_micros: int = 0,
) -> int:
    """
    Records what the call actually used (tokens, plus any per-call fees in
    extra_micros). Returns its cost in micro-dollars.
    """
    actual = cost_micros(reservation.price, input_tokens, output_tokens) + extra_micros
    async with async_db.get_db_session() as session:
        await session.execute(
            update(CareerUsageLedger)
            .where(
                CareerUsageLedger.pkid == reservation.pkid,
                CareerUsageLedger.user_id == reservation.user_id,
                CareerUsageLedger.status == "reserved",
            )
            .values(
                status="settled",
                actual_micros=actual,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                settled_at=_now(),
            )
        )
        await session.commit()
    return actual


async def release(reservation: Reservation, error_code: str) -> None:
    """The call wasn't made or used nothing: the reservation stops counting."""
    async with async_db.get_db_session() as session:
        await session.execute(
            update(CareerUsageLedger)
            .where(
                CareerUsageLedger.pkid == reservation.pkid,
                CareerUsageLedger.user_id == reservation.user_id,
                CareerUsageLedger.status == "reserved",
            )
            .values(status="released", error_code=error_code[:50], settled_at=_now())
        )
        await session.commit()


async def mark_uncertain(reservation: Reservation, error_code: str = "timeout") -> None:
    """
    The call timed out: it may or may not have been billed. The reservation
    keeps counting at its full amount, the conservative choice.
    """
    async with async_db.get_db_session() as session:
        await session.execute(
            update(CareerUsageLedger)
            .where(
                CareerUsageLedger.pkid == reservation.pkid,
                CareerUsageLedger.user_id == reservation.user_id,
                CareerUsageLedger.status == "reserved",
            )
            .values(status="uncertain", error_code=error_code[:50], settled_at=_now())
        )
        await session.commit()
