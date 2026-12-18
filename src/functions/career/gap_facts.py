# -*- coding: utf-8 -*-
"""
"I have this" on a fit gap (E9c, docs/career/E9_RESUME_GAPS.md).

The owner writes one fact for a theme marked have_it or partial. It goes into the
profile draft under one of their employment records, with
verification="owner_confirmed" and source_ref="gap:<theme id>", and is
approved like any other profile edit. Facts live only in the profile; the
link back to the theme is that source_ref, so nothing here is stored twice.

Only employment records take a fact: Skills and Projects in the profile are
plain text lists with no source_ref, and E9d's résumé check needs it.

Once a version holding the fact is approved, the theme lists the jobs it
came from whose newest assessment used an older profile, and the owner
picks which to re-assess. Each one is an ordinary qualification work item;
nothing is re-assessed automatically.
"""

from dataclasses import dataclass, field
from enum import StrEnum

from sqlalchemy import Select

from ...db_init import async_db
from ...db_tables import CareerUsageLedger
from ...settings import settings
from .. import openai_api
from . import work_queue
from .gap_service import HAS_EXPERIENCE, GapGroup, GapReport
from .profile_domain import (
    CareerFact,
    CareerProfileV1,
    _fact_key,
    _new_fact_id,
)
from .profile_service import profile_store

STATEMENT_MAX = 1000
UNIT_MAX = 40
# Average of this many recent qualification calls is the per-job estimate.
ESTIMATE_SAMPLE = 20


def source_ref(theme_id: str) -> str:
    return f"gap:{theme_id}"


class AddOutcome(StrEnum):
    ADDED = "fact_added"
    NOT_FOUND = "not_found"  # no such theme, or not marked have_it/partial
    NO_PROFILE = "fact_no_profile"
    WIZARD_OPEN = "fact_wizard_open"
    BAD_ROLE = "fact_bad_role"
    EMPTY = "fact_empty"
    DUPLICATE = "fact_duplicate"


@dataclass(frozen=True)
class GapFact:
    role: str
    statement: str
    metric: str | None


@dataclass(frozen=True)
class GapJob:
    opportunity_id: str
    title: str
    company: str | None
    current: bool  # newest assessment already used the active profile


@dataclass
class HaveItView:
    approved: list[GapFact] = field(default_factory=list)
    pending: list[GapFact] = field(default_factory=list)  # in the draft only
    jobs: list[GapJob] = field(default_factory=list)

    @property
    def stale_jobs(self) -> list[GapJob]:
        return [j for j in self.jobs if not j.current]


def role_label(role) -> str:
    return f"{role.title}, {role.employer} ({role.start} to {role.end or 'present'})"


def roles(profile: CareerProfileV1 | None) -> list[tuple[int, str]]:
    return [
        (i, role_label(r)) for i, r in enumerate(profile.employment if profile else ())
    ]


def _facts_for(profile: CareerProfileV1 | None, ref: str) -> list[tuple[str, GapFact]]:
    found = []
    for role in profile.employment if profile else ():
        for fact in role.facts:
            if fact.source_ref == ref:
                metric = None
                if fact.metric_value is not None:
                    metric = f"{fact.metric_value:g} {fact.metric_unit or ''}".strip()
                found.append(
                    (fact.id, GapFact(role_label(role), fact.statement, metric))
                )
    return found


def _theme_id(group: GapGroup) -> str | None:
    return group.theme_id if group.status in HAS_EXPERIENCE else None


