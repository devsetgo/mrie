# -*- coding: utf-8 -*-
"""
Job board adapters (spec 8.2): one per provider's public, read-only feed.

An adapter validates the board key, builds the feed URL on the provider's
own host, and turns the feed's JSON into FeedJobs. It never logs in, never
calls anything but the documented GET, and never invents a date: a feed's
"updated" time is not a publication date (AC-13).

Greenhouse, Lever (US and EU hosts) and Ashby.

Author:
    Mike Ryan
    MIT Licensed
"""

import html
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from .job_text import html_to_paragraphs

# ValueError messages: a bad key is refused, a bad record is quarantined.
INVALID_KEY = "invalid board key"
MISSING_FIELDS = "missing id or title"


@dataclass(frozen=True)
class FeedJob:
    external_id: str
    title: str
    url: str | None
    location: str | None
    requisition_id: str | None
    posted_at: datetime | None  # only a real publication date, else None
    paragraphs: tuple[str, ...]
    # onsite / hybrid / remote only when the feed says so; never guessed.
    work_mode: str = "unknown"


@dataclass
class ParsedFeed:
    jobs: list[FeedJob] = field(default_factory=list)
    parse_errors: int = 0
    # The feed returned the whole board in one response (no pages missed),
    # so a job missing from it is evidence it closed (used from E6).
    complete: bool = False


class Adapter(Protocol):
    provider: str
    label: str
    allowed_hosts: frozenset[str]

    def valid_board_key(self, key: str) -> bool: ...
    def feed_url(self, key: str) -> str: ...
    def parse(self, data: Any) -> ParsedFeed: ...
    def identity(self, key: str, job: FeedJob) -> str: ...


def _iso(value: Any) -> datetime | None:
    """An ISO 8601 timestamp as naive UTC, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


class Greenhouse:
    """https://developers.greenhouse.io/job-board.html (public Job Board API)."""

    provider = "greenhouse"
    label = "Greenhouse"
    allowed_hosts = frozenset({"boards-api.greenhouse.io"})
    _KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

    def valid_board_key(self, key: str) -> bool:
        return bool(self._KEY.fullmatch(key or ""))

    def feed_url(self, key: str) -> str:
        if not self.valid_board_key(key):
            raise ValueError(INVALID_KEY)
        return f"https://boards-api.greenhouse.io/v1/boards/{key}/jobs?content=true"

    def identity(self, key: str, job: FeedJob) -> str:
        # The same key job_urls.provider_identity() gives a
        # boards.greenhouse.io/<board>/jobs/<id> URL, so a job pasted by hand
        # and the same job from the feed are one opportunity.
        return f"provider:greenhouse:{key.lower()}:{job.external_id}"

    def parse(self, data: Any) -> ParsedFeed:
        feed = ParsedFeed(complete=isinstance(data, dict) and "jobs" in data)
        jobs = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(jobs, list):
            feed.complete = False
            return feed
        for raw in jobs:
            try:
                job_id = raw["id"]
                title = str(raw["title"]).strip()
                if not title or not str(job_id).isdigit():
                    raise ValueError(MISSING_FIELDS)
                location = raw.get("location") or {}
                content = raw.get("content") or ""
                # The feed HTML-escapes the description's HTML.
                paragraphs = (
                    html_to_paragraphs(html.unescape(content)) if content else []
                )
                feed.jobs.append(
                    FeedJob(
                        external_id=str(job_id),
                        title=title[:300],
                        url=raw.get("absolute_url")
                        if isinstance(raw.get("absolute_url"), str)
                        else None,
                        location=(location.get("name") or None)
                        if isinstance(location, dict)
                        else None,
                        requisition_id=(
                            str(raw["requisition_id"])[:100]
                            if raw.get("requisition_id")
                            else None
                        ),
                        # first_published is the publication date; updated_at is not (AC-13).
                        posted_at=_iso(raw.get("first_published")),
                        paragraphs=tuple(paragraphs),
                    )
                )
            except KeyError, TypeError, ValueError:
                # Quarantine the record, keep the feed (spec 8.5).
                feed.parse_errors += 1
        return feed


_SITE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_WORK_MODES = {
    "remote": "remote",
    "hybrid": "hybrid",
    "onsite": "onsite",
    "on-site": "onsite",
}


def _work_mode(value: Any) -> str:
    return _WORK_MODES.get(str(value or "").strip().lower(), "unknown")


