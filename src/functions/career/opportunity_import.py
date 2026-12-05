# -*- coding: utf-8 -*-
"""
Manual opportunity import: the form's values (plus the page, when only a
URL was given) -> an ImportInput for opportunity_service.

What the user typed always wins over what the page says. A page that can't
be fetched, or has no usable description (a sign-in wall, a blocked bot),
gives an incomplete opportunity with the reason, never invented content
(AC-08). The fetch goes through page_fetch.fetch_html, which checks every
redirect hop's address (AC-21).

Author:
    Mike Ryan
    MIT Licensed
"""

from datetime import date, datetime
from typing import Any

import httpx

from ..page_fetch import fetch_html
from .job_text import (
    ParsedPage,
    build_description,
    parse_job_page,
    text_to_paragraphs,
)
from .job_urls import canonical_url, provider_identity
from .opportunity_service import FETCH_HINTS, ImportInput
from .oracle_jobs import posting_html

FETCH_FAILED, NO_DESCRIPTION_ON_PAGE = FETCH_HINTS


def _posted(value: str | None) -> datetime | None:
    """A JSON-LD datePosted ('2026-11-20' or a full timestamp) -> date at midnight."""
    if not value:
        return None
    try:
        return datetime.combine(date.fromisoformat(value[:10]), datetime.min.time())
    except ValueError:
        return None


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


async def prepare_import(
    data: dict[str, Any], transport: httpx.AsyncBaseTransport | None = None
) -> ImportInput:
    """
    data: validated OpportunityImportForm data. `transport` is for tests
    (httpx.MockTransport), as in page_fetch.
    """
    url = canonical_url(data.get("url")) if data.get("url") else None
    pasted = _clean(data.get("description"))
    item = ImportInput(
        source_type="manual_paste" if pasted else "manual_url",
        source_label=_clean(data.get("source_label")) or "Manual",
        title=_clean(data.get("title")),
        company=_clean(data.get("company")),
        company_confidential=bool(data.get("company_confidential")),
        canonical_url=url,
        provider_key=provider_identity(url),
        requisition_id=_clean(data.get("requisition_id")),
        location=_clean(data.get("location")),
        remote_mode=data.get("work_mode") or "unknown",
    )
    if data.get("posted_date"):
        posted = data["posted_date"]
        item.posted_at = datetime.combine(posted, datetime.min.time())
        item.posted_date_source = "manual"

    if pasted:
        item.description = build_description(text_to_paragraphs(pasted))
        return item

    # URL only: read the page. The form requires a URL or a description.
    fetched = await fetch_html(url, transport=transport) if url else None
    if fetched is None:
        item.fetch_status = "failed"
        item.problems.append(FETCH_FAILED)
        return item

    apply_page(item, await posting_html(fetched[0], fetched[1], transport=transport))
    return item


def apply_page(item: ImportInput, html: str) -> ParsedPage:
    """
    Fills what the user didn't give from a fetched job page (its JSON-LD
    first, its <title> last). Returns the parsed page, so a caller can tell
    whether it was a job posting at all.
    """
    item.fetch_status = "ok"
    page = parse_job_page(html)
    item.description = build_description(page.paragraphs)
    if not item.description.is_adequate:
        item.problems.append(NO_DESCRIPTION_ON_PAGE)
    posting = page.posting
    if posting:
        item.title = item.title or posting.title
        item.company = item.company or posting.company
        item.location = item.location or posting.location
        item.requisition_id = item.requisition_id or posting.identifier
        if item.remote_mode == "unknown" and posting.remote:
            item.remote_mode = "remote"
        if item.posted_at is None and _posted(posting.date_posted):
            item.posted_at = _posted(posting.date_posted)
            item.posted_date_source = "posting"
    # The page's <title> only as a last resort, and only to have something
    # to show; it's often "Title - Company | Careers".
    item.title = item.title or (page.title[:300] if page.title else None)
    return page
