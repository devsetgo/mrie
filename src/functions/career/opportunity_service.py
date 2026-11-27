# -*- coding: utf-8 -*-
"""
Opportunity storage: import with deterministic dedup, plus the reads the
list and detail pages need.

Identity (spec 9.2), strongest first:
  provider:<board>:<id>     a known job board's posting ID (job_urls.py)
  req:<company>:<req id>    same employer + its requisition ID
  url:<canonical url>       the canonical posting URL
  paste:<hash>              the exact same company, title and text pasted
An import is matched on every key it has, and a source row is stored for
each, so a later import that shares any one of them finds the same
opportunity. Same company and title alone is never a match: those are only
shown as possible duplicates (AC-10).

Every function takes the user_id from the route's ModuleUser and filters on
it (E0_ASSESSMENT.md section 7). The fetch happens before import_opportunity
is called: no network call inside the transaction (spec 9.1 step 4).

Author:
    Mike Ryan
    MIT Licensed
"""

import hashlib
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from loguru import logger
from sqlalchemy import Select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from ...db_init import async_db
from ...db_tables import (
    CareerCompanies,
    CareerJobSnapshots,
    CareerOpportunities,
    CareerOpportunitySources,
)
from .job_text import MIN_DESCRIPTION_CHARS, Description

_COMPANY_SUFFIXES = {
    "inc", "incorporated", "llc", "l.l.c", "ltd", "limited", "corp",
    "corporation", "co", "company", "plc", "gmbh", "ag", "sa", "bv", "lp", "llp",
}  # fmt: skip


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"[^\w]+", " ", text).strip()


def normalize_company(name: str) -> str:
    """'Example Co., Inc.' -> 'example'. Conservative: only legal suffixes go."""
    words = _fold(name).split()
    while len(words) > 1 and words[-1] in _COMPANY_SUFFIXES:
        words.pop()
    return " ".join(words)


def normalize_title(title: str) -> str:
    return _fold(title)


@dataclass
class ImportInput:
    source_type: str  # manual_paste, manual_url
    source_label: str
    title: str | None
    company: str | None
    company_confidential: bool = False
    canonical_url: str | None = None
    provider_key: str | None = None
    requisition_id: str | None = None
    location: str | None = None
    remote_mode: str = "unknown"
    posted_at: datetime | None = None
    posted_date_source: str | None = None
    description: Description | None = None
    fetch_status: str = "not_fetched"
    problems: list[str] = field(default_factory=list)

    def identity_keys(self) -> list[str]:
        keys = []
        if self.provider_key:
            keys.append(self.provider_key)
        if self.requisition_id and self.company:
            keys.append(
                f"req:{normalize_company(self.company)}:{self.requisition_id.strip().casefold()}"
            )
        if self.canonical_url:
            keys.append(f"url:{self.canonical_url}")
        if not keys and self.description is not None:
            # Only an exact repeat: same employer, title and text.
            fingerprint = "|".join(
                (
                    normalize_company(self.company or ""),
                    normalize_title(self.title or ""),
                    self.description.content_hash,
                )
            )
            keys.append(f"paste:{hashlib.sha256(fingerprint.encode()).hexdigest()}")
        return keys

    def incomplete_reason(self) -> str | None:
        """The first reason this import alone isn't assessable, if any."""
        if self.description is None or not self.description.is_adequate:
            return " ".join(self.problems) or None
        return None


@dataclass(frozen=True)
class ImportOutcome:
    opportunity_id: str
    created: bool


async def _company_id(session, user_id: str, name: str) -> str:
    normalized = normalize_company(name)
    await session.execute(
        sqlite_insert(CareerCompanies)
        .values(
            pkid=str(uuid.uuid4()),
            user_id=user_id,
            display_name=name.strip()[:200],
            normalized_name=normalized,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "normalized_name"])
    )
    result = await session.execute(
        Select(CareerCompanies.pkid).where(
            CareerCompanies.user_id == user_id,
            CareerCompanies.normalized_name == normalized,
        )
    )
    return result.scalar_one()