class Lever:
    """https://github.com/lever/postings-api (public Postings API)."""

    provider = "lever"
    label = "Lever"
    host = "api.lever.co"

    def __init__(
        self, provider: str = "lever", host: str = "api.lever.co", label: str = "Lever"
    ):
        self.provider, self.host, self.label = provider, host, label
        self.allowed_hosts = frozenset({host})

    def valid_board_key(self, key: str) -> bool:
        return bool(_SITE_KEY.fullmatch(key or ""))

    def feed_url(self, key: str) -> str:
        if not self.valid_board_key(key):
            raise ValueError(INVALID_KEY)
        return f"https://{self.host}/v0/postings/{key}?mode=json"

    def identity(self, key: str, job: FeedJob) -> str:
        # Same namespace for the US and EU hosts, matching job_urls for
        # jobs.lever.co and jobs.eu.lever.co URLs.
        return f"provider:lever:{key.lower()}:{job.external_id.lower()}"

    def parse(self, data: Any) -> ParsedFeed:
        # The postings endpoint returns every posting when no limit is given.
        feed = ParsedFeed(complete=isinstance(data, list))
        if not isinstance(data, list):
            return feed
        for raw in data:
            try:
                job_id, title = str(raw["id"]), str(raw["text"]).strip()
                if not job_id or not title:
                    raise ValueError(MISSING_FIELDS)
                categories = raw.get("categories") or {}
                parts = [raw.get("description") or ""]
                for block in raw.get("lists") or []:
                    if isinstance(block, dict):
                        parts.append(
                            f"<h3>{html.escape(str(block.get('text') or ''))}</h3>"
                        )
                        parts.append(block.get("content") or "")
                parts.append(raw.get("additional") or "")
                paragraphs = html_to_paragraphs(
                    "".join(p for p in parts if isinstance(p, str))
                )
                feed.jobs.append(
                    FeedJob(
                        external_id=job_id,
                        title=title[:300],
                        url=raw.get("hostedUrl")
                        if isinstance(raw.get("hostedUrl"), str)
                        else None,
                        location=(categories.get("location") or None)
                        if isinstance(categories, dict)
                        else None,
                        requisition_id=None,
                        # createdAt is when the posting was made in Lever, not
                        # published: not a publication date (AC-13).
                        posted_at=None,
                        paragraphs=tuple(paragraphs),
                        work_mode=_work_mode(raw.get("workplaceType")),
                    )
                )
            except KeyError, TypeError, ValueError:
                feed.parse_errors += 1
        return feed


class Ashby:
    """https://developers.ashbyhq.com/docs/public-job-posting-api."""

    provider = "ashby"
    label = "Ashby"
    allowed_hosts = frozenset({"api.ashbyhq.com"})

    def valid_board_key(self, key: str) -> bool:
        return bool(_SITE_KEY.fullmatch(key or ""))

    def feed_url(self, key: str) -> str:
        if not self.valid_board_key(key):
            raise ValueError(INVALID_KEY)
        return f"https://api.ashbyhq.com/posting-api/job-board/{key}?includeCompensation=true"

    def identity(self, key: str, job: FeedJob) -> str:
        return f"provider:ashby:{key.lower()}:{job.external_id.lower()}"

    def parse(self, data: Any) -> ParsedFeed:
        jobs = data.get("jobs") if isinstance(data, dict) else None
        feed = ParsedFeed(complete=isinstance(jobs, list))
        if not isinstance(jobs, list):
            return feed
        for raw in jobs:
            try:
                job_id, title = str(raw["id"]), str(raw["title"]).strip()
                if not job_id or not title:
                    raise ValueError(MISSING_FIELDS)
                if raw.get("isListed") is False:
                    continue  # unlisted on the employer's own board: not a public job
                mode = _work_mode(raw.get("workplaceType"))
                if mode == "unknown" and raw.get("isRemote") is True:
                    mode = "remote"
                description = raw.get("descriptionHtml") or ""
                feed.jobs.append(
                    FeedJob(
                        external_id=job_id,
                        title=title[:300],
                        url=raw.get("jobUrl")
                        if isinstance(raw.get("jobUrl"), str)
                        else None,
                        location=(
                            str(raw["location"])[:300] if raw.get("location") else None
                        ),
                        requisition_id=None,
                        posted_at=_iso(raw.get("publishedAt")),
                        paragraphs=tuple(html_to_paragraphs(description))
                        if description
                        else (),
                        work_mode=mode,
                    )
                )
            except KeyError, TypeError, ValueError:
                feed.parse_errors += 1
        return feed


ADAPTERS: dict[str, Adapter] = {
    "greenhouse": Greenhouse(),
    "lever": Lever(),
    "lever_eu": Lever(provider="lever_eu", host="api.eu.lever.co", label="Lever (EU)"),
    "ashby": Ashby(),
}
