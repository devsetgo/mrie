# -*- coding: utf-8 -*-
"""
The career metrics page (spec section 16, FR-14, AC-34): the search funnel,
conversion, timings, sources and AI usage, for one user.

Two cohorts, both named on the page:
- the funnel counts unique opportunities first seen in the window, each
  once, by the furthest step it reached;
- conversion and timings count applications submitted in the window
  (attempts), since a job applied to twice is two attempts.

Rules (AC-34): nothing is counted twice; a missing date drops that item
from the timing sample (the sample size is shown) instead of counting as
zero; a negative span (a posted date after the job was first seen, say) is
a data error and is dropped too; a rate with a zero denominator is None,
shown as "unavailable", never 0%.

Sources use first-source attribution (the identity row seen first), with
an "all sources" count beside it that may add up to more than the total.
A job pasted by hand and later adopted by a feed counts for the feed: the
adoption rewrites the row's feed link, so the hand paste can't be told
apart afterwards.

The volumes are one person's job search (hundreds of rows), so this loads
the user's rows and counts in Python. Every query filters on user_id.

Author:
    Mike Ryan
    MIT Licensed
"""

import json
import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import Select

from ...db_init import async_db
from ...db_tables import (
    CareerApplications,
    CareerAssessments,
    CareerEvents,
    CareerOpportunities,
    CareerOpportunitySources,
    CareerSearchRuns,
    CareerSearchSources,
    CareerUsageLedger,
)
from ..encrypt import DecryptionError, decrypt_text
from .providers import ADAPTERS

WINDOWS = {30: "Last 30 days", 90: "Last 90 days", 365: "Last year", 0: "All time"}
DEFAULT_WINDOW = 90

HIGH_TIERS = {"high", "high_investigate"}
# The employer answered in some way. "no_response" is the user closing it
# out without an answer, so it's counted apart from a rejection.
RESPONSE_STAGES = {
    "recruiter_screen",
    "interviewing",
    "offer",
    "accepted",
    "declined",
    "rejected",
}
INTERVIEW_STAGES = {"interviewing", "offer", "accepted"}
OFFER_STAGES = {"offer", "accepted"}
# Usage rows that cost (or may have cost) money, as spend.py counts them.
COUNTED_USAGE = ("reserved", "settled", "uncertain")
# A source is stale when it hasn't succeeded for this many intervals.
STALE_INTERVALS = 3

FUNNEL_STEPS = (
    ("discovered", "Found"),
    ("assessed", "Assessed"),
    ("high", "High priority"),
    ("shortlisted", "Shortlisted or applied"),
    ("applied", "Applied"),
    ("responded", "Employer responded"),
    ("interview", "Interview"),
    ("offer", "Offer"),
)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# --- pure helpers (unit tested without a database) ------------------------------


@dataclass(frozen=True)
class Rate:
    numerator: int
    denominator: int

    @property
    def percent(self) -> float | None:
        """None when there's nothing to divide by (AC-34), never 0%."""
        if self.denominator == 0:
            return None
        return 100.0 * self.numerator / self.denominator


@dataclass(frozen=True)
class Spread:
    """Days between two dates over a sample: count, median and 90th percentile."""

    count: int
    median_days: float | None
    p90_days: float | None
    missing: int = 0  # items with a date missing, left out of the sample
    dropped: int = 0  # negative spans, left out as data errors


def _median(sorted_values: list[float]) -> float:
    """The middle value, or the mean of the middle two."""
    n = len(sorted_values)
    mid = n // 2
    if n % 2:
        return sorted_values[mid]
    return (sorted_values[mid - 1] + sorted_values[mid]) / 2


def _percentile(sorted_values: list[float], fraction: float) -> float:
    """Nearest-rank percentile."""
    n = len(sorted_values)
    rank = max(1, math.ceil(round(fraction * n, 9)))
    return sorted_values[min(rank, n) - 1]