async def _matching_opportunity(session, user_id: str, keys: list[str]) -> str | None:
    if not keys:
        return None
    result = await session.execute(
        Select(
            CareerOpportunitySources.identity_key,
            CareerOpportunitySources.opportunity_id,
        ).where(
            CareerOpportunitySources.user_id == user_id,
            CareerOpportunitySources.identity_key.in_(keys),
        )
    )
    found = dict(result.all())
    # Strongest identity first, in case two keys point at different
    # opportunities (only possible after a manual mistake).
    return next((found[k] for k in keys if k in found), None)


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


async def _store_snapshot(
    session, user_id: str, opportunity_id: str, source_id: str | None, d: Description
) -> None:
    await session.execute(
        sqlite_insert(CareerJobSnapshots)
        .values(
            pkid=str(uuid.uuid4()),
            user_id=user_id,
            opportunity_id=opportunity_id,
            source_id=source_id,
            content_hash=d.content_hash,
            paragraphs_json=[{"id": p.id, "text": p.text} for p in d.paragraphs],
            truncated=d.truncated,
            captured_at=_now(),
        )
        .on_conflict_do_nothing(index_elements=["opportunity_id", "content_hash"])
    )


async def _import_once(user_id: str, item: ImportInput) -> ImportOutcome:
    now = _now()
    keys = item.identity_keys()
    async with async_db.get_db_session() as session:
        company_id = (
            await _company_id(session, user_id, item.company) if item.company else None
        )
        opportunity_id = await _matching_opportunity(session, user_id, keys)
        created = opportunity_id is None
        if created:
            opportunity_id = str(uuid.uuid4())
            reason = item.incomplete_reason()
            session.add(
                CareerOpportunities(
                    pkid=opportunity_id,
                    user_id=user_id,
                    company_id=company_id,
                    company_confidential=item.company_confidential and not company_id,
                    title=(item.title or "Untitled posting")[:300],
                    normalized_title=normalize_title(item.title or ""),
                    canonical_url=item.canonical_url,
                    requisition_id=item.requisition_id,
                    location_text=item.location,
                    remote_mode=item.remote_mode,
                    first_seen_at=now,
                    last_seen_at=now,
                    posted_at=item.posted_at,
                    posted_date_source=item.posted_date_source,
                    completeness="incomplete" if reason else "complete",
                    incomplete_reason=reason,
                )
            )
            await session.flush()
        else:
            # Seen again: fill what was unknown, never overwrite what's known.
            row = (
                await session.execute(
                    Select(CareerOpportunities).where(
                        CareerOpportunities.user_id == user_id,
                        CareerOpportunities.pkid == opportunity_id,
                    )
                )
            ).scalar_one()
            row.last_seen_at = now
            for column, value in (
                ("company_id", company_id),
                ("canonical_url", item.canonical_url),
                ("requisition_id", item.requisition_id),
                ("location_text", item.location),
            ):
                if getattr(row, column) is None and value is not None:
                    setattr(row, column, value)
            if row.remote_mode == "unknown" and item.remote_mode != "unknown":
                row.remote_mode = item.remote_mode
            if row.posted_at is None and item.posted_at is not None:
                row.posted_at = item.posted_at
                row.posted_date_source = item.posted_date_source

        source_id = None
        for key in keys:
            inserted = await session.execute(
                sqlite_insert(CareerOpportunitySources)
                .values(
                    pkid=str(uuid.uuid4()),
                    user_id=user_id,
                    opportunity_id=opportunity_id,
                    source_type=item.source_type,
                    source_label=item.source_label[:100],
                    identity_key=key[:2100],
                    canonical_url=item.canonical_url,
                    discovered_at=now,
                    last_seen_at=now,
                    fetch_status=item.fetch_status,
                )
                .on_conflict_do_update(
                    index_elements=["user_id", "identity_key"],
                    set_={"last_seen_at": now, "fetch_status": item.fetch_status},
                )
                .returning(CareerOpportunitySources.pkid)
            )
            source_id = source_id or inserted.scalar_one()

        if item.description is not None and item.description.paragraphs:
            await _store_snapshot(
                session, user_id, opportunity_id, source_id, item.description
            )
        await session.flush()
        await _refresh_completeness(session, user_id, opportunity_id)
        await session.commit()
    return ImportOutcome(opportunity_id=opportunity_id, created=created)


