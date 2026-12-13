# -*- coding: utf-8 -*-
"""
Job feeds a user follows (spec 8.2, 8.5, 12.2): add and manage them, and
run one: claim it with a lease, fetch the feed outside any transaction,
import the jobs that pass triage, queue them for assessment, and record
the run. Every write after the claim checks the lease token.

Triage (recall-oriented, never title-only): a job is imported when its
title *or* description mentions one of the approved policy's role titles or
responsibilities. Without such keywords every job passes. Each run imports
at most MAX_NEW_PER_RUN new jobs, so a huge board can't queue a huge bill;
the rest are picked up on later runs.

A source's baseline (the jobs already on the board when it was added) is
assessed but raises no alerts. The baseline lasts until a successful run
leaves nothing deferred by the per-run cap, so a big board taken in over
several runs doesn't flood the dashboard later either.

Errors, by what they mean: a wrong board key (404) or a private board
(401/403) disables the source and says so; a rate limit backs off for the
provider's Retry-After; a network, server or bad-data error backs off
5, 15, 60 minutes and so on, up to a day.

Author:
    Mike Ryan
    MIT Licensed
"""

import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import httpx
from loguru import logger
from sqlalchemy import Select, delete, or_, update

from ...db_init import async_db
from ...db_tables import (
    CareerAccounts,
    CareerInboundMessages,
    CareerLeads,
    CareerOpportunities,
    CareerOpportunitySources,
    CareerSearchRuns,
    CareerSearchSources,
)
from ..encrypt import encrypt_text
from . import inbound_email, web_discovery
from .feed_fetch import FeedResult, fetch_feed
from .job_text import build_description
from .job_urls import canonical_url
from .opportunity_service import ImportInput, import_opportunity
from .policy_service import policy_store
from .providers import ADAPTERS, FeedJob, ParsedFeed
from .work_queue import enqueue_qualification

LEASE = timedelta(minutes=10)
MIN_INTERVAL_MINUTES = 30
DEFAULT_INTERVAL_MINUTES = 60
MAX_NEW_PER_RUN = 25
BACKOFF_MINUTES = (5, 15, 60, 240, 1440)
DEFAULT_RATE_LIMIT_WAIT = timedelta(minutes=30)
# The fixed error codes a check can report (shown on the page, so never free text).
CHECK_ERRORS = {
    "not_found", "auth", "rate_limited", "server", "network", "too_large",
    "bad_json", "unsafe_host", "client",
}  # fmt: skip
STATUS_LABELS = {
    "new": "Not run yet",
    "ok": "OK",
    "error": "Failing, retrying",
    "rate_limited": "Rate limited, waiting",
    "invalid": "Board not found: check the key",
    "auth": "Board isn't public",
    "waiting": "Waiting: AI is off, unpriced or over budget",
}
WEB = "web"  # provider value of a web search (web_discovery.py)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# "Due now" is dated a little in the past: the worker pass that should
# pick it up reads the clock later, and a clock stepped back by a second
# or two (WSL2 does this under load, issue #40) must not leave it not yet
# due. inbound_email.py uses the same minute.
DUE_NOW_SLACK = timedelta(minutes=1)


def _due_now() -> datetime:
    return _now() - DUE_NOW_SLACK


# --- management --------------------------------------------------------------


class AddResult(StrEnum):
    ADDED = "added"
    DUPLICATE = "duplicate"
    BAD_PROVIDER = "bad_provider"
    BAD_KEY = "bad_key"
    BAD_QUERY = "bad_query"


