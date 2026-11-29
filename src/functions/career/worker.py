# -*- coding: utf-8 -*-
"""
The career worker: one bounded pass over due work, run by the host's timer
(spec 12.1), never by the web app. Two uvicorn workers each running a
scheduler would both take the same jobs.

    python -m src.functions.career.worker --process work --max-runtime 240

Exit codes (for systemd/cron): 0 ran, or nothing to do, or the module is
off on purpose; 1 a systemic failure (database unreachable); 2 refused to
run (schema not migrated to the code's version, or bad arguments).

Correctness never depends on running only one worker at a time: every item
is claimed with a database lease (work_queue._claim), so a manual run, an
overlapping timer tick or a crashed worker's leftovers are safe. The host
lock in deploy/README.md only avoids wasted effort.

Users are taken round-robin, one item each per pass, so one user's backlog
can't starve another's. A user without career access, or a module that's
off, is skipped. Spending is gated per call by spend.reserve(), so a paused
user or a used-up budget leaves items waiting, not failed.

Logs counts only, never job or profile content.

Author:
    Mike Ryan
    MIT Licensed
"""

import argparse
import asyncio
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger
from sqlalchemy import Select, text

from ...db_init import async_db
from ...db_tables import Users
from ...settings import settings
from ..module_access import ModuleUser, user_has_module
from . import email_service, mailer, source_service, work_queue

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_REFUSED = 2
ALEMBIC_INI = Path(__file__).resolve().parents[3] / "alembic.ini"
# Don't start a model call that could run past --max-runtime.
_CALL_MARGIN_SECONDS = 10


@dataclass
class PassReport:
    """What a pass did, for the log line and the tests."""

    exit_code: int = EXIT_OK
    reason: str = ""
    planned: int = 0
    results: Counter = field(default_factory=Counter)
    skipped_users: int = 0
    # Why parts of the pass didn't run (e.g. "search off"); not results.
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        done = ", ".join(f"{k}={v}" for k, v in sorted(self.results.items())) or "none"
        return (
            f"career worker: exit={self.exit_code} {self.reason} planned={self.planned} "
            f"results=[{done}] skipped_users={self.skipped_users}"
            + (f" notes=[{', '.join(self.notes)}]" if self.notes else "")
        ).strip()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m src.functions.career.worker",
        description="One bounded pass over due career work. Run from the host timer.",
    )
    parser.add_argument(
        "--process",
        choices=("due", "work", "email", "all"),
        default="all",
        help="due: scheduled job sources; work: queued assessments; "
        "email: alert and digest email; all: every one",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would run; no claims, no model calls, no writes",
    )
    parser.add_argument(
        "--max-runtime",
        type=int,
        default=240,
        help="seconds; no new item is started after this (default 240)",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=20,
        help="most items to run in this pass, across all users (default 20)",
    )
    parser.add_argument("--source", help="run only this job source (by id)")
    args = parser.parse_args(argv)
    if args.max_runtime < 1 or args.max_items < 1:
        parser.error("--max-runtime and --max-items must be at least 1")
    return args


def code_head_revision() -> str | None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    heads = ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_heads()
    return heads[0] if len(heads) == 1 else None


async def schema_problem() -> str | None:
    """Why the database isn't safe to work on, or None."""
    if settings.is_memory_db:
        return None  # tests: create_tables() already built it from the models
    try:
        async with async_db.get_db_session() as session:
            current = (
                await session.execute(text("SELECT version_num FROM alembic_version"))
            ).scalar_one_or_none()
    except Exception:
        return "the database has no alembic_version table: run `alembic upgrade head`"
    head = code_head_revision()
    if head is None:
        return "the code has no single Alembic head"
    if current != head:
        return f"the database is at {current}, the code needs {head}: run `alembic upgrade head`"
    return None


async def _career_users(user_ids: set[str]) -> dict[str, ModuleUser]:
    """The users among user_ids who may use the module right now."""
    if not user_ids:
        return {}
    async with async_db.get_db_session() as session:
        rows = (
            (await session.execute(Select(Users).where(Users.pkid.in_(user_ids))))
            .scalars()
            .all()
        )
    return {
        u.pkid: ModuleUser(
            user_id=u.pkid, is_admin=bool(u.is_admin), timezone=u.my_timezone
        )
        for u in rows
        if user_has_module(u, "career")
    }


def _round_robin(pairs: list[tuple[str, str]], limit: int) -> list[tuple[str, str]]:
    """Interleave (user, item) pairs one per user per round, keeping each user's order."""
    queues: dict[str, list[str]] = {}
    for user_id, item_id in pairs:
        queues.setdefault(user_id, []).append(item_id)
    order: list[tuple[str, str]] = []
    while queues and len(order) < limit:
        for user_id in list(queues):
            order.append((user_id, queues[user_id].pop(0)))
            if not queues[user_id]:
                del queues[user_id]
            if len(order) >= limit:
                break
    return order