async def import_opportunity(user_id: str, item: ImportInput) -> ImportOutcome:
    """
    Creates or updates the opportunity for this import, in one transaction.
    A unique-key race with a concurrent import of the same posting is
    resolved by retrying once, which then finds the other import's rows.
    """
    try:
        return await _import_once(user_id, item)
    except IntegrityError:
        logger.info("career import raced another import of the same posting; retrying")
        return await _import_once(user_id, item)


_NO_TITLE = "No job title yet."
_NO_EMPLOYER = "No employer yet."
_NO_DESCRIPTION = "No job description yet."
# Messages set by opportunity_import when a page couldn't give a description.
FETCH_HINTS = (
    "The page couldn't be fetched. It may be private, need a sign-in or block "
    "automated access. Paste the description instead.",
    "The page had no usable job description (often a sign-in wall). "
    "Paste the description instead.",
)


async def _refresh_completeness(session, user_id: str, opportunity_id: str) -> None:
    """
    Complete = a title, an employer (or a listing that hides it) and an
    adequate description in the latest snapshot. Otherwise the reason lists
    every missing piece. A specific fetch message ("often a sign-in wall")
    stands in for "No job description yet." while the description is missing.
    """
    row = (
        await session.execute(
            Select(CareerOpportunities).where(
                CareerOpportunities.user_id == user_id,
                CareerOpportunities.pkid == opportunity_id,
            )
        )
    ).scalar_one()
    snapshot = await _latest_snapshot(session, user_id, opportunity_id)
    text_len = sum(len(p["text"]) for p in snapshot.paragraphs_json) if snapshot else 0

    previous = row.incomplete_reason or ""
    fetch_hint = next((h for h in FETCH_HINTS if h in previous), None)
    missing = []
    if not row.normalized_title:
        missing.append(_NO_TITLE)
    if row.company_id is None and not row.company_confidential:
        missing.append(_NO_EMPLOYER)
    if text_len < MIN_DESCRIPTION_CHARS:
        missing.append(fetch_hint or _NO_DESCRIPTION)
    reason = " ".join(missing) or None
    row.completeness = "incomplete" if reason else "complete"
    row.incomplete_reason = reason[:300] if reason else None