async def add_web_search(
    user_id: str, name: str, query: str, scope: str, interval_minutes: int
) -> tuple[AddResult, str | None]:
    """A web search: the user's own query, never anything from the profile."""
    query = " ".join((query or "").split())
    if not query or len(query) > web_discovery.MAX_QUERY_CHARS:
        return AddResult.BAD_QUERY, None
    if scope not in web_discovery.SCOPES:
        return AddResult.BAD_PROVIDER, None
    pkid = str(uuid.uuid4())
    async with async_db.get_db_session() as session:
        session.add(
            CareerSearchSources(
                pkid=pkid,
                user_id=user_id,
                provider=WEB,
                board_key=pkid[:8],
                company_name=(name or "").strip()[:200] or "Web search",
                encrypted_query=encrypt_text(query),
                search_scope=scope,
                enabled=True,
                interval_minutes=max(
                    web_discovery.MIN_INTERVAL_MINUTES, int(interval_minutes)
                ),
                next_due_at=_due_now(),
                status="new",
                consecutive_failures=0,
                # No baseline: a search returns a handful of fresh results.
                baseline_done=True,
            )
        )
        await session.commit()
    return AddResult.ADDED, pkid


async def add_source(
    user_id: str,
    provider: str,
    board_key: str,
    company_name: str,
    interval_minutes: int,
) -> tuple[AddResult, str | None]:
    adapter = ADAPTERS.get(provider)
    if adapter is None:
        return AddResult.BAD_PROVIDER, None
    key = (board_key or "").strip()
    if not adapter.valid_board_key(key):
        return AddResult.BAD_KEY, None
    async with async_db.get_db_session() as session:
        exists = (
            await session.execute(
                Select(CareerSearchSources.pkid).where(
                    CareerSearchSources.user_id == user_id,
                    CareerSearchSources.provider == provider,
                    CareerSearchSources.board_key == key.lower(),
                )
            )
        ).scalar_one_or_none()
        if exists:
            return AddResult.DUPLICATE, exists
        pkid = str(uuid.uuid4())
        session.add(
            CareerSearchSources(
                pkid=pkid,
                user_id=user_id,
                provider=provider,
                board_key=key.lower(),
                company_name=company_name.strip()[:200],
                enabled=True,
                interval_minutes=max(MIN_INTERVAL_MINUTES, int(interval_minutes)),
                next_due_at=_due_now(),
                status="new",
                consecutive_failures=0,
            )
        )
        await session.commit()
    return AddResult.ADDED, pkid


@dataclass(frozen=True)
class SourceRow:
    pkid: str
    provider: str
    board_key: str
    company_name: str
    enabled: bool
    interval_minutes: int
    status: str
    last_error_code: str | None
    next_due_at: datetime
    last_run_at: datetime | None
    last_success_at: datetime | None
    last_counts: dict
    query: str | None = None  # web searches only
    search_scope: str | None = None