async def add_fact(
    user_id: str,
    report: GapReport,
    key: str,
    role_index: int,
    statement: str,
    metric_value: float | None = None,
    metric_unit: str | None = None,
) -> AddOutcome:
    """
    Adds one owner-confirmed fact to the profile draft (starting a draft
    from the approved version when there is none). Refused while the
    profile wizard is open: saving a draft ends the wizard session, which
    would throw away the steps the owner hasn't finished.
    """
    group = next((g for g in report.groups if g.key == key), None)
    theme_id = _theme_id(group) if group else None
    if theme_id is None:
        return AddOutcome.NOT_FOUND
    statement = " ".join(statement.split())[:STATEMENT_MAX]
    if not statement:
        return AddOutcome.EMPTY
    state = await profile_store.get_state(user_id)
    if state.wizard_state is not None:
        return AddOutcome.WIZARD_OPEN
    base = state.draft or state.active
    if base is None or not base.employment:
        return AddOutcome.NO_PROFILE
    if not 0 <= role_index < len(base.employment):
        return AddOutcome.BAD_ROLE
    role = base.employment[role_index]
    key_ = _fact_key(role.employer, statement)
    if any(_fact_key(role.employer, f.statement) == key_ for f in role.facts):
        return AddOutcome.DUPLICATE

    taken = base.fact_ids() | (state.active.fact_ids() if state.active else set())
    unit = (metric_unit or "").strip()[:UNIT_MAX] or None
    fact = CareerFact(
        id=_new_fact_id(taken),
        statement=statement,
        metric_value=metric_value,
        metric_unit=unit if metric_value is not None else None,
        verification="owner_confirmed",
        source_ref=source_ref(theme_id),
    )
    employment = list(base.employment)
    employment[role_index] = role.model_copy(update={"facts": (*role.facts, fact)})
    await profile_store.save_draft(
        user_id, base.model_copy(update={"employment": tuple(employment)})
    )
    return AddOutcome.ADDED


async def have_it_views(user_id: str, report: GapReport) -> dict[str, HaveItView]:
    """By group key, for each theme marked have_it or partial."""
    state = await profile_store.get_state(user_id)
    active = await profile_store.active_version(user_id)
    active_id = active[0] if active else None
    views: dict[str, HaveItView] = {}
    for group in report.with_status(*HAS_EXPERIENCE):
        if not group.theme_id:
            continue
        ref = source_ref(group.theme_id)
        approved = _facts_for(state.active, ref)
        approved_ids = {fid for fid, _ in approved}
        view = HaveItView(
            approved=[f for _, f in approved],
            pending=[
                f for fid, f in _facts_for(state.draft, ref) if fid not in approved_ids
            ],
        )
        seen: set[str] = set()
        for item in group.items:
            if item.opportunity_id in seen:
                continue
            seen.add(item.opportunity_id)
            view.jobs.append(
                GapJob(
                    item.opportunity_id,
                    item.job_title,
                    item.company,
                    current=active_id is not None
                    and item.profile_version_id == active_id,
                )
            )
        views[group.key] = view
    return views


async def estimate_micros(user_id: str) -> int | None:
    """
    Typical cost of one assessment: the average of this user's recent
    settled qualification calls on the current model. None before the
    first one, or when no qualification model is set.
    """
    model = openai_api.model_for("career_qualification")
    if not model or model not in settings.openai_model_prices:
        return None
    async with async_db.get_db_session() as session:
        costs = (
            (
                await session.execute(
                    Select(CareerUsageLedger.actual_micros)
                    .where(
                        CareerUsageLedger.user_id == user_id,
                        CareerUsageLedger.operation == "qualification",
                        CareerUsageLedger.model == model,
                        CareerUsageLedger.status == "settled",
                        CareerUsageLedger.actual_micros.is_not(None),
                    )
                    .order_by(CareerUsageLedger.settled_at.desc())
                    .limit(ESTIMATE_SAMPLE)
                )
            )
            .scalars()
            .all()
        )
    return round(sum(costs) / len(costs)) if costs else None


async def reassess(
    user_id: str, report: GapReport, key: str, opportunity_ids: list[str]
) -> int | None:
    """
    Queues the chosen jobs (only ones this theme came from). Returns how
    many were queued, or None when there is no such have_it/partial theme.
    """
    group = next((g for g in report.groups if g.key == key), None)
    if group is None or _theme_id(group) is None:
        return None
    allowed = {i.opportunity_id for i in group.items}
    queued = 0
    for opportunity_id in dict.fromkeys(opportunity_ids):
        if opportunity_id not in allowed:
            continue
        result, _ = await work_queue.enqueue_qualification(
            user_id, opportunity_id, retry_failed=True
        )
        if result in (
            work_queue.QueueResult.QUEUED,
            work_queue.QueueResult.ALREADY_QUEUED,
        ):
            queued += 1
    return queued