async def process_work(
    args: argparse.Namespace, report: PassReport, deadline: float
) -> None:
    # Look further than --max-items so round-robin has every user to pick from.
    due = await work_queue.due_item_ids(limit=args.max_items * 10)
    users = await _career_users({u for u, _ in due})
    report.skipped_users += len({u for u, _ in due} - set(users))
    plan = _round_robin([(u, i) for u, i in due if u in users], args.max_items)
    report.planned += len(plan)
    if args.dry_run:
        return
    for user_id, item_id in plan:
        remaining = deadline - time.monotonic()
        if remaining < settings.career_model_timeout_seconds + _CALL_MARGIN_SECONDS:
            report.results["stopped_at_deadline"] += 1
            break
        try:
            result = await work_queue.run_item(users[user_id], item_id)
            report.results[result.value] += 1
        except Exception:
            # One item's failure never stops the others; its lease expires
            # and a later pass retries it.
            logger.exception("career worker: an item failed unexpectedly")
            report.results["error"] += 1


# A feed fetch has a 20-second timeout, then imports: leave room for both.
_SOURCE_MARGIN_SECONDS = 60


async def process_sources(
    args: argparse.Namespace, report: PassReport, deadline: float
) -> None:
    """
    Due job feeds, round-robin across users. Nothing runs while
    CAREER_SEARCH_ENABLED is off or a user's search is paused (AC-27); manual
    imports and assessments are unaffected by either.
    """
    if not settings.career_search_enabled:
        report.notes.append("search off")
        return
    due = await source_service.due_source_ids(
        limit=args.max_items * 10, source_id=args.source
    )
    owners = {u for u, _ in due}
    users = await _career_users(owners)
    paused = await source_service.search_paused_users(set(users))
    report.skipped_users += len(owners - set(users)) + len(paused)
    plan = _round_robin(
        [(u, s) for u, s in due if u in users and u not in paused], args.max_items
    )
    report.planned += len(plan)
    if args.dry_run:
        return
    for user_id, source_id in plan:
        if deadline - time.monotonic() < _SOURCE_MARGIN_SECONDS:
            report.results["stopped_at_deadline"] += 1
            break
        try:
            outcome, _ = await source_service.run_source(
                users[user_id], source_id, force=bool(args.source)
            )
            report.results[f"source_{outcome.value}"] += 1
        except Exception:
            logger.exception("career worker: a source failed unexpectedly")
            report.results["error"] += 1


async def process_email(args: argparse.Namespace, report: PassReport) -> None:
    """
    Queue due digests, then send due alert and digest email, per user with
    career access. Nothing is sent while CAREER_EMAIL_ENABLED is off or SMTP
    isn't set up; queued mail waits (and an old alert expires, never sent).
    """
    if not settings.career_email_enabled:
        report.notes.append("email off")
        return
    if not mailer.configured():
        report.notes.append("email not configured")
        return
    now = email_service._now()
    candidates = await email_service.users_with_digest_on()
    candidates |= await email_service.users_with_due_mail(now)
    users = await _career_users(candidates)
    report.skipped_users += len(candidates - set(users))
    if args.dry_run:
        report.planned += len(users)
        return
    queued = await email_service.queue_digests(users, now)
    if queued:
        report.results["email_digest_queued"] += queued
    for user_id in await email_service.users_with_due_mail(now) & set(users):
        try:
            done = await email_service.deliver_for_user(users[user_id], now)
        except Exception:
            logger.exception("career worker: email delivery failed unexpectedly")
            report.results["error"] += 1
            continue
        for key, n in done.items():
            report.results[f"email_{key}"] += n


async def run_pass(args: argparse.Namespace) -> PassReport:
    report = PassReport()
    started = time.monotonic()
    deadline = started + args.max_runtime
    if not settings.career_enabled:
        report.reason = "career module off"
        return report
    problem = await schema_problem()
    if problem:
        report.exit_code, report.reason = EXIT_REFUSED, problem
        return report
    if args.dry_run:
        report.reason = "dry run"
    # Sources first: a feed run queues assessments that the work pass then
    # runs in the same tick.
    if args.process in ("due", "all"):
        await process_sources(args, report, deadline)
    if args.process in ("work", "all") and not args.source:
        await process_work(args, report, deadline)
    # Last, so alerts raised by this pass's assessments go out in it.
    if args.process in ("email", "all") and not args.source:
        await process_email(args, report)
    return report


async def _main(argv: list[str] | None) -> int:
    args = parse_args(argv)
    try:
        report = await run_pass(args)
    except Exception:
        logger.exception("career worker: systemic failure")
        return EXIT_FAILURE
    finally:
        await async_db.disconnect()
    (logger.error if report.exit_code else logger.info)(report.summary())
    return report.exit_code


def main(argv: list[str] | None = None) -> int:
    # stderr only: the container's log collects it. No file logging from a
    # short-lived process that may run while the app also writes its logs.
    logger.remove()
    logger.add(sys.stderr, level=settings.logging_level)
    return asyncio.run(_main(argv))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
