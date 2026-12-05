# -*- coding: utf-8 -*-
"""
Job sites whose pages don't carry the posting as JSON-LD, read so that
apply_page() sees an ordinary JobPosting. posting_html() is the one entry
point, used wherever a fetched job page is read (pasted links and Import,
leads from web discovery and forwarded alerts).

- Oracle Recruiting Cloud: an empty shell; the posting comes from the pod's
  JSON API (oracle_jobs).
- Dayforce (jobs.dayforcehcm.com): a Next.js page; the posting is in its
  embedded __NEXT_DATA__ JSON, so nothing else is fetched.

Anything else, or any surprise in the data, returns the page unchanged.

Author:
    Mike Ryan
    MIT Licensed
"""

import json
import re
from urllib.parse import urlsplit

import httpx

from . import oracle_jobs
from .job_text import posting_page
from .job_urls import DAYFORCE_JOB_PATH

_DAYFORCE_HOST = re.compile(r"(^|\.)dayforcehcm\.com$")
_NEXT_DATA = re.compile(
    r'<script[^>]*\bid="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL
)
_MAX_DEPTH = 12


def _text(value) -> str | None:
    if isinstance(value, str | int) and not isinstance(value, bool):
        text = str(value).strip()
        return text or None
    return None


def _walk(node, depth=0):
    """Every dict in a JSON document, depth-limited."""
    if depth > _MAX_DEPTH:
        return
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value, depth + 1)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value, depth + 1)


def _dayforce_location(job: dict) -> str | None:
    places = []
    for place in job.get("postingLocations") or []:
        if not isinstance(place, dict):
            continue
        text = _text(place.get("formattedAddress")) or ", ".join(
            p
            for k in ("cityName", "stateCode", "isoCountryCode")
            if (p := _text(place.get(k)))
        )
        if text:
            places.append(text)
    return "; ".join(places) or None


def dayforce_page(url: str, page_html: str) -> str | None:
    """The Dayforce posting as a JSON-LD page, or None when it isn't one."""
    parts = urlsplit(url)
    ref = DAYFORCE_JOB_PATH.match(parts.path)
    if not ref or not _DAYFORCE_HOST.search((parts.hostname or "").lower()):
        return None
    found = _NEXT_DATA.search(page_html)
    if not found:
        return None
    try:
        data = json.loads(found[1])
    except ValueError, RecursionError:
        return None
    job = company = None
    for node in _walk(data):
        if (
            job is None
            and _text(node.get("jobPostingId")) == ref["id"]
            and isinstance(node.get("jobPostingContent"), dict)
        ):
            job = node
        company = company or _text(node.get("candidateCorrespondenceClientName"))
    title = _text(job.get("jobTitle")) if job else None
    if title is None:
        return None
    content = job["jobPostingContent"]
    description = "\n".join(
        text
        for key in ("jobDescriptionHeader", "jobDescription", "jobDescriptionFooter")
        if (text := _text(content.get(key)))
    )
    location = _dayforce_location(job)
    return posting_page(
        title=title,
        description=description,
        identifier=_text(job.get("jobReqId")) or ref["id"],
        date_posted=_text(job.get("postingStartTimestampUTC")),
        company=company,
        location=location,
        remote=job.get("hasVirtualLocation") is True and location is None,
    )


async def posting_html(
    url: str, page_html: str, transport: httpx.AsyncBaseTransport | None = None
) -> str:
    """The page apply_page() should read for this job URL. Never raises."""
    return dayforce_page(url, page_html) or await oracle_jobs.posting_html(
        url, page_html, transport=transport
    )
