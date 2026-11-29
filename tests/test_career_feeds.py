# -*- coding: utf-8 -*-
"""
Career job feeds, the pure parts: the Greenhouse adapter, the feed fetcher
(mock transport, no network) and the triage rule. No app, no database.

Synthetic data only (employer "Example Co (fictional)", board "exampleco").
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from src.functions.career import feed_fetch, source_service
from src.functions.career.job_urls import canonical_url, provider_identity
from src.functions.career.providers import ADAPTERS, FeedJob, Greenhouse

GH = Greenhouse()
HOSTS = GH.allowed_hosts
URL = GH.feed_url("exampleco")
PUBLIC_IP = "93.184.216.34"


# --- 1. board keys and URLs -----------------------------------------------------


@pytest.mark.parametrize("key", ["exampleco", "ex-co_1", "A", "a" * 64])
def test_valid_board_keys(key):
    assert GH.valid_board_key(key) is True


@pytest.mark.parametrize(
    "key", ["../x", "a/b", "", "x?y=1", "a%2Fb", "a" * 65, "-lead", " x", "x "]
)
def test_invalid_board_keys(key):
    assert GH.valid_board_key(key) is False


def test_feed_url():
    assert (
        GH.feed_url("exampleco")
        == "https://boards-api.greenhouse.io/v1/boards/exampleco/jobs?content=true"
    )
    with pytest.raises(ValueError):
        GH.feed_url("../x")


def test_greenhouse_is_registered():
    assert ADAPTERS["greenhouse"].provider == "greenhouse"


# --- 2. parsing -----------------------------------------------------------------


def _raw(**over):
    raw = {
        "id": 4012345,
        "title": "Engineering Lead",
        "absolute_url": "https://boards.greenhouse.io/exampleco/jobs/4012345",
        "location": {"name": "Remote"},
        "content": "&lt;p&gt;First paragraph.&lt;/p&gt;&lt;p&gt;Second paragraph.&lt;/p&gt;",
    }
    return raw | over


def test_parse_unescapes_content_into_paragraphs_and_drops_script():
    content = (
        "&lt;p&gt;Own the roadmap.&lt;/p&gt;"
        "&lt;script&gt;alert(&quot;SCRIPTTEXT&quot;)&lt;/script&gt;"
        "&lt;p&gt;Lead the teams.&lt;/p&gt;"
    )
    feed = GH.parse({"jobs": [_raw(content=content)]})
    (job,) = feed.jobs
    assert list(job.paragraphs) == ["Own the roadmap.", "Lead the teams."]
    assert "SCRIPTTEXT" not in " ".join(job.paragraphs)
    assert "<" not in " ".join(job.paragraphs)
    assert job.location == "Remote"
    assert job.external_id == "4012345"
    assert job.url == "https://boards.greenhouse.io/exampleco/jobs/4012345"


def test_parse_first_published_is_naive_utc_posted_at():
    feed = GH.parse({"jobs": [_raw(first_published="2026-11-20T09:00:00-05:00")]})
    posted = feed.jobs[0].posted_at
    assert posted == datetime(2026, 11, 20, 14, 0, 0)
    assert posted.tzinfo is None


def test_parse_updated_at_alone_is_not_a_posted_date():  # AC-13
    feed = GH.parse({"jobs": [_raw(updated_at="2026-11-27T09:00:00Z")]})
    assert feed.jobs[0].posted_at is None


def test_parse_bad_records_are_counted_and_the_rest_kept():
    data = {
        "jobs": [
            _raw(id=1),
            {"title": "No id"},
            {"id": 3},
            _raw(id=4, title="   "),
            _raw(id=2),
        ]
    }
    feed = GH.parse(data)
    assert feed.parse_errors == 3
    assert [j.external_id for j in feed.jobs] == ["1", "2"]
    assert feed.complete is True


def test_parse_complete_only_for_a_jobs_list():
    assert GH.parse({"jobs": []}).complete is True
    for data in ([], "x", None, {"other": []}, {"jobs": "nope"}):
        feed = GH.parse(data)
        assert feed.complete is False
        assert feed.jobs == []


def test_identity_matches_manual_import_identity():
    job = GH.parse({"jobs": [_raw(id=4012345)]}).jobs[0]
    identity = GH.identity("ExampleCo", job)
    assert identity == "provider:greenhouse:exampleco:4012345"
    pasted = canonical_url("https://boards.greenhouse.io/exampleco/jobs/4012345")
    assert identity == provider_identity(pasted)


# --- 3. fetch_feed --------------------------------------------------------------


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    monkeypatch.setattr(feed_fetch, "resolve_public_ip", lambda url: PUBLIC_IP)


class Server:
    """A MockTransport handler that counts calls."""

    def __init__(self, respond):
        self.respond = respond
        self.calls = 0
        self.urls = []

    def __call__(self, request):
        self.calls += 1
        self.urls.append(request.url)
        return self.respond(request)


def _fetch(server, url=URL, hosts=HOSTS, **kw):
    transport = httpx.MockTransport(server)
    return asyncio.run(feed_fetch.fetch_feed(url, hosts, transport=transport, **kw))


def _json(data, status=200, **headers):
    return httpx.Response(status, json=data, headers=headers)


def test_fetch_ok():
    server = Server(lambda r: _json({"jobs": []}))
    result = _fetch(server)
    assert (result.ok, result.data, result.status, result.error) == (
        True,
        {"jobs": []},
        200,
        None,
    )
    assert server.calls == 1


@pytest.mark.parametrize(
    "status,error",
    [
        (404, "not_found"),
        (401, "auth"),
        (403, "auth"),
        (500, "server"),
        (503, "server"),
    ],
)
def test_fetch_http_errors(status, error):
    result = _fetch(Server(lambda r: httpx.Response(status)))
    assert (result.ok, result.error, result.status) == (False, error, status)


def test_fetch_429_with_seconds():
    result = _fetch(
        Server(lambda r: httpx.Response(429, headers={"retry-after": "120"}))
    )
    assert (result.ok, result.error, result.retry_after_seconds) == (
        False,
        "rate_limited",
        120,
    )


def test_fetch_429_with_http_date():
    when = datetime.now(UTC) + timedelta(seconds=90)
    header = format_datetime(when, usegmt=True)
    result = _fetch(
        Server(lambda r: httpx.Response(429, headers={"retry-after": header}))
    )
    assert result.error == "rate_limited"
    assert isinstance(result.retry_after_seconds, int)
    assert 0 <= result.retry_after_seconds <= 90


def test_fetch_429_with_a_past_date_is_zero_not_negative():
    header = format_datetime(datetime.now(UTC) - timedelta(hours=1), usegmt=True)
    result = _fetch(
        Server(lambda r: httpx.Response(429, headers={"retry-after": header}))
    )
    assert result.retry_after_seconds == 0


def test_fetch_429_without_retry_after():
    result = _fetch(Server(lambda r: httpx.Response(429)))
    assert result.retry_after_seconds is None


def test_fetch_too_large():
    body = json.dumps({"jobs": ["x" * 500]})
    result = _fetch(Server(lambda r: httpx.Response(200, text=body)), max_bytes=100)
    assert (result.ok, result.error) == (False, "too_large")


def test_fetch_just_under_the_cap_is_fine():
    body = json.dumps({"jobs": []})
    result = _fetch(
        Server(lambda r: httpx.Response(200, text=body)), max_bytes=len(body)
    )
    assert result.ok is True


@pytest.mark.parametrize("body", ["<html>not json</html>", "", "{"])
def test_fetch_bad_json(body):
    result = _fetch(Server(lambda r: httpx.Response(200, text=body)))
    assert (result.ok, result.error) == (False, "bad_json")


@pytest.mark.parametrize(
    "url",
    [
        "http://boards-api.greenhouse.io/v1/boards/exampleco/jobs",
        "https://evil.example/v1/boards/exampleco/jobs",
        "https://boards-api.greenhouse.io.evil.example/x",
    ],
    ids=["http", "other_host", "lookalike_host"],
)
def test_fetch_refuses_unsafe_urls_without_a_request(url):
    server = Server(lambda r: _json({"jobs": []}))
    result = _fetch(server, url=url)
    assert (result.ok, result.error) == (False, "unsafe_host")
    assert server.calls == 0


def test_fetch_redirect_to_another_host_is_refused():
    server = Server(
        lambda r: httpx.Response(302, headers={"location": "https://evil.example/x"})
    )
    result = _fetch(server)
    assert (result.ok, result.error) == (False, "unsafe_host")
    assert server.calls == 1


def test_fetch_redirect_to_http_is_refused():
    server = Server(
        lambda r: httpx.Response(
            302, headers={"location": "http://boards-api.greenhouse.io/x"}
        )
    )
    assert _fetch(server).error == "unsafe_host"


def test_fetch_follows_a_redirect_on_the_same_host():
    def respond(request):
        if request.url.path.endswith("/moved"):
            return _json({"jobs": [1]})
        return httpx.Response(302, headers={"location": "/v1/boards/exampleco/moved"})

    server = Server(respond)
    result = _fetch(server)
    assert (result.ok, result.data) == (True, {"jobs": [1]})
    assert server.calls == 2


def test_fetch_redirect_loop_gives_up():
    server = Server(lambda r: httpx.Response(302, headers={"location": "/again"}))
    result = _fetch(server)
    assert (result.ok, result.error) == (False, "server")
    assert server.calls == feed_fetch.MAX_REDIRECTS + 1


def test_fetch_no_public_address_is_unsafe(monkeypatch):
    monkeypatch.setattr(feed_fetch, "resolve_public_ip", lambda url: None)
    server = Server(lambda r: _json({"jobs": []}))
    result = _fetch(server)
    assert (result.ok, result.error) == (False, "unsafe_host")
    assert server.calls == 0


def test_fetch_connects_to_the_validated_address():
    server = Server(lambda r: _json({"jobs": []}))
    _fetch(server)
    assert server.urls[0].host == PUBLIC_IP


def test_fetch_network_error():
    def respond(request):
        raise httpx.ConnectError("down")

    result = _fetch(Server(respond))
    assert (result.ok, result.error) == (False, "network")


# --- 4. triage ------------------------------------------------------------------


def _job(title="Engineering Lead", *paragraphs):
    return FeedJob("1", title, None, None, None, None, tuple(paragraphs))


def test_triage_matches_a_title_keyword():
    assert source_service.passes_triage(_job("Head of Platform"), ["head of platform"])


def test_triage_matches_a_description_only_keyword():
    job = _job("Engineering Lead", "Own the technology roadmap.")
    assert source_service.passes_triage(job, ["technology roadmap"])


def test_triage_is_case_insensitive():
    job = _job("HEAD OF PLATFORM", "OWN THE Technology Roadmap")
    assert source_service.passes_triage(job, ["head of platform"])
    assert source_service.passes_triage(
        _job("x", "OWN THE Technology Roadmap"), ["technology roadmap"]
    )


def test_triage_rejects_when_nothing_matches():
    job = _job("Warehouse Associate", "Pick and pack orders.")
    assert not source_service.passes_triage(job, ["technology roadmap", "head of"])


def test_triage_empty_keywords_pass_everything():
    assert source_service.passes_triage(_job("Warehouse Associate"), [])


@pytest.mark.parametrize("kw", ["cto", "CTO"])
def test_triage_is_whole_words_not_substrings(kw):
    assert not source_service.passes_triage(_job("Director of Sales"), [kw])
    assert not source_service.passes_triage(
        _job("Sales Lead", "Directors report to the board."), [kw]
    )


@pytest.mark.parametrize("title", ["CTO", "Interim CTO/COO", "cto, remote"])
def test_triage_matches_a_keyword_as_a_word(title):
    assert source_service.passes_triage(_job(title), ["cto"])


def test_triage_matches_a_word_in_the_description():
    job = _job("Engineering Lead", "Reports to the CTO.")
    assert source_service.passes_triage(job, ["cto"])


def test_triage_multi_word_keyword():
    job = _job("Engineering Lead", "Five years of experience managing managers.")
    assert source_service.passes_triage(job, ["managing managers"])
    assert not source_service.passes_triage(
        _job("Engineering Lead", "managing many managers"), ["managing managers"]
    )


def test_triage_keyword_with_a_space_is_case_insensitive():
    assert source_service.passes_triage(_job("vp technology"), ["VP Technology"])
    assert source_service.passes_triage(_job("VP Technology"), ["vp technology"])
