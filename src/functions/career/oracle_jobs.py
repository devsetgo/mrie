# -*- coding: utf-8 -*-
"""
Job pages on Oracle's recruiting system (Oracle Recruiting Cloud, "HCM
Candidate Experience"): Oracle's own careers.oracle.com and every employer
that runs its careers site on it.

Those pages are built in the browser: the HTML a server gets is an empty
shell with no posting text and no JSON-LD, so the page alone always reads
as "not a job posting". The shell does name the recruiting pod
(<tenant>.fa[.<region>].oraclecloud.com) and the site number (CX_<n>), and
the pod serves the posting as JSON from the same public, unauthenticated
endpoint the page itself calls.

posting_html() fetches that JSON with feed_fetch (HTTPS, only that one
*.oraclecloud.com host, every redirect hop's address checked) and returns it
as a minimal page with a JSON-LD JobPosting, so apply_page() reads it like
any other posting. For any other URL, or when anything is missing, it
returns the page unchanged.

Author:
    Mike Ryan
    MIT Licensed
"""

import html
import json
import re
from urllib.parse import quote, urlsplit

import httpx

from .feed_fetch import fetch_feed
from .job_urls import ORACLE_JOB_PATH

_POD_HOST = re.compile(r"^[a-z0-9-]+\.fa(?:\.[a-z0-9-]+)?\.oraclecloud\.com$")
_POD_IN_PAGE = re.compile(
    r"https://([a-z0-9-]+\.fa(?:\.[a-z0-9-]+)?\.oraclecloud\.com)\b", re.IGNORECASE
)
_SITE_NUMBER = re.compile(r"\bsiteNumber=(CX_\d{1,10})\b")
_SITE_NUMBER_ONLY = re.compile(r"^CX_\d{1,10}$")
_PAGE_TITLE = re.compile(r"<title[^>]*>([^<]{1,80})</title>", re.IGNORECASE)

# Posting sections in reading order. Corporate boilerplate (the same "About
# us" on every job) is left out: it would only dilute the assessment.
_SECTIONS = (
    "ExternalResponsibilitiesStr",
    "ExternalDescriptionStr",
    "ExternalQualificationsStr",
)


def job_id(url: str) -> tuple[str, str] | None:
    """(site, job id) when the URL is an Oracle recruiting job page, else None."""
    match = ORACLE_JOB_PATH.match(urlsplit(url).path)
    return (match["site"], match["id"]) if match else None


def api_target(url: str, page_html: str) -> tuple[str, str] | None:
    """(pod host, site number) for the posting API, from the URL or the shell page."""
    ref = job_id(url)
    if ref is None:
        return None
    host = (urlsplit(url).hostname or "").lower()
    if not _POD_HOST.match(host):
        found = _POD_IN_PAGE.search(page_html)
        host = found[1].lower() if found else ""
    site = _SITE_NUMBER.search(page_html)
    site_number = site[1] if site else ref[0]
    if not host or not _SITE_NUMBER_ONLY.match(site_number):
        return None
    return host, site_number


def api_url(host: str, site_number: str, job: str) -> str:
    finder = f'ById;Id="{job}",siteNumber={site_number}'
    return (
        f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
        f"?expand=all&onlyData=true&finder={quote(finder, safe=';=,')}"
    )


def _text(value) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def as_page(item: dict, company: str | None) -> str | None:
    """A minimal HTML page carrying the posting as JSON-LD, or None without a title."""
    title = _text(item.get("Title"))
    if title is None:
        return None
    description = "\n".join(
        section for key in _SECTIONS if (section := _text(item.get(key)))
    )
    posting = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": title,
        "description": description,
        "identifier": _text(item.get("Id")),
        "datePosted": _text(item.get("ExternalPostedStartDate")),
    }
    if company:
        posting["hiringOrganization"] = {"name": company}
    location = _text(item.get("PrimaryLocation"))
    if location:
        posting["jobLocation"] = {"address": location}
    if "remote" in (_text(item.get("WorkplaceType")) or "").lower():
        posting["jobLocationType"] = "TELECOMMUTE"
    # "</" can't end the script block early: JSON allows "<\/".
    data = json.dumps(posting).replace("</", "<\\/")
    return (
        f"<html><head><title>{html.escape(title)}</title>"
        f'<script type="application/ld+json">{data}</script></head><body></body></html>'
    )


async def posting_html(
    url: str, page_html: str, transport: httpx.AsyncBaseTransport | None = None
) -> str:
    """
    The posting as a page apply_page() can read, for an Oracle recruiting job
    URL whose shell names its pod; otherwise page_html unchanged. Never raises.
    """
    ref = job_id(url)
    target = api_target(url, page_html)
    if ref is None or target is None:
        return page_html
    host, site_number = target
    result = await fetch_feed(
        api_url(host, site_number, ref[1]), frozenset({host}), transport=transport
    )
    items = (
        result.data.get("items")
        if result.ok and isinstance(result.data, dict)
        else None
    )
    if not items or not isinstance(items[0], dict):
        return page_html
    # The shell's <title> is the site's name (e.g. "Oracle"); the API has none.
    found = _PAGE_TITLE.search(page_html)
    company = html.unescape(found[1]).strip() if found else None
    return as_page(items[0], company or None) or page_html
