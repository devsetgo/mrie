# -*- coding: utf-8 -*-
"""
Career web discovery (E5a): reading the search response, adding a web search,
running it through the worker pass, leads, spend, the leads page, export and
per-user isolation.

Synthetic data only. The OpenAI call (web_discovery.call_search) and the page
fetches (web_discovery.fetch_html) are always replaced; nothing touches the
network.
"""

# ruff: noqa: F401, F811

import json
import re
import types
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import Select

from src.db_tables import (
    CareerLeads,
    CareerNotificationOutbox,
    CareerOpportunitySources,
    CareerSearchRuns,
    CareerSearchSources,
    CareerUsageLedger,
    CareerWorkItems,
)
from src.functions.career import opportunity_import, spend, web_discovery, work_queue
from src.functions.encrypt import decrypt_text
from src.resources import db_ops
from src.settings import settings
from tests.helpers import create_user, login_as

# Fixtures are imported so pytest finds them; F811 is the by-name use below.
from tests.test_career_qualification import (
    JSON,
    _admin_id,
    _csrf,
    _now,
    _other_user_with_documents,
    _past,
    _rows,
    approved,
    career_on,
    client_,
    user,
)
from tests.test_career_sources import (
    COMPANY,
    LONG,
    NOT_MATCHING,
    SOURCES,
    _act,
    _alerts,
    _due_now,
    _near,
    _opps,
    _pass,
    _patch_source,
    _pause_search,
    _runs,
    _source,
    _sources,
    board,
    env,
    rater,
    search_on,
)

LEADS = "/career/leads"
URL1 = "https://jobs.example.com/x/1"
PRICE = 0.01
PRICE_MICROS = 10_000


# --- fakes and helpers ----------------------------------------------------------


@pytest.fixture
def disco(env, monkeypatch):
    monkeypatch.setattr(settings, "career_discovery_model", "test-model")
    monkeypatch.setattr(settings, "career_web_search_call_usd", PRICE)
    return env


def response(urls, calls=1, usage=(5000, 300), titles=None):
    notes = [
        {"type": "url_citation", "url": u, "title": (titles or {}).get(u, "Cited " + u)}
        for u in urls
    ]
    return {
        "output": [{"type": "web_search_call"}] * calls
        + [
            {
                "type": "message",
                "content": [
                    {"type": "output_text", "text": "Found.", "annotations": notes}
                ],
            }
        ],
        "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
    }


def posting_page(title="Engineering Lead", text=LONG, date="2026-11-20"):
    data = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": title,
        "hiringOrganization": {"name": COMPANY},
        "description": "<p>" + text + "</p>",
        "datePosted": date,
    }
    return (
        "<html><head><title>Job</title>"
        f'<script type="application/ld+json">{json.dumps(data)}</script>'
        "</head><body><p>Job</p></body></html>"
    )


PLAIN_PAGE = (
    "<html><head><title>Blog</title></head><body><p>A short note.</p></body></html>"
)


class Search:
    """The fake OpenAI call: what it answers and how often it was asked."""

    def __init__(self):
        self.answer = response([URL1])
        self.error = None
        self.calls = []

    async def __call__(self, model, query, scope, max_output):
        self.calls.append((model, query, scope, max_output))
        if self.error:
            raise self.error
        return self.answer


class Pages:
    """The fake page fetch, keyed by canonical URL."""

    def __init__(self):
        self.pages = {}
        self.default = None
        self.calls = []

    async def __call__(self, url, transport=None):
        self.calls.append(url)
        html = self.pages.get(url, self.default)
        return None if html is None else (url, html)


@pytest.fixture
def search(monkeypatch):
    fake = Search()
    monkeypatch.setattr(web_discovery, "call_search", fake)
    return fake


@pytest.fixture
def pages(monkeypatch):
    fake = Pages()
    monkeypatch.setattr(web_discovery, "fetch_html", fake)
    return fake


