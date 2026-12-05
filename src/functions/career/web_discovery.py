# -*- coding: utf-8 -*-
"""
Web discovery (spec 8.4, FR-09, AC-30): a search the user wrote, run with
OpenAI's web search tool, and the pages it cites checked before anything
counts as a job.

- The query is the user's own words, shown on the Sources page; nothing
  from the profile, policy or résumé is sent (spec 8.1). One Responses call
  per run, store=False, at most MAX_SEARCH_CALLS searches, through the
  spend caps (tokens plus the per-search fee, CAREER_WEB_SEARCH_CALL_USD).
- Leads come only from the tool's url_citation annotations, never from the
  model's text, so it can't invent a link. At most MAX_LEADS_PER_RUN are
  checked a run.
- Each lead is fetched with page_fetch (every redirect hop checked, AC-21).
  It's a verified job only when the page is a posting (JSON-LD JobPosting,
  or a known job board's posting URL) with a usable description; it then
  goes through the same import, dedup, triage and assessment as a feed job.
  Anything else is stored as an unverified lead (career_leads) for the user
  to import or dismiss, and can never raise an alert.
- A dismissed or imported lead is never re-checked; a known job is only
  "seen again".

Author:
    Mike Ryan
    MIT Licensed
"""

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from loguru import logger
from sqlalchemy import Select, func, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ...db_init import async_db
from ...db_tables import CareerLeads, CareerSearchSources
from ...settings import settings
from ..ai import require_client
from ..encrypt import decrypt_text, encrypt_text
from ..page_fetch import fetch_html
from . import spend
from .feed_fetch import FeedResult
from .job_urls import canonical_url, provider_identity
from .opportunity_import import apply_page
from .opportunity_service import ImportInput, import_opportunity
from .oracle_jobs import posting_html
from .providers import FeedJob

MAX_SEARCH_CALLS = 3
MAX_LEADS_PER_RUN = 10
# Search results are input tokens nobody can count before the call. Reserve
# for this many per search, so the caps see the worst case.
RESULT_TOKENS_PER_SEARCH = 20_000
MAX_QUERY_CHARS = 300
MIN_INTERVAL_MINUTES = 360  # spec 8.5: web search every 6 hours at most

SCOPES = {
    "job_boards": "Job boards only (Greenhouse, Lever, Ashby, Workday, ...)",
    "web": "The whole web",
}
# Public job-board hosts. Their posting pages are the ones that can be
# fetched and verified; subdomains are included by the tool.
JOB_BOARD_DOMAINS = (
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "myworkdayjobs.com",
    "smartrecruiters.com",
    "workable.com",
    "icims.com",
    "jobvite.com",
    "bamboohr.com",
    "recruitee.com",
    "teamtailor.com",
    "breezy.hr",
    "jazzhr.com",
    "applytojob.com",
    "rippling-ats.com",
    "pinpointhq.com",
)

INSTRUCTIONS = (
    "You find current job postings on the web. Search for openings that match "
    "the user's query. Prefer the employer's own careers page or its job "
    "board (Greenhouse, Lever, Ashby, Workday and similar) over aggregator "
    "sites. For each opening you find, give its title and employer and cite "
    "the posting page itself. Only list openings you saw in the search "
    "results; never guess a link, date, salary or requisition number. If you "
    "find none, say so."
)

LEAD_REASONS = {
    "fetch_failed": "The page couldn't be read",
    "not_a_posting": "Not recognisably a job posting",
    "no_description": "No job description on the page",
}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()


def tool_config(scope: str) -> dict[str, Any]:
    tool: dict[str, Any] = {"type": "web_search", "search_context_size": "low"}
    if scope == "job_boards":
        tool["filters"] = {"allowed_domains": list(JOB_BOARD_DOMAINS)}
    return tool


