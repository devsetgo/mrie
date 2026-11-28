# -*- coding: utf-8 -*-
"""
Fetching a job board's public JSON feed (spec 8.2, 8.5).

Stricter than page_fetch.fetch_html: only the provider's own HTTPS hosts
(every redirect hop must stay on them), only JSON, a byte cap, and the
HTTP status and Retry-After come back so the caller can tell a wrong board
key from a rate limit from an outage. Every hop still goes through
page_fetch.resolve_public_ip() and connects to the address it validated
(CLAUDE.md: DNS rebinding).

Read-only GETs; no credentials; never raises.

Author:
    Mike Ryan
    MIT Licensed
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import anyio
import httpx

from ..page_fetch import HEADERS, pinned_request, resolve_public_ip

TIMEOUT = httpx.Timeout(20.0)
MAX_FEED_BYTES = 15 * 1024 * 1024  # a large board with full descriptions
MAX_REDIRECTS = 3


@dataclass(frozen=True)
class FeedResult:
    ok: bool
    data: Any = None
    status: int | None = None
    # not_found (wrong board key), auth (401/403), rate_limited, server,
    # network, too_large, bad_json, unsafe_host
    error: str | None = None
    retry_after_seconds: int | None = None


def _retry_after(value: str | None) -> int | None:
    if not value:
        return None
    if value.strip().isdigit():
        return int(value.strip())
    try:
        when = parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    return max(0, int((when - datetime.now(UTC)).total_seconds()))


def _classify(status: int) -> str:
    if status == 404:
        return "not_found"
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate_limited"
    return "server" if status >= 500 else "client"


async def fetch_feed(
    url: str,
    allowed_hosts: frozenset[str],
    transport: httpx.AsyncBaseTransport | None = None,
    max_bytes: int = MAX_FEED_BYTES,
) -> FeedResult:
    current = url
    try:
        async with httpx.AsyncClient(
            timeout=TIMEOUT,
            headers={**HEADERS, "Accept": "application/json"},
            follow_redirects=False,
            transport=transport,
        ) as client:
            for _hop in range(MAX_REDIRECTS + 1):
                parsed = httpx.URL(current)
                if parsed.scheme != "https" or parsed.host not in allowed_hosts:
                    return FeedResult(ok=False, error="unsafe_host")
                ip = await anyio.to_thread.run_sync(resolve_public_ip, current)
                if ip is None:
                    return FeedResult(ok=False, error="unsafe_host")
                request_url, headers, extensions = pinned_request(current, ip)
                async with client.stream(
                    "GET", request_url, headers=headers, extensions=extensions
                ) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            return FeedResult(
                                ok=False, status=response.status_code, error="server"
                            )
                        current = str(httpx.URL(current).join(location))
                        continue
                    if response.status_code >= 400:
                        return FeedResult(
                            ok=False,
                            status=response.status_code,
                            error=_classify(response.status_code),
                            retry_after_seconds=_retry_after(
                                response.headers.get("retry-after")
                            ),
                        )
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > max_bytes:
                            return FeedResult(
                                ok=False, status=response.status_code, error="too_large"
                            )
                    try:
                        data = json.loads(bytes(body))
                    except ValueError:
                        return FeedResult(
                            ok=False, status=response.status_code, error="bad_json"
                        )
                    return FeedResult(ok=True, data=data, status=response.status_code)
            return FeedResult(ok=False, error="server")
    except httpx.HTTPError:
        return FeedResult(ok=False, error="network")