async def list_sources(user_id: str) -> list[SourceRow]:
    async with async_db.get_db_session() as session:
        sources = (
            (
                await session.execute(
                    Select(CareerSearchSources)
                    .where(CareerSearchSources.user_id == user_id)
                    .order_by(CareerSearchSources.company_name)
                )
            )
            .scalars()
            .all()
        )
        counts = {}
        for s in sources:
            counts[s.pkid] = (
                await session.execute(
                    Select(CareerSearchRuns.counts_json)
                    .where(
                        CareerSearchRuns.user_id == user_id,
                        CareerSearchRuns.source_id == s.pkid,
                    )
                    .order_by(CareerSearchRuns.started_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none() or {}
    return [
        SourceRow(
            s.pkid,
            s.provider,
            s.board_key,
            s.company_name,
            s.enabled,
            s.interval_minutes,
            s.status,
            s.last_error_code,
            s.next_due_at,
            s.last_run_at,
            s.last_success_at,
            counts[s.pkid],
            web_discovery.query_of(s) if s.provider == WEB else None,
            s.search_scope,
        )  # fmt: skip
        for s in sources
    ]


def _owned(user_id: str, source_id: str):
    return (CareerSearchSources.user_id == user_id) & (
        CareerSearchSources.pkid == source_id
    )


async def set_enabled(user_id: str, source_id: str, enabled: bool) -> bool:
    values = {"enabled": enabled}
    if enabled:
        # Turning it back on (e.g. after fixing a key) retries soon.
        values |= {"next_due_at": _now(), "backoff_until": None}
    async with async_db.get_db_session() as session:
        result = await session.execute(
            update(CareerSearchSources)
            .where(_owned(user_id, source_id))
            .values(**values)
        )
        await session.commit()
    return result.rowcount == 1


async def make_due_now(user_id: str, source_id: str) -> bool:
    """'Run now': due immediately, any backoff cleared. Still gated as usual."""
    async with async_db.get_db_session() as session:
        result = await session.execute(
            update(CareerSearchSources)
            .where(_owned(user_id, source_id), CareerSearchSources.enabled.is_(True))
            .values(next_due_at=_due_now(), backoff_until=None)
        )
        await session.commit()
    return result.rowcount == 1


async def delete_source(user_id: str, source_id: str) -> bool:
    """Removes the feed and its run history. Jobs it found stay."""
    async with async_db.get_db_session() as session:
        found = (
            await session.execute(
                Select(CareerSearchSources.pkid).where(_owned(user_id, source_id))
            )
        ).scalar_one_or_none()
        if found is None:
            return False
        # Forwarded messages waiting for it go with it.
        await session.execute(
            delete(CareerInboundMessages).where(
                CareerInboundMessages.user_id == user_id,
                CareerInboundMessages.source_id == source_id,
            )
        )
        # Its leads stay (the user may still import them), unlinked.
        await session.execute(
            update(CareerLeads)
            .where(CareerLeads.user_id == user_id, CareerLeads.source_id == source_id)
            .values(source_id=None)
        )
        # Unlink its jobs first (the link is a foreign key). With no feed
        # left to judge them, a job only this feed listed goes back to
        # unverified, rather than keeping a stale "listed" or "may have closed".
        linked = CareerOpportunitySources.search_source_id == source_id
        mine = CareerOpportunitySources.user_id == user_id
        affected = set(
            (
                await session.execute(
                    Select(CareerOpportunitySources.opportunity_id).where(mine, linked)
                )
            ).scalars()
        )
        await session.execute(
            update(CareerOpportunitySources)
            .where(mine, linked)
            .values(search_source_id=None, consecutive_misses=0)
        )
        still_followed = Select(CareerOpportunitySources.opportunity_id).where(
            mine, CareerOpportunitySources.search_source_id.is_not(None)
        )
        await session.execute(
            update(CareerOpportunities)
            .where(
                CareerOpportunities.user_id == user_id,
                CareerOpportunities.pkid.in_(affected),
                CareerOpportunities.pkid.not_in(still_followed.scalar_subquery()),
            )
            .values(availability_state="unverified")
        )
        await session.execute(
            delete(CareerSearchRuns).where(
                CareerSearchRuns.user_id == user_id,
                CareerSearchRuns.source_id == source_id,
            )
        )
        await session.execute(
            delete(CareerSearchSources).where(_owned(user_id, source_id))
        )
        await session.commit()
    return True


# --- running -----------------------------------------------------------------


def _due(now: datetime):
    return (
        CareerSearchSources.enabled.is_(True)
        & (CareerSearchSources.next_due_at <= now)
        & or_(
            CareerSearchSources.backoff_until.is_(None),
            CareerSearchSources.backoff_until <= now,
        )
        & or_(
            CareerSearchSources.lease_expires_at.is_(None),
            CareerSearchSources.lease_expires_at < now,
        )
    )


async def search_paused_users(user_ids: set[str]) -> set[str]:
    if not user_ids:
        return set()
    async with async_db.get_db_session() as session:
        rows = (
            (
                await session.execute(
                    Select(CareerAccounts.user_id).where(
                        CareerAccounts.user_id.in_(user_ids),
                        CareerAccounts.search_paused.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
    return set(rows)


async def due_source_ids(
    limit: int = 100, source_id: str | None = None
) -> list[tuple[str, str]]:
    """(user_id, source id) of due sources. With source_id, that one if enabled."""
    now = _now()
    query = Select(CareerSearchSources.user_id, CareerSearchSources.pkid)
    if source_id:
        query = query.where(
            CareerSearchSources.pkid == source_id, CareerSearchSources.enabled.is_(True)
        )
    else:
        query = query.where(_due(now))
    async with async_db.get_db_session() as session:
        rows = (
            await session.execute(
                query.order_by(
                    CareerSearchSources.next_due_at, CareerSearchSources.pkid
                ).limit(limit)
            )
        ).all()
    return [(u, s) for u, s in rows]


async def _claim(
    user_id: str, source_id: str, *, force: bool
) -> tuple[str, CareerSearchSources] | None:
    """Lease the source. force (a --source run) skips due-ness but not a live lease."""
    now = _now()
    token = str(uuid.uuid4())
    condition = (
        or_(
            CareerSearchSources.lease_expires_at.is_(None),
            CareerSearchSources.lease_expires_at < now,
        )
        & CareerSearchSources.enabled.is_(True)
        if force
        else _due(now)
    )
    async with async_db.get_db_session() as session:
        result = await session.execute(
            update(CareerSearchSources)
            .where(_owned(user_id, source_id), condition)
            .values(lease_token=token, lease_expires_at=now + LEASE, last_run_at=now)
        )
        if result.rowcount != 1:
            await session.rollback()
            return None
        source = (
            await session.execute(
                Select(CareerSearchSources).where(_owned(user_id, source_id))
            )
        ).scalar_one()
        await session.commit()
    return token, source


def _keywords(policy) -> list[str]:
    if policy is None:
        return []
    words = [*policy.roles.role_aliases, *policy.roles.responsibility_keywords]
    return [w.casefold() for w in words if len(w.strip()) >= 3]


def _keyword_pattern(keywords: list[str]) -> re.Pattern | None:
    """
    Whole words only: "CTO" must not match inside "director", or nearly every
    leadership job would pass and each one costs an assessment.
    """
    if not keywords:
        return None
    alternatives = "|".join(
        re.escape(k) for k in sorted(set(keywords), key=len, reverse=True)
    )
    return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE)


def passes_triage(job: FeedJob, keywords: list[str]) -> bool:
    """Title OR description mentions a keyword as whole words. No keywords: all pass."""
    pattern = _keyword_pattern(keywords)
    if pattern is None:
        return True
    return any(pattern.search(text) for text in (job.title, *job.paragraphs))


class RunOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    NOT_CLAIMED = "not_claimed"


@dataclass
class RunCounts:
    fetched: int = 0
    matched: int = 0
    new: int = 0
    seen_again: int = 0
    skipped_triage: int = 0
    deferred: int = 0  # matched but over MAX_NEW_PER_RUN this run
    parse_errors: int = 0
    queued: int = 0
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if k != "extra"} | self.extra


def _feed_import_input(
    source: CareerSearchSources, adapter, job: FeedJob
) -> ImportInput:
    url = canonical_url(job.url) if job.url else None
    return ImportInput(
        source_type=f"feed_{source.provider}",
        source_label=f"{adapter.label}: {source.company_name}"[:100],
        title=job.title,
        company=source.company_name,
        canonical_url=url,
        provider_key=adapter.identity(source.board_key, job),
        requisition_id=job.requisition_id,
        location=job.location,
        posted_at=job.posted_at,
        posted_date_source="posting" if job.posted_at else None,
        description=build_description(list(job.paragraphs)) if job.paragraphs else None,
        fetch_status="ok",
        remote_mode=job.work_mode,
        search_source_id=source.pkid,
    )


async def _ingest(
    user, source: CareerSearchSources, feed: ParsedFeed, counts: RunCounts
) -> None:
    adapter = ADAPTERS[source.provider]
    policy = await policy_store.active_version(user.user_id)
    keywords = _keywords(policy[1] if policy else None)
    baseline = not source.baseline_done
    counts.fetched = len(feed.jobs)
    counts.parse_errors = feed.parse_errors
    for job in feed.jobs:
        if not passes_triage(job, keywords):
            counts.skipped_triage += 1
            continue
        counts.matched += 1
        if counts.new >= MAX_NEW_PER_RUN:
            counts.deferred += 1
            continue
        item = _feed_import_input(source, adapter, job)
        outcome = await import_opportunity(user.user_id, item)
        if outcome.created:
            counts.new += 1
        else:
            counts.seen_again += 1
        result, _ = await enqueue_qualification(
            user.user_id, outcome.opportunity_id, alert=not baseline
        )
        if result.value == "queued":
            counts.queued += 1


# Spec 9.3: missing from two complete runs, at least an interval apart.
MISSES_TO_CLOSE = 2


async def _track_misses(
    user_id: str,
    source: CareerSearchSources,
    seen: set[str],
    now: datetime,
    counts: RunCounts,
) -> None:
    """
    After a complete run only (a failed, partial or capped-short feed proves
    nothing, AC-14): jobs the feed listed reset their misses and are open;
    jobs it didn't list add a miss, and are "possibly closed" once missed
    MISSES_TO_CLOSE times with at least one interval since last seen. Never
    touches an application. Feed-sourced rows of opportunities only; a
    manually imported job with no feed link is never judged.
    """
    async with async_db.get_db_session() as session:
        rows = (
            (
                await session.execute(
                    Select(CareerOpportunitySources).where(
                        CareerOpportunitySources.user_id == user_id,
                        CareerOpportunitySources.search_source_id == source.pkid,
                    )
                )
            )
            .scalars()
            .all()
        )
        interval = timedelta(minutes=source.interval_minutes)
        # An opportunity has a row per identity key (provider ID, URL, ...),
        # and the feed is compared on the provider ID. So judge each
        # opportunity once: listed if any of its rows is, then reset or miss
        # all of its rows together.
        by_opportunity: dict[str, list] = {}
        for row in rows:
            by_opportunity.setdefault(row.opportunity_id, []).append(row)
        states = {
            opportunity_id: _judge_opportunity(opp_rows, seen, now, interval)
            for opportunity_id, opp_rows in by_opportunity.items()
        }
        await _apply_states(session, user_id, states, counts)
        await session.commit()


def _judge_opportunity(
    opp_rows: list, seen: set[str], now: datetime, interval: timedelta
) -> str:
    """Resets or misses all of one opportunity's rows; returns its new state."""
    if any(r.identity_key in seen for r in opp_rows):
        for r in opp_rows:
            r.consecutive_misses = 0
            r.last_seen_at = now
        return "open"
    for r in opp_rows:
        r.consecutive_misses += 1
    misses = min(r.consecutive_misses for r in opp_rows)
    last_seen = max(r.last_seen_at for r in opp_rows)
    gone = misses >= MISSES_TO_CLOSE and now - last_seen >= interval
    return "possibly_closed" if gone else "unchanged"


_STATE_COUNT_KEYS = {"possibly_closed": "possibly_closed", "open": "confirmed_open"}


async def _apply_states(
    session, user_id: str, states: dict[str, str], counts: RunCounts
) -> None:
    for opportunity_id, state in states.items():
        if state == "unchanged":
            continue
        result = await session.execute(
            update(CareerOpportunities)
            .where(
                CareerOpportunities.user_id == user_id,
                CareerOpportunities.pkid == opportunity_id,
                CareerOpportunities.availability_state != state,
            )
            .values(availability_state=state)
        )
        if result.rowcount:
            key = _STATE_COUNT_KEYS[state]
            counts.extra[key] = counts.extra.get(key, 0) + 1


def _backoff(failures: int) -> timedelta:
    return timedelta(minutes=BACKOFF_MINUTES[min(failures, len(BACKOFF_MINUTES)) - 1])


async def run_source(
    user, source_id: str, *, trigger: str = "schedule", force: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[RunOutcome, RunCounts]:  # fmt: skip
    """One run of one source, for the ModuleUser who owns it."""
    claimed = await _claim(user.user_id, source_id, force=force)
    counts = RunCounts()
    if claimed is None:
        return RunOutcome.NOT_CLAIMED, counts
    token, source = claimed
    run_id = str(uuid.uuid4())
    started = _now()
    async with async_db.get_db_session() as session:
        session.add(
            CareerSearchRuns(
                pkid=run_id,
                user_id=user.user_id,
                source_id=source_id,
                trigger=trigger,
                started_at=started,
                outcome="running",
                counts_json={},
            )  # fmt: skip
        )
        await session.commit()

    if source.provider == inbound_email.PROVIDER:
        return await _run_email(
            user, source, source_id, token, run_id, counts, transport
        )
    if source.provider == WEB:
        return await _run_web(user, source, source_id, token, run_id, counts, transport)
    return await _run_feed(user, source, source_id, token, run_id, counts, transport)


async def _run_email(user, source, source_id, token, run_id, counts, transport):
    result = FeedResult(ok=True)
    try:
        await inbound_email.process(user, source, counts, transport=transport)
    except Exception:
        logger.exception("career forwarded email processing failed partway")
        counts.extra["ingest_error"] = True
    return await _finish_run(
        user, source, source_id, token, run_id, counts, result, _now(),
        parsed_ok=True, complete=False,
    )  # fmt: skip


async def _run_web(user, source, source_id, token, run_id, counts, transport):
    result, answer = await web_discovery.search(user, source)
    if result.ok:
        try:
            await web_discovery.ingest(
                user, source, answer, counts, transport=transport
            )
        except Exception:
            logger.exception("career web discovery ingest failed partway")
            counts.extra["ingest_error"] = True
    now = _now()
    return await _finish_run(
        user, source, source_id, token, run_id, counts, result, now,
        parsed_ok=result.ok, complete=False,
    )  # fmt: skip


async def _run_feed(user, source, source_id, token, run_id, counts, transport):
    adapter = ADAPTERS[source.provider]
    result = await fetch_feed(
        adapter.feed_url(source.board_key), adapter.allowed_hosts, transport=transport
    )
    now = _now()
    complete = False
    if result.ok:
        feed = adapter.parse(result.data)
        try:
            await _ingest(user, source, feed, counts)
        except Exception:
            logger.exception("career source ingest failed partway")
            counts.extra["ingest_error"] = True
        complete = feed.complete and not counts.parse_errors
        if complete:
            seen = {adapter.identity(source.board_key, job) for job in feed.jobs}
            await _track_misses(user.user_id, source, seen, now, counts)
    return await _finish_run(
        user, source, source_id, token, run_id, counts, result, now,
        parsed_ok=result.ok, complete=complete,
    )  # fmt: skip


# Web discovery refused by the spend gate (AI off, no model or price, a cap
# reached): not the source's fault, so it waits without counting a failure.
SPEND_WAIT = timedelta(minutes=60)


def _success_outcome(counts: RunCounts) -> RunOutcome:
    if counts.parse_errors or counts.extra.get("ingest_error"):
        return RunOutcome.PARTIAL
    return RunOutcome.SUCCEEDED


def _success_values(
    source: CareerSearchSources, counts: RunCounts, now: datetime
) -> dict:
    return {
        "status": "ok",
        "last_error_code": None,
        "consecutive_failures": 0,
        "last_success_at": now,
        "backoff_until": None,
        # Forwarded email with messages still waiting: due again now.
        "next_due_at": now
        if counts.extra.get("more_pending")
        else now + timedelta(minutes=source.interval_minutes),
        # Caught up once a run took in everything that matched.
        "baseline_done": source.baseline_done or counts.deferred == 0,
    }


def _rate_limit_wait(result) -> timedelta:
    if result.retry_after_seconds:
        return timedelta(seconds=min(result.retry_after_seconds, 86400))
    return DEFAULT_RATE_LIMIT_WAIT


def _failure_values(
    source: CareerSearchSources, result, now: datetime
) -> tuple[dict, int]:
    """The source's new state after a failed run, and its failure count."""
    failures = source.consecutive_failures + 1
    if (result.error or "").startswith("spend_"):
        values = {
            "status": "waiting",
            "backoff_until": now + SPEND_WAIT,
        }
        return values, source.consecutive_failures
    if result.error in ("not_found", "auth", "unsafe_host", "client"):
        # Retrying won't fix a wrong key or a private board: stop and say so.
        values = {
            "status": "auth" if result.error == "auth" else "invalid",
            "enabled": False,
        }
    elif result.error == "rate_limited":
        values = {
            "status": "rate_limited",
            "backoff_until": now + _rate_limit_wait(result),
        }
    else:
        values = {"status": "error", "backoff_until": now + _backoff(failures)}
    return values, failures


async def _finish_run(
    user, source: CareerSearchSources, source_id: str, token: str, run_id: str,
    counts: RunCounts, result, now: datetime, *, parsed_ok: bool, complete: bool,
) -> tuple[RunOutcome, RunCounts]:  # fmt: skip
    """Records the run's outcome and releases the lease (fenced on its token)."""
    if parsed_ok:
        outcome = _success_outcome(counts)
        source_values = _success_values(source, counts, now)
        error = None
    else:
        outcome, complete, error = RunOutcome.FAILED, False, result.error
        source_values, failures = _failure_values(source, result, now)
        source_values |= {
            "last_error_code": result.error,
            "consecutive_failures": failures,
        }

    async with async_db.get_db_session() as session:
        fenced = await session.execute(
            update(CareerSearchSources)
            .where(
                _owned(user.user_id, source_id),
                CareerSearchSources.lease_token == token,
            )
            .values(lease_token=None, lease_expires_at=None, **source_values)
        )
        await session.execute(
            update(CareerSearchRuns)
            .where(
                CareerSearchRuns.user_id == user.user_id,
                CareerSearchRuns.pkid == run_id,
            )
            .values(
                ended_at=now,
                outcome=outcome.value,
                counts_json=counts.as_dict(),
                error_code=error,
                complete_snapshot=complete,
            )  # fmt: skip
        )
        if fenced.rowcount != 1:
            # Our lease expired and another worker took over: leave its state alone.
            logger.warning("career source run finished after its lease expired")
        await session.commit()
    return outcome, counts


async def check_source(user_id: str, source_id: str, transport=None) -> dict:
    """A dry fetch for the 'Check' button: what the feed has, nothing stored."""
    async with async_db.get_db_session() as session:
        source = (
            await session.execute(
                Select(CareerSearchSources).where(_owned(user_id, source_id))
            )
        ).scalar_one_or_none()
    if source is None or source.provider in (WEB, inbound_email.PROVIDER):
        return {"found": False}  # a web search has no dry run: it costs money
    adapter = ADAPTERS[source.provider]
    result = await fetch_feed(
        adapter.feed_url(source.board_key), adapter.allowed_hosts, transport=transport
    )
    if not result.ok:
        return {"found": True, "ok": False, "error": result.error}
    feed = adapter.parse(result.data)
    policy = await policy_store.active_version(user_id)
    keywords = _keywords(policy[1] if policy else None)
    matched = sum(passes_triage(j, keywords) for j in feed.jobs)
    return {
        "found": True, "ok": True, "jobs": len(feed.jobs), "matched": matched,
        "parse_errors": feed.parse_errors,
    }  # fmt: skip