@dataclass
class SearchAnswer:
    citations: list[tuple[str, str]] = field(default_factory=list)  # (url, title)
    search_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _citations(item: Any):
    """The (url, title) of each url_citation annotation in a message item."""
    for part in _get(item, "content", None) or []:
        for note in _get(part, "annotations", None) or []:
            if _get(note, "type") != "url_citation":
                continue
            url = _get(note, "url")
            if not isinstance(url, str):
                continue
            title = _get(note, "title")
            yield url, (title[:300] if isinstance(title, str) else "")


def read_response(response: Any) -> SearchAnswer:
    """
    The cited URLs (in order, once each), the number of search calls and
    the token usage. Only url_citation annotations count: a URL that's only
    in the model's text is ignored.
    """
    answer = SearchAnswer()
    seen: set[str] = set()
    for item in _get(response, "output", None) or []:
        kind = _get(item, "type")
        if kind == "web_search_call":
            answer.search_calls += 1
        elif kind == "message":
            for url, title in _citations(item):
                if url not in seen:
                    seen.add(url)
                    answer.citations.append((url, title))
    usage = _get(response, "usage")
    answer.input_tokens = _get(usage, "input_tokens", 0) or 0
    answer.output_tokens = _get(usage, "output_tokens", 0) or 0
    return answer


async def call_search(model: str, query: str, scope: str, max_output: int) -> Any:
    """The one network call to OpenAI. Tests replace it."""
    client = require_client("career web discovery")
    return await client.responses.create(
        model=model,
        instructions=INSTRUCTIONS,
        input=f"Find current job openings for: {query}",
        tools=[tool_config(scope)],
        max_tool_calls=MAX_SEARCH_CALLS,
        max_output_tokens=max_output,
        store=False,
        timeout=settings.career_model_timeout_seconds,
    )


def fee_micros(calls: int) -> int:
    price = settings.career_web_search_call_usd or 0
    return spend.usd_to_micros(price * calls)


def query_of(source: CareerSearchSources) -> str:
    return decrypt_text(source.encrypted_query) if source.encrypted_query else ""


def _is_timeout(exc: BaseException) -> bool:
    from .work_queue import is_timeout  # one definition; imported late (cycle)

    return is_timeout(exc)


async def search(user, source: CareerSearchSources) -> tuple[FeedResult, SearchAnswer]:
    """Runs the search. A FeedResult carries the error code when it fails."""
    query = query_of(source)
    if settings.career_web_search_call_usd is None:
        return FeedResult(
            ok=False, error=f"spend_{spend.Refusal.NO_PRICE}"
        ), SearchAnswer()
    try:
        reservation = await spend.reserve(
            user,
            "discovery",
            len(INSTRUCTIONS) + len(query),
            extra_input_tokens=RESULT_TOKENS_PER_SEARCH * MAX_SEARCH_CALLS,
            extra_micros=fee_micros(MAX_SEARCH_CALLS),
        )
    except spend.SpendRefused as refused:
        return FeedResult(ok=False, error=f"spend_{refused.reason}"), SearchAnswer()
    try:
        response = await call_search(
            reservation.model,
            query,
            source.search_scope or "job_boards",
            reservation.max_output_tokens,
        )
    except Exception as exc:  # the API: network, rate limit, server error
        if _is_timeout(exc):
            await spend.mark_uncertain(reservation)  # possibly billed
            return FeedResult(ok=False, error="timeout"), SearchAnswer()
        await spend.release(reservation, "api_error")
        logger.warning(f"career web discovery call failed: {type(exc).__name__}")
        return FeedResult(ok=False, error="api_error"), SearchAnswer()
    answer = read_response(response)
    await spend.settle(
        reservation,
        answer.input_tokens,
        answer.output_tokens,
        extra_micros=fee_micros(answer.search_calls),
    )
    return FeedResult(ok=True), answer


async def _lead_state(user_id: str, hashed: str) -> str | None:
    async with async_db.get_db_session() as session:
        return (
            await session.execute(
                Select(CareerLeads.state).where(
                    CareerLeads.user_id == user_id, CareerLeads.url_hash == hashed
                )
            )
        ).scalar_one_or_none()