def _web_form(token, **over):
    return {
        "csrf_token": token,
        "name": "Platform roles",
        "query": "VP of engineering, platform modernization, Boston or remote",
        "scope": "job_boards",
        "interval_hours": "6",
    } | over


def _post_web(client, **over):
    return client.post(
        f"{SOURCES}/web",
        data=_web_form(_csrf(client, SOURCES), **over),
        follow_redirects=False,
    )


def _add_web(client, **over):
    result = _post_web(client, **over)
    assert result.status_code == 303, result.text[:300]
    assert result.headers["location"] == f"{SOURCES}?msg=web_added"
    return _sources(client)[-1]


def _leads(client, user_id=None):
    return _rows(client, CareerLeads, user_id)


def _ledger(client, user_id=None):
    return _rows(client, CareerUsageLedger, user_id)


def _items(client, user_id=None):
    return _rows(client, CareerWorkItems, user_id)


def _run_web(client, source_id=None):
    if source_id:
        _due_now(client, source_id)
    return _pass(client, "--process", "due")


def _last_run(client):
    return _runs(client)[-1]


def _first(rows, **where):
    (row,) = [r for r in rows if all(getattr(r, k) == v for k, v in where.items())]
    return row


# --- pure: response, tool config, fee -------------------------------------------


def test_read_response_counts_only_url_citations():
    raw = {
        "output": [
            {"type": "web_search_call"},
            {"type": "web_search_call"},
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": "See https://only-in-text.example.com/job",
                        "annotations": [
                            {
                                "type": "url_citation",
                                "url": "https://a.example/1",
                                "title": "A",
                            },
                            {"type": "file_citation", "url": "https://file.example/2"},
                            {
                                "type": "url_citation",
                                "url": "https://b.example/2",
                                "title": "B",
                            },
                            {
                                "type": "url_citation",
                                "url": "https://a.example/1",
                                "title": "Again",
                            },
                            {"type": "url_citation", "url": None},
                        ],
                    }
                ],
            },
        ],
        "usage": {"input_tokens": 123, "output_tokens": 45},
    }
    answer = web_discovery.read_response(raw)
    assert answer.citations == [
        ("https://a.example/1", "A"),
        ("https://b.example/2", "B"),
    ]
    assert answer.search_calls == 2
    assert (answer.input_tokens, answer.output_tokens) == (123, 45)
    assert all("only-in-text" not in u for u, _ in answer.citations)


def test_read_response_caps_titles_at_300():
    answer = web_discovery.read_response(
        response(["https://a.example/1"], titles={"https://a.example/1": "t" * 500})
    )
    assert len(answer.citations[0][1]) == 300


def test_read_response_with_no_usage_or_output():
    answer = web_discovery.read_response({})
    assert (answer.citations, answer.search_calls) == ([], 0)
    assert (answer.input_tokens, answer.output_tokens) == (0, 0)


def test_read_response_works_with_attribute_objects():
    ns = types.SimpleNamespace
    raw = ns(
        output=[
            ns(type="web_search_call"),
            ns(
                type="message",
                content=[
                    ns(
                        annotations=[
                            ns(
                                type="url_citation",
                                url="https://a.example/1",
                                title="A",
                            ),
                            ns(
                                type="url_citation",
                                url="https://a.example/1",
                                title="A",
                            ),
                        ]
                    )
                ],
            ),
        ],
        usage=ns(input_tokens=7, output_tokens=3),
    )
    answer = web_discovery.read_response(raw)
    assert answer.citations == [("https://a.example/1", "A")]
    assert answer.search_calls == 1
    assert (answer.input_tokens, answer.output_tokens) == (7, 3)


def test_tool_config_by_scope():
    boards = web_discovery.tool_config("job_boards")
    assert boards["type"] == "web_search"
    assert boards["filters"]["allowed_domains"] == list(web_discovery.JOB_BOARD_DOMAINS)
    assert "filters" not in web_discovery.tool_config("web")