async def add_details(
    user_id: str,
    opportunity_id: str,
    description: Description | None,
    title: str | None = None,
    company: str | None = None,
    company_confidential: bool = False,
) -> bool:
    """
    Completes an incomplete opportunity: a pasted description becomes a new
    snapshot, and a title or employer fills in only what's still unknown.
    False if the opportunity isn't this user's.
    """
    async with async_db.get_db_session() as session:
        row = (
            await session.execute(
                Select(CareerOpportunities).where(
                    CareerOpportunities.user_id == user_id,
                    CareerOpportunities.pkid == opportunity_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            return False
        if title and not row.normalized_title:
            row.title = title[:300]
            row.normalized_title = normalize_title(title)
        if row.company_id is None and not row.company_confidential:
            if company:
                row.company_id = await _company_id(session, user_id, company)
            elif company_confidential:
                row.company_confidential = True
        if description is not None and description.paragraphs:
            await _store_snapshot(session, user_id, opportunity_id, None, description)
        row.last_seen_at = _now()
        await session.flush()
        await _refresh_completeness(session, user_id, opportunity_id)
        await session.commit()
    return True


# --- reads -------------------------------------------------------------------


@dataclass(frozen=True)
class OpportunityRow:
    pkid: str
    title: str
    company: str | None
    company_confidential: bool
    location_text: str | None
    remote_mode: str
    first_seen_at: datetime
    posted_at: datetime | None
    posted_date_source: str | None
    completeness: str
    incomplete_reason: str | None
    review_state: str
    canonical_url: str | None
    requisition_id: str | None


_ROW_COLUMNS = (
    CareerOpportunities.pkid,
    CareerOpportunities.title,
    CareerCompanies.display_name,
    CareerOpportunities.company_confidential,
    CareerOpportunities.location_text,
    CareerOpportunities.remote_mode,
    CareerOpportunities.first_seen_at,
    CareerOpportunities.posted_at,
    CareerOpportunities.posted_date_source,
    CareerOpportunities.completeness,
    CareerOpportunities.incomplete_reason,
    CareerOpportunities.review_state,
    CareerOpportunities.canonical_url,
    CareerOpportunities.requisition_id,
)


def _rows_query(user_id: str):
    # The company join is scoped too: a company_id can only be the user's own.
    return (
        Select(*_ROW_COLUMNS)
        .outerjoin(
            CareerCompanies,
            (CareerCompanies.pkid == CareerOpportunities.company_id)
            & (CareerCompanies.user_id == user_id),
        )
        .where(CareerOpportunities.user_id == user_id)
    )


async def list_opportunities(user_id: str, limit: int = 100) -> list[OpportunityRow]:
    """Newest first. Filters and pagination arrive in E3a."""
    async with async_db.get_db_session() as session:
        result = await session.execute(
            _rows_query(user_id)
            .order_by(CareerOpportunities.first_seen_at.desc())
            .limit(limit)
        )
        return [OpportunityRow(*row) for row in result.all()]


@dataclass(frozen=True)
class SourceRow:
    source_type: str
    source_label: str
    canonical_url: str | None
    discovered_at: datetime
    last_seen_at: datetime
    fetch_status: str


@dataclass(frozen=True)
class OpportunityDetail:
    row: OpportunityRow
    sources: list[SourceRow]
    paragraphs: list[dict]
    snapshot_truncated: bool
    snapshot_captured_at: datetime | None
    possible_duplicates: list[OpportunityRow]


async def get_opportunity(
    user_id: str, opportunity_id: str
) -> OpportunityDetail | None:
    async with async_db.get_db_session() as session:
        found = (
            await session.execute(
                _rows_query(user_id).where(CareerOpportunities.pkid == opportunity_id)
            )
        ).first()
        if found is None:
            return None
        row = OpportunityRow(*found)
        sources = (
            await session.execute(
                Select(
                    CareerOpportunitySources.source_type,
                    CareerOpportunitySources.source_label,
                    CareerOpportunitySources.canonical_url,
                    CareerOpportunitySources.discovered_at,
                    CareerOpportunitySources.last_seen_at,
                    CareerOpportunitySources.fetch_status,
                )
                .where(
                    CareerOpportunitySources.user_id == user_id,
                    CareerOpportunitySources.opportunity_id == opportunity_id,
                )
                .order_by(CareerOpportunitySources.discovered_at)
            )
        ).all()
        snapshot = await _latest_snapshot(session, user_id, opportunity_id)
        opportunity = (
            await session.execute(
                Select(
                    CareerOpportunities.company_id,
                    CareerOpportunities.normalized_title,
                ).where(
                    CareerOpportunities.user_id == user_id,
                    CareerOpportunities.pkid == opportunity_id,
                )
            )
        ).one()
        duplicates = []
        if opportunity.company_id is not None:
            duplicates = [
                OpportunityRow(*r)
                for r in (
                    await session.execute(
                        _rows_query(user_id).where(
                            CareerOpportunities.company_id == opportunity.company_id,
                            CareerOpportunities.normalized_title
                            == opportunity.normalized_title,
                            CareerOpportunities.pkid != opportunity_id,
                        )
                    )
                ).all()
            ]
    # One source row per identity key: show each distinct way it was found once.
    distinct = {}
    for s in sources:
        distinct.setdefault(
            (s.source_type, s.source_label, s.canonical_url), SourceRow(*s)
        )
    return OpportunityDetail(
        row=row,
        sources=list(distinct.values()),
        paragraphs=snapshot.paragraphs_json if snapshot else [],
        snapshot_truncated=bool(snapshot and snapshot.truncated),
        snapshot_captured_at=snapshot.captured_at if snapshot else None,
        possible_duplicates=duplicates,
    )