def spread(pairs: list[tuple[datetime | None, datetime | None]]) -> Spread:
    """(start, end) pairs to a Spread in days."""
    values, missing, dropped = [], 0, 0
    for start, end in pairs:
        if start is None or end is None:
            missing += 1
            continue
        days = (end - start).total_seconds() / 86400
        if days < 0:
            dropped += 1
            continue
        values.append(days)
    if not values:
        return Spread(0, None, None, missing, dropped)
    values.sort()
    return Spread(
        len(values),
        _median(values),
        _percentile(values, 0.9),
        missing,
        dropped,
    )


def stages_reached(current: str, history: list[str]) -> set[str]:
    return {current, *history}


# --- result shapes ---------------------------------------------------------------


@dataclass(frozen=True)
class SourceMetrics:
    label: str
    provider: str | None  # None for jobs not from a feed
    first_source: int  # opportunities this source found first
    listed: int  # opportunities this source listed at all (all-source view)
    high: int
    applied: int
    runs: Counter = field(default_factory=Counter)  # outcome -> count
    run_time: Spread | None = None
    fetched: int = 0
    new: int = 0
    parse_errors: int = 0
    deferred: int = 0
    last_success_at: datetime | None = None
    enabled: bool = False
    stale: bool = False


@dataclass(frozen=True)
class UsageRow:
    operation: str
    model: str
    calls: int
    micros: int


@dataclass(frozen=True)
class Metrics:
    days: int
    since: datetime | None
    funnel: list[tuple[str, str, int]]  # key, label, count
    applications: int  # attempts submitted in the window
    applied_jobs: int  # unique jobs those attempts were for
    response_rate: Rate
    interview_rate: Rate
    referral_interview_rate: Rate
    rejected: int
    no_response: int
    awaiting: int
    discovery_to_application: Spread
    application_to_response: Spread
    posting_to_discovery: Spread
    posted_date_coverage: Rate
    sources: list[SourceMetrics]
    usage: list[UsageRow]
    usage_micros: int


# --- loading ---------------------------------------------------------------------