def test_fee_micros(monkeypatch):
    monkeypatch.setattr(settings, "career_web_search_call_usd", 0.01)
    assert web_discovery.fee_micros(3) == 30_000
    assert web_discovery.fee_micros(0) == 0
    monkeypatch.setattr(settings, "career_web_search_call_usd", None)
    assert web_discovery.fee_micros(3) == 0


# --- adding a web search --------------------------------------------------------


def test_add_web_search(disco):
    result = _post_web(disco, scope="web", interval_hours="12")
    assert (result.status_code, result.headers["location"]) == (
        303,
        f"{SOURCES}?msg=web_added",
    )
    row = _source(disco)
    query = "VP of engineering, platform modernization, Boston or remote"
    assert (row.provider, row.search_scope, row.interval_minutes) == ("web", "web", 720)
    assert row.company_name == "Platform roles"
    assert row.user_id == _admin_id(disco)
    assert row.enabled is True
    assert query.encode() not in bytes(row.encrypted_query)
    assert decrypt_text(row.encrypted_query) == query


def test_web_interval_under_six_hours_is_a_form_error(disco):
    result = _post_web(disco, interval_hours="5")
    assert result.status_code == 200
    assert _sources(disco) == []
    assert _post_web(disco, interval_hours="6").status_code == 303
    assert _source(disco).interval_minutes == 360


@pytest.mark.parametrize("query", ["x" * 301, "", "   "])
def test_bad_web_query_is_rejected(disco, query):
    result = _post_web(disco, query=query)
    assert result.status_code in (200, 303)
    if result.status_code == 303:
        assert result.headers["location"] == f"{SOURCES}?msg=bad_query"
    assert _sources(disco) == []


def test_web_scope_must_be_known(disco):
    assert _post_web(disco, scope="everywhere").status_code == 200
    assert _sources(disco) == []


def test_sources_page_shows_the_search_without_a_check_button(disco):
    source = _add_web(disco)
    page = disco.get(SOURCES).text
    assert "Web search: VP of engineering" in page
    assert f"/{source.pkid}/check" not in page
    assert f"/{source.pkid}/run" in page


def test_check_on_a_web_source_is_404(disco):
    source = _add_web(disco)
    assert _act(disco, source.pkid, "check", headers=JSON).status_code == 404


# --- running --------------------------------------------------------------------


def test_a_posting_becomes_an_opportunity(disco, search, pages):
    pages.pages[URL1] = posting_page()
    source = _add_web(disco)
    _pass(disco, "--process", "due")
    (opp,) = _opps(disco)
    assert opp.title == "Engineering Lead"
    assert opp.posted_at.date().isoformat() == "2026-11-20"
    assert opp.posted_date_source == "posting"
    assert opp.completeness == "complete"
    identities = _rows(disco, CareerOpportunitySources)
    assert identities
    assert all(i.search_source_id == source.pkid for i in identities)
    (item,) = _items(disco)
    assert item.payload_json["alert"] is True
    assert item.payload_json["opportunity_id"] == opp.pkid
    run = _last_run(disco)
    assert run.outcome == "succeeded"
    counts = run.counts_json
    assert (
        counts["fetched"],
        counts["new"],
        counts["queued"],
        counts["search_calls"],
    ) == (1, 1, 1, 1)
    assert _leads(disco) == []
    assert search.calls[0][1].startswith("VP of engineering")
    assert search.calls[0][2] == "job_boards"


def test_non_posting_page_is_a_lead_not_a_job(disco, search, pages):
    pages.pages[URL1] = PLAIN_PAGE
    _add_web(disco)
    _pass(disco, "--process", "due")
    (lead,) = _leads(disco)
    assert (lead.reason, lead.state, lead.times_seen) == ("not_a_posting", "new", 1)
    assert decrypt_text(lead.encrypted_url) == URL1
    assert decrypt_text(lead.encrypted_title) == "Cited " + URL1
    assert _opps(disco) == []
    assert _items(disco) == []
    assert _alerts(disco) == []
    assert _last_run(disco).counts_json["leads"] == 1


