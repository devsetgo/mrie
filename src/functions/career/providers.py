# -*- coding: utf-8 -*-
"""
Job board adapters (spec 8.2): one per provider's public, read-only feed.

An adapter validates the board key, builds the feed URL on the provider's
own host, and turns the feed's JSON into FeedJobs. It never logs in, never
calls anything but the documented GET, and never invents a date: a feed's
"updated" time is not a publication date (AC-13).

Greenhouse now; Lever and Ashby follow (E6).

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


@dataclass(frozen=True)
class FeedJob:
    external_id: str
    title: str
    url: str | None
    location: str | None
    requisition_id: str | None
    posted_at: datetime | None  # only a real publication date, else None
    paragraphs: tuple[str, ...]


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
            raise ValueError("invalid board key")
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
                    raise ValueError("missing id or title")
                location = raw.get("location") or {}
                content = raw.get("content") or ""
                # The feed HTML-escapes the description's HTML.
                paragraphs = html_to_paragraphs(html.unescape(content)) if content else []
                feed.jobs.append(
                    FeedJob(
                        external_id=str(job_id),
                        title=title[:300],
                        url=raw.get("absolute_url") if isinstance(raw.get("absolute_url"), str) else None,
                        location=(location.get("name") or None) if isinstance(location, dict) else None,
                        requisition_id=(str(raw["requisition_id"])[:100] if raw.get("requisition_id") else None),
                        # first_published is the publication date; updated_at is not (AC-13).
                        posted_at=_iso(raw.get("first_published")),
                        paragraphs=tuple(paragraphs),
                    )
                )
            except (KeyError, TypeError, ValueError):
                feed.parse_errors += 1  # quarantine the record, keep the feed (spec 8.5)
        return feed


ADAPTERS: dict[str, Adapter] = {"greenhouse": Greenhouse()}