async def save_lead(
    user_id: str, source_id: str, url: str, title: str, reason: str
) -> None:
    now = _now()
    async with async_db.get_db_session() as session:
        await session.execute(
            sqlite_insert(CareerLeads)
            .values(
                pkid=str(uuid.uuid4()),
                user_id=user_id,
                source_id=source_id,
                url_hash=url_hash(url),
                encrypted_url=encrypt_text(url),
                encrypted_title=encrypt_text(title) if title else None,
                reason=reason,
                state="new",
                first_seen_at=now,
                last_seen_at=now,
                times_seen=1,
                key_version=1,
            )
            .on_conflict_do_update(
                index_elements=["user_id", "url_hash"],
                set_={
                    "last_seen_at": now,
                    "times_seen": CareerLeads.times_seen + 1,
                    "reason": reason,
                },
            )
        )
        await session.commit()


async def ingest(
    user, source: CareerSearchSources, answer: SearchAnswer, counts, *, transport=None
) -> None:
    """Checks each cited page; imports postings, keeps the rest as leads."""
    counts.fetched = len(answer.citations)
    counts.extra["search_calls"] = answer.search_calls
    await check_links(
        user,
        source,
        answer.citations,
        counts,
        source_type="web_search",
        source_label=f"Web search: {source.company_name}",
        limit=MAX_LEADS_PER_RUN,
        transport=transport,
    )


def _bump(counts, key: str) -> None:
    counts.extra[key] = counts.extra.get(key, 0) + 1


async def check_links(
    user,
    source: CareerSearchSources,
    links: list[tuple[str, str]],
    counts,
    *,
    source_type: str,
    source_label: str,
    limit: int,
    transport=None,
) -> None:
    """
    (url, title) pairs from a search or an alert email: each page is fetched
    (per-hop checks) and imported only if it's a posting with a usable
    description that passes triage; anything else is kept as a lead. A
    dismissed or imported lead isn't fetched again. At most `limit` pages;
    the rest count as deferred.
    """
    # Late imports: source_service imports this module.
    from .policy_service import policy_store
    from .source_service import _keywords

    policy = await policy_store.active_version(user.user_id)
    keywords = _keywords(policy[1] if policy else None)
    checked: set[str] = set()
    for raw_url, title in links:
        url = canonical_url(raw_url)
        if not url:
            _bump(counts, "bad_links")
            continue
        if url in checked:
            continue
        if len(checked) >= limit:
            counts.deferred += 1
            continue
        checked.add(url)
        if await _lead_state(user.user_id, url_hash(url)) in ("dismissed", "imported"):
            _bump(counts, "leads_skipped")
            continue
        await _check_one(
            user, source, url, title, counts, keywords,
            source_type=source_type, source_label=source_label, transport=transport,
        )  # fmt: skip