def test_unreadable_page_is_a_fetch_failed_lead(disco, search, pages):
    pages.default = None
    _add_web(disco)
    _pass(disco, "--process", "due")
    (lead,) = _leads(disco)
    assert lead.reason == "fetch_failed"
    assert _opps(disco) == []
    assert _items(disco) == []
    assert _alerts(disco) == []


def test_posting_without_a_description_is_a_lead(disco, search, pages):
    pages.pages[URL1] = posting_page(text="Too short.")
    _add_web(disco)
    _pass(disco, "--process", "due")
    (lead,) = _leads(disco)
    assert lead.reason == "no_description"
    assert _opps(disco) == []
    assert _items(disco) == []
    assert _alerts(disco) == []


def test_posting_that_fails_triage_is_skipped(disco, search, pages):
    pages.pages[URL1] = posting_page(title="Warehouse Associate", text=NOT_MATCHING)
    _add_web(disco)
    _pass(disco, "--process", "due")
    assert _opps(disco) == []
    assert _leads(disco) == []
    counts = _last_run(disco).counts_json
    assert counts["skipped_triage"] == 1
    assert counts["new"] == 0


def test_the_same_url_cited_twice_is_checked_once(disco, search, pages):
    search.answer = response([URL1, URL1 + "?utm_source=x", URL1])
    pages.default = PLAIN_PAGE
    _add_web(disco)
    _pass(disco, "--process", "due")
    assert pages.calls == [URL1]
    assert len(_leads(disco)) == 1


def test_only_ten_leads_are_checked_a_run(disco, search, pages):
    urls = [f"https://jobs.example.com/x/{n}" for n in range(14)]
    search.answer = response(urls)
    pages.default = PLAIN_PAGE
    _add_web(disco)
    _pass(disco, "--process", "due")
    assert len(pages.calls) == web_discovery.MAX_LEADS_PER_RUN == 10
    assert pages.calls == urls[:10]
    assert _last_run(disco).counts_json["deferred"] == 4
    assert len(_leads(disco)) == 10


def test_a_lead_seen_again_is_counted_not_duplicated(disco, search, pages):
    pages.default = PLAIN_PAGE
    source = _add_web(disco)
    _pass(disco, "--process", "due")
    _run_web(disco, source.pkid)
    (lead,) = _leads(disco)
    assert lead.times_seen == 2
    assert lead.state == "new"


def test_a_dismissed_lead_is_not_fetched_again(disco, search, pages):
    pages.default = PLAIN_PAGE
    source = _add_web(disco)
    _pass(disco, "--process", "due")
    (lead,) = _leads(disco)
    token = _csrf(disco, SOURCES)
    disco.post(f"{LEADS}/{lead.pkid}/dismiss", data={"csrf_token": token})
    assert len(pages.calls) == 1
    _run_web(disco, source.pkid)
    assert len(pages.calls) == 1
    (lead,) = _leads(disco)
    assert lead.state == "dismissed"
    assert _last_run(disco).counts_json["leads_skipped"] == 1


def test_a_lead_that_became_a_posting_is_imported(disco, search, pages):
    pages.pages[URL1] = PLAIN_PAGE
    source = _add_web(disco)
    _pass(disco, "--process", "due")
    assert _leads(disco)[0].state == "new"
    pages.pages[URL1] = posting_page()
    _run_web(disco, source.pkid)
    (lead,) = _leads(disco)
    (opp,) = _opps(disco)
    assert (lead.state, lead.opportunity_id) == ("imported", opp.pkid)


def test_a_known_posting_is_seen_again(disco, search, pages):
    pages.pages[URL1] = posting_page()
    source = _add_web(disco)
    _pass(disco, "--process", "due")
    _run_web(disco, source.pkid)
    assert len(_opps(disco)) == 1
    counts = _last_run(disco).counts_json
    assert (counts["new"], counts["seen_again"]) == (0, 1)


# --- spend ----------------------------------------------------------------------