async def compute(user_id: str, days: int = DEFAULT_WINDOW) -> Metrics:
    if days not in WINDOWS:
        days = DEFAULT_WINDOW
    now = _now()
    since = now - timedelta(days=days) if days else None

    async with async_db.get_db_session() as session:
        opp_query = Select(
            CareerOpportunities.pkid,
            CareerOpportunities.first_seen_at,
            CareerOpportunities.posted_at,
            CareerOpportunities.posted_date_source,
            CareerOpportunities.review_state,
        ).where(CareerOpportunities.user_id == user_id)
        opportunities = (await session.execute(opp_query)).all()

        assessments = (
            await session.execute(
                Select(
                    CareerAssessments.opportunity_id,
                    CareerAssessments.date_created,
                    CareerAssessments.priority,
                ).where(CareerAssessments.user_id == user_id)
            )
        ).all()
        applications = (
            await session.execute(
                Select(
                    CareerApplications.pkid,
                    CareerApplications.opportunity_id,
                    CareerApplications.submitted_at,
                    CareerApplications.stage,
                    CareerApplications.channel,
                ).where(CareerApplications.user_id == user_id)
            )
        ).all()
        events = (
            await session.execute(
                Select(
                    CareerEvents.application_id,
                    CareerEvents.event_type,
                    CareerEvents.event_at,
                    CareerEvents.encrypted_details,
                ).where(
                    CareerEvents.user_id == user_id,
                    CareerEvents.application_id.is_not(None),
                    CareerEvents.event_type.in_(("stage", "interview")),
                )
            )
        ).all()
        identity_rows = (
            await session.execute(
                Select(
                    CareerOpportunitySources.opportunity_id,
                    CareerOpportunitySources.discovered_at,
                    CareerOpportunitySources.search_source_id,
                ).where(CareerOpportunitySources.user_id == user_id)
            )
        ).all()
        sources = (
            (
                await session.execute(
                    Select(CareerSearchSources).where(
                        CareerSearchSources.user_id == user_id
                    )
                )
            )
            .scalars()
            .all()
        )
        run_query = Select(
            CareerSearchRuns.source_id,
            CareerSearchRuns.started_at,
            CareerSearchRuns.ended_at,
            CareerSearchRuns.outcome,
            CareerSearchRuns.counts_json,
        ).where(CareerSearchRuns.user_id == user_id)
        usage_query = Select(
            CareerUsageLedger.operation,
            CareerUsageLedger.model,
            CareerUsageLedger.actual_micros,
            CareerUsageLedger.reserved_micros,
        ).where(
            CareerUsageLedger.user_id == user_id,
            CareerUsageLedger.status.in_(COUNTED_USAGE),
        )
        if since is not None:
            run_query = run_query.where(CareerSearchRuns.started_at >= since)
            usage_query = usage_query.where(CareerUsageLedger.reserved_at >= since)
        runs = (await session.execute(run_query)).all()
        usage = (await session.execute(usage_query)).all()

    def in_window(moment: datetime | None) -> bool:
        return moment is not None and (since is None or moment >= since)

    # Latest assessment per opportunity decides its tier.
    latest: dict[str, tuple[datetime, str]] = {}
    for opp_id, created, priority in assessments:
        if opp_id not in latest or created > latest[opp_id][0]:
            latest[opp_id] = (created, priority)

    # Stage history per application, from the encrypted stage events.
    history: dict[str, list[tuple[str, datetime]]] = {}
    for app_id, event_type, event_at, details in events:
        if event_type == "interview":
            stage = "interviewing"
        else:
            try:
                stage = json.loads(decrypt_text(details)).get("to") if details else None
            except DecryptionError, ValueError, AttributeError:
                stage = None  # undecryptable or bad JSON: no history from it
        if stage:
            history.setdefault(app_id, []).append((stage, event_at))

    apps_by_opp: dict[str, list] = {}
    for app in applications:
        apps_by_opp.setdefault(app.opportunity_id, []).append(app)

    def reached(app) -> set[str]:
        return stages_reached(app.stage, [s for s, _ in history.get(app.pkid, [])])

    # --- funnel: unique opportunities first seen in the window -----------------
    cohort = [o for o in opportunities if in_window(o.first_seen_at)]
    steps = Counter()
    high_ids: set[str] = set()
    applied_ids: set[str] = set()
    for opp in cohort:
        submitted = [a for a in apps_by_opp.get(opp.pkid, []) if a.submitted_at]
        stages = set().union(*(reached(a) for a in submitted)) if submitted else set()
        tier = latest.get(opp.pkid, (None, None))[1]
        flags = {
            "discovered": True,
            "assessed": opp.pkid in latest,
            "high": tier in HIGH_TIERS,
            "shortlisted": opp.review_state == "shortlisted" or bool(submitted),
            "applied": bool(submitted),
            "responded": bool(stages & RESPONSE_STAGES),
            "interview": bool(stages & INTERVIEW_STAGES),
            "offer": bool(stages & OFFER_STAGES),
        }
        steps.update(k for k, on in flags.items() if on)
        if flags["high"]:
            high_ids.add(opp.pkid)
        if flags["applied"]:
            applied_ids.add(opp.pkid)
    funnel = [(key, label, steps[key]) for key, label in FUNNEL_STEPS]

    # --- conversion and timings: attempts submitted in the window --------------
    first_seen = {o.pkid: o.first_seen_at for o in opportunities}
    attempts = [a for a in applications if in_window(a.submitted_at)]
    responded = [a for a in attempts if reached(a) & RESPONSE_STAGES]
    interviewed = [a for a in attempts if reached(a) & INTERVIEW_STAGES]
    referrals = [a for a in attempts if a.channel == "referral"]

    def first_response_at(app) -> datetime | None:
        times = [t for s, t in history.get(app.pkid, []) if s in RESPONSE_STAGES]
        return min(times) if times else None

    # Discovery to application: the first submitted attempt per job only.
    earliest: dict[str, datetime] = {}
    for a in attempts:
        if (
            a.opportunity_id not in earliest
            or a.submitted_at < earliest[a.opportunity_id]
        ):
            earliest[a.opportunity_id] = a.submitted_at

    reliable = [o for o in cohort if o.posted_date_source == "posting"]

    # --- sources ---------------------------------------------------------------
    first_row: dict[str, tuple[datetime, str | None]] = {}
    listed_by: dict[str | None, set[str]] = {}
    for opp_id, discovered_at, source_id in identity_rows:
        known = first_row.get(opp_id)
        if known is None or discovered_at < known[0]:
            first_row[opp_id] = (discovered_at, source_id)
        if source_id is not None:
            listed_by.setdefault(source_id, set()).add(opp_id)
    cohort_ids = {o.pkid for o in cohort}
    found_first: dict[str | None, set[str]] = {}
    for opp_id in cohort_ids:
        source_id = first_row.get(opp_id, (None, None))[1]
        found_first.setdefault(source_id, set()).add(opp_id)

    runs_by_source: dict[str, list] = {}
    for run in runs:
        runs_by_source.setdefault(run.source_id, []).append(run)

    source_rows = []
    for s in sorted(sources, key=lambda s: (s.company_name.lower(), s.provider)):
        mine = found_first.get(s.pkid, set())
        source_runs = runs_by_source.get(s.pkid, [])
        totals = Counter()
        for run in source_runs:
            counts = run.counts_json if isinstance(run.counts_json, dict) else {}
            for key in ("fetched", "new", "parse_errors", "deferred"):
                value = counts.get(key)
                totals[key] += value if isinstance(value, int) else 0
        interval = timedelta(minutes=s.interval_minutes * STALE_INTERVALS)
        last_ok = s.last_success_at
        adapter = ADAPTERS.get(s.provider)
        source_rows.append(
            SourceMetrics(
                label=f"{s.company_name} ({adapter.label if adapter else 'Web search'})",
                provider=s.provider,
                first_source=len(mine),
                listed=len(listed_by.get(s.pkid, set()) & cohort_ids),
                high=len(mine & high_ids),
                applied=len(mine & applied_ids),
                runs=Counter(r.outcome for r in source_runs),
                run_time=spread(
                    [
                        (r.started_at, r.ended_at)
                        for r in source_runs
                        if r.outcome != "running"
                    ]
                ),
                fetched=totals["fetched"],
                new=totals["new"],
                parse_errors=totals["parse_errors"],
                deferred=totals["deferred"],
                last_success_at=last_ok,
                enabled=bool(s.enabled),
                stale=bool(s.enabled)
                and (last_ok is None or now - last_ok > interval)
                and s.date_created < now - interval,
            )
        )
    # Jobs whose first row has no feed: pasted by hand, or from a removed feed.
    manual = found_first.get(None, set())
    if manual:
        source_rows.append(
            SourceMetrics(
                label="Pasted by hand or a removed source",
                provider=None,
                first_source=len(manual),
                listed=len(manual),
                high=len(manual & high_ids),
                applied=len(manual & applied_ids),
            )
        )

    # --- usage -----------------------------------------------------------------
    usage_totals: dict[tuple[str, str], list[int]] = {}
    for operation, model, actual, reserved in usage:
        entry = usage_totals.setdefault((operation, model), [0, 0])
        entry[0] += 1
        entry[1] += actual if actual is not None else reserved
    usage_rows = [
        UsageRow(op, model, calls, micros)
        for (op, model), (calls, micros) in sorted(usage_totals.items())
    ]

    return Metrics(
        days=days,
        since=since,
        funnel=funnel,
        applications=len(attempts),
        applied_jobs=len({a.opportunity_id for a in attempts}),
        response_rate=Rate(len(responded), len(attempts)),
        interview_rate=Rate(len(interviewed), len(attempts)),
        referral_interview_rate=Rate(
            len([a for a in referrals if reached(a) & INTERVIEW_STAGES]), len(referrals)
        ),
        rejected=sum(1 for a in attempts if "rejected" in reached(a)),
        no_response=sum(1 for a in attempts if a.stage == "no_response"),
        awaiting=sum(1 for a in attempts if a.stage == "submitted"),
        discovery_to_application=spread(
            [(first_seen.get(opp_id), at) for opp_id, at in earliest.items()]
        ),
        application_to_response=spread(
            [(a.submitted_at, first_response_at(a)) for a in responded]
        ),
        posting_to_discovery=spread([(o.posted_at, o.first_seen_at) for o in reliable]),
        posted_date_coverage=Rate(len(reliable), len(cohort)),
        sources=source_rows,
        usage=usage_rows,
        usage_micros=sum(r.micros for r in usage_rows),
    )