async def _check_one(
    user, source, url, title, counts, keywords, *, source_type, source_label,
    transport,
) -> None:  # fmt: skip
    from .source_service import passes_triage
    from .work_queue import enqueue_qualification

    fetched = await fetch_html(url, transport=transport)
    if fetched is None:
        await save_lead(user.user_id, source.pkid, url, title, "fetch_failed")
        _bump(counts, "leads")
        return
    item = ImportInput(
        source_type=source_type,
        source_label=source_label[:100],
        # From the page itself (apply_page fills them).
        title=None,
        company=None,
        canonical_url=url,
        provider_key=provider_identity(url),
        search_source_id=source.pkid,
    )
    # Oracle recruiting pages are empty shells; this reads their posting API.
    page = apply_page(
        item, await posting_html(fetched[0], fetched[1], transport=transport)
    )
    if page.posting is None and item.provider_key is None:
        reason = "not_a_posting"
    elif not item.description.is_adequate:
        reason = "no_description"
    else:
        reason = None
    if reason:
        await save_lead(user.user_id, source.pkid, url, title, reason)
        _bump(counts, "leads")
        return

    job = FeedJob(
        external_id="",
        title=item.title or "",
        url=url,
        location=item.location,
        requisition_id=item.requisition_id,
        posted_at=item.posted_at,
        paragraphs=tuple(p.text for p in item.description.paragraphs),
    )
    if not passes_triage(job, keywords):
        counts.skipped_triage += 1
        return
    counts.matched += 1
    outcome = await import_opportunity(user.user_id, item)
    if outcome.created:
        counts.new += 1
    else:
        counts.seen_again += 1
    # A page that was fetched and parsed as a posting: a verified job,
    # alerting like any other once assessed.
    result, _ = await enqueue_qualification(
        user.user_id, outcome.opportunity_id, alert=True
    )
    if result.value == "queued":
        counts.queued += 1
    # An earlier unverified lead for this page is now a real job.
    await _mark_imported(user.user_id, url_hash(url), outcome.opportunity_id)


async def _mark_imported(user_id: str, hashed: str, opportunity_id: str) -> None:
    async with async_db.get_db_session() as session:
        await session.execute(
            update(CareerLeads)
            .where(
                CareerLeads.user_id == user_id,
                CareerLeads.url_hash == hashed,
                CareerLeads.state == "new",
            )
            .values(state="imported", opportunity_id=opportunity_id)
        )
        await session.commit()


# --- the leads page -------------------------------------------------------------


@dataclass(frozen=True)
class Lead:
    pkid: str
    url: str
    title: str | None
    reason: str
    source_name: str | None
    first_seen_at: datetime
    times_seen: int


async def list_leads(user_id: str, limit: int = 100) -> list[Lead]:
    async with async_db.get_db_session() as session:
        rows = (
            await session.execute(
                Select(CareerLeads, CareerSearchSources.company_name)
                .outerjoin(
                    CareerSearchSources,
                    (CareerSearchSources.pkid == CareerLeads.source_id)
                    & (CareerSearchSources.user_id == user_id),
                )
                .where(CareerLeads.user_id == user_id, CareerLeads.state == "new")
                .order_by(CareerLeads.first_seen_at.desc())
                .limit(limit)
            )
        ).all()
    return [
        Lead(
            pkid=lead.pkid,
            url=decrypt_text(lead.encrypted_url),
            title=decrypt_text(lead.encrypted_title) if lead.encrypted_title else None,
            reason=lead.reason,
            source_name=name,
            first_seen_at=lead.first_seen_at,
            times_seen=lead.times_seen,
        )
        for lead, name in rows
    ]


async def count_new_leads(user_id: str) -> int:
    async with async_db.get_db_session() as session:
        return (
            await session.execute(
                Select(func.count()).where(
                    CareerLeads.user_id == user_id, CareerLeads.state == "new"
                )
            )
        ).scalar_one()


async def lead_url(user_id: str, lead_id: str) -> str | None:
    """The URL of the user's own new lead, else None."""
    async with async_db.get_db_session() as session:
        row = (
            await session.execute(
                Select(CareerLeads).where(
                    CareerLeads.user_id == user_id,
                    CareerLeads.pkid == lead_id,
                    CareerLeads.state == "new",
                )
            )
        ).scalar_one_or_none()
    return decrypt_text(row.encrypted_url) if row else None


async def set_lead_state(
    user_id: str, lead_id: str, state: str, opportunity_id: str | None = None
) -> bool:
    async with async_db.get_db_session() as session:
        result = await session.execute(
            update(CareerLeads)
            .where(
                CareerLeads.user_id == user_id,
                CareerLeads.pkid == lead_id,
                CareerLeads.state == "new",
            )
            .values(state=state, opportunity_id=opportunity_id)
        )
        await session.commit()
    return result.rowcount == 1