def test_discovery_is_settled_with_tokens_plus_search_fees(disco, search, pages):
    search.answer = response([URL1], calls=2, usage=(5000, 300))
    pages.default = PLAIN_PAGE
    _add_web(disco)
    _pass(disco, "--process", "due")
    row = _first(_ledger(disco), operation="discovery")
    assert row.status == "settled"
    assert (row.input_tokens, row.output_tokens) == (5000, 300)
    # test-model: 1 micro-dollar per input token, 10 per output token.
    assert row.actual_micros == 5000 * 1 + 300 * 10 + 2 * PRICE_MICROS
    query = "VP of engineering, platform modernization, Boston or remote"
    est = spend.estimate_tokens(len(web_discovery.INSTRUCTIONS) + len(query))
    extra = web_discovery.RESULT_TOKENS_PER_SEARCH * web_discovery.MAX_SEARCH_CALLS
    expected = (
        est
        + extra
        + settings.career_max_output_tokens * 10
        + web_discovery.MAX_SEARCH_CALLS * PRICE_MICROS
    )
    assert row.reserved_micros == expected


def test_no_search_price_waits_without_calling_the_model(
    disco, search, pages, monkeypatch
):
    monkeypatch.setattr(settings, "career_web_search_call_usd", None)
    _add_web(disco)
    _pass(disco, "--process", "due")
    assert search.calls == []
    run = _last_run(disco)
    assert (run.outcome, run.error_code) == ("failed", "spend_no_price")
    row = _source(disco)
    assert (row.status, row.last_error_code) == ("waiting", "spend_no_price")
    assert row.consecutive_failures == 0
    assert _near(row.backoff_until, _now() + timedelta(minutes=60))
    assert _ledger(disco) == []


def test_ai_off_waits(disco, search, pages, monkeypatch):
    monkeypatch.setattr(settings, "career_ai_enabled", False)
    _add_web(disco)
    _pass(disco, "--process", "due")
    assert search.calls == []
    row = _source(disco)
    assert (row.status, row.last_error_code) == ("waiting", "spend_ai_disabled")
    assert row.consecutive_failures == 0


def test_a_zero_daily_cap_waits(disco, search, pages, monkeypatch):
    monkeypatch.setattr(settings, "career_daily_ai_budget_usd", 0)
    _add_web(disco)
    _pass(disco, "--process", "due")
    assert search.calls == []
    row = _source(disco)
    assert row.status == "waiting"
    assert row.last_error_code.startswith("spend_")
    assert row.consecutive_failures == 0


def test_an_api_error_releases_the_reservation(disco, search, pages):
    search.error = RuntimeError("boom")
    _add_web(disco)
    _pass(disco, "--process", "due")
    run = _last_run(disco)
    assert (run.outcome, run.error_code) == ("failed", "api_error")
    assert _first(_ledger(disco), operation="discovery").status == "released"
    assert _source(disco).consecutive_failures == 1


class APITimeoutError(Exception):
    """Named like openai's, which work_queue.is_timeout recognises by name."""


@pytest.mark.parametrize("exc", [httpx.TimeoutException("t"), APITimeoutError("t")])
def test_a_timeout_leaves_the_reservation_uncertain(disco, search, pages, exc):
    search.error = exc
    _add_web(disco)
    _pass(disco, "--process", "due")
    run = _last_run(disco)
    assert (run.outcome, run.error_code) == ("failed", "timeout")
    assert _first(_ledger(disco), operation="discovery").status == "uncertain"


def test_search_off_runs_nothing(disco, search, pages, monkeypatch):
    _add_web(disco)
    monkeypatch.setattr(settings, "career_search_enabled", False)
    _pass(disco, "--process", "due")
    assert search.calls == []
    assert _runs(disco) == []


def test_paused_search_runs_nothing(disco, search, pages):
    _add_web(disco)
    _pause_search(disco, _admin_id(disco))
    _pass(disco, "--process", "due")
    assert search.calls == []
    assert _runs(disco) == []


# --- the leads page and actions -------------------------------------------------


def _lead_from_run(client, search, pages, page=PLAIN_PAGE, url=URL1):
    pages.pages[url] = page
    search.answer = response([url], titles={url: "A fictional lead"})
    source = _add_web(client)
    _pass(client, "--process", "due")
    return source, _leads(client)[-1]


def test_leads_page_lists_new_leads(disco, search, pages):
    source, lead = _lead_from_run(disco, search, pages)
    page = disco.get(LEADS).text
    assert "A fictional lead" in page
    assert f'href="{URL1}"' in page
    assert "noopener" in page
    assert reason_text("not_a_posting") in page
    assert "Platform roles" in page
    sources = disco.get(SOURCES).text
    assert "1 lead to review" in sources
    assert 'href="/career/leads"' in sources


def reason_text(key):
    return web_discovery.LEAD_REASONS[key]


def test_dismiss_removes_the_lead_from_the_page(disco, search, pages):
    _, lead = _lead_from_run(disco, search, pages)
    result = disco.post(
        f"{LEADS}/{lead.pkid}/dismiss",
        data={"csrf_token": _csrf(disco, SOURCES)},
        follow_redirects=False,
    )
    assert (result.status_code, result.headers["location"]) == (
        303,
        f"{LEADS}?msg=dismissed",
    )
    assert _leads(disco)[0].state == "dismissed"
    assert "A fictional lead" not in disco.get(LEADS).text
    assert "lead to review" not in disco.get(SOURCES).text
    # Dismissing again: it is no longer a new lead.
    again = disco.post(
        f"{LEADS}/{lead.pkid}/dismiss",
        data={"csrf_token": _csrf(disco, SOURCES)},
        headers=JSON,
    )
    assert again.status_code == 404


def test_import_adds_the_page_like_a_pasted_link(disco, search, pages, monkeypatch):
    _, lead = _lead_from_run(disco, search, pages)

    async def fetch(url, transport=None):
        assert url == URL1
        return url, posting_page()

    monkeypatch.setattr(opportunity_import, "fetch_html", fetch)
    result = disco.post(
        f"{LEADS}/{lead.pkid}/import",
        data={"csrf_token": _csrf(disco, SOURCES)},
        follow_redirects=False,
    )
    (opp,) = _opps(disco)
    assert result.status_code == 303
    assert result.headers["location"] == f"/career/opportunities/{opp.pkid}?msg=added"
    row = _leads(disco)[0]
    assert (row.state, row.opportunity_id) == ("imported", opp.pkid)
    assert "A fictional lead" not in disco.get(LEADS).text
    # An imported lead can't be imported (or dismissed) again.
    again = disco.post(
        f"{LEADS}/{lead.pkid}/import",
        data={"csrf_token": _csrf(disco, SOURCES)},
        headers=JSON,
    )
    assert again.status_code == 404


def test_unknown_lead_action_is_404(disco, search, pages):
    _, lead = _lead_from_run(disco, search, pages)
    result = disco.post(
        f"{LEADS}/{lead.pkid}/bogus",
        data={"csrf_token": _csrf(disco, SOURCES)},
        headers=JSON,
    )
    assert result.status_code == 404
    assert _leads(disco)[0].state == "new"


def test_dismissed_lead_cannot_be_imported(disco, search, pages):
    _, lead = _lead_from_run(disco, search, pages)
    token = _csrf(disco, SOURCES)
    disco.post(f"{LEADS}/{lead.pkid}/dismiss", data={"csrf_token": token})
    result = disco.post(
        f"{LEADS}/{lead.pkid}/import", data={"csrf_token": token}, headers=JSON
    )
    assert result.status_code == 404
    assert _opps(disco) == []


def test_another_users_lead_is_404(disco, search, pages):
    _, lead = _lead_from_run(disco, search, pages)
    _other_user_with_documents(disco)
    token = _csrf(disco, SOURCES)
    for action in ("import", "dismiss"):
        result = disco.post(
            f"{LEADS}/{lead.pkid}/{action}", data={"csrf_token": token}, headers=JSON
        )
        assert result.status_code == 404, action
    assert _leads(disco)[0].state == "new"
    assert _opps(disco) == []


def test_deleting_the_source_keeps_its_leads(disco, search, pages):
    source, lead = _lead_from_run(disco, search, pages)
    assert _act(disco, source.pkid, "delete").status_code == 303
    assert _sources(disco) == []
    (row,) = _leads(disco)
    assert row.pkid == lead.pkid
    assert row.source_id is None
    assert "A fictional lead" in disco.get(LEADS).text


def test_lead_posts_without_csrf_are_403(disco, search, pages):
    _, lead = _lead_from_run(disco, search, pages)
    for action in ("import", "dismiss"):
        result = disco.post(
            f"{LEADS}/{lead.pkid}/{action}", headers=JSON, follow_redirects=False
        )
        assert result.status_code == 403, action
    assert (
        disco.post(f"{SOURCES}/web", data=_web_form(""), headers=JSON).status_code
        == 403
    )
    assert _leads(disco)[0].state == "new"


def test_without_the_career_role_the_lead_routes_are_404(disco, search, pages):
    _, lead = _lead_from_run(disco, search, pages)
    nobody = create_user(disco, roles={})
    login_as(disco, nobody)
    assert disco.get(LEADS, headers=JSON).status_code == 404
    for action in ("import", "dismiss"):
        result = disco.post(
            f"{LEADS}/{lead.pkid}/{action}", data={"csrf_token": "x"}, headers=JSON
        )
        assert result.status_code == 404, action
    assert (
        disco.post(f"{SOURCES}/web", data=_web_form("x"), headers=JSON).status_code
        == 404
    )
    assert _leads(disco)[0].state == "new"


def test_module_off_the_lead_routes_are_404(disco, search, pages, monkeypatch):
    _, lead = _lead_from_run(disco, search, pages)
    monkeypatch.setattr(settings, "career_enabled", False)
    assert disco.get(LEADS, headers=JSON).status_code == 404
    result = disco.post(
        f"{LEADS}/{lead.pkid}/dismiss", data={"csrf_token": "x"}, headers=JSON
    )
    assert result.status_code == 404


# --- export ---------------------------------------------------------------------


def test_leads_are_exported_decrypted(disco, search, pages):
    _lead_from_run(disco, search, pages)
    token = _csrf(disco, "/career/export")
    result = disco.post("/career/export", data={"csrf_token": token, "confirm": "on"})
    assert result.status_code == 200
    (lead,) = result.json()["leads"]
    assert lead["url"] == URL1
    assert lead["title"] == "A fictional lead"
    assert lead["reason"] == "not_a_posting"
    assert "encrypted_url" not in lead


# --- isolation ------------------------------------------------------------------


def test_another_users_web_search_never_touches_the_admins_data(disco, search, pages):
    admin = _admin_id(disco)
    other = _other_user_with_documents(disco)
    pages.pages[URL1] = posting_page()
    pages.pages["https://jobs.example.com/x/2"] = PLAIN_PAGE
    search.answer = response(
        [URL1, "https://jobs.example.com/x/2"],
        titles={URL1: "Other posting", "https://jobs.example.com/x/2": "Other lead"},
    )
    _add_web(disco)  # logged in as the other user
    _pass(disco, "--process", "due")
    assert len(_opps(disco, other)) == 1
    assert len(_leads(disco, other)) == 1
    assert _opps(disco, admin) == []
    assert _leads(disco, admin) == []
    assert _sources(disco, admin) == []
    assert "Other lead" in disco.get(LEADS).text

    # Back as the admin: none of the other user's leads show.
    login_as(disco, admin, is_admin=True, roles={})
    page = disco.get(LEADS).text
    assert "Other lead" not in page
    assert "No leads to review" in page
    assert "lead to review" not in disco.get(SOURCES).text
