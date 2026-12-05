# -*- coding: utf-8 -*-
"""
Career job sources: managing feeds, running them through the worker pass
against a mocked Greenhouse board, triage, the baseline run, errors and
backoff, the search gates, leases, and per-user isolation.

Synthetic data only (employer "Example Co (fictional)", board "exampleco").
The feed is an httpx.MockTransport and the model call is replaced; nothing
touches the network.
"""

# ruff: noqa: F401, F811

import asyncio
import html
import json
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import Select, insert, update

from src.db_tables import (
    CareerAccounts,
    CareerCompanies,
    CareerNotificationOutbox,
    CareerOpportunities,
    CareerOpportunitySources,
    CareerSearchRuns,
    CareerSearchSources,
    CareerWorkItems,
)
from src.functions.career import feed_fetch, source_service, work_queue, worker
from src.functions.career.source_service import RunOutcome
from src.functions.module_access import ModuleUser
from src.resources import db_ops
from src.settings import ModelPrice, settings
from tests.helpers import create_user, login_as

# Fixtures are imported so pytest finds them; F811 is the by-name use below.
from tests.test_career_qualification import (
    JSON,
    LONG,
    NEW,
    _admin_id,
    _csrf,
    _import_and_approve,
    _items,
    _now,
    _other_user_with_documents,
    _past,
    _rows,
    _set_item,
    approved,
    career_on,
    client_,
    user,
)
from tests.test_career_review import HIGH, Rater

SOURCES = "/career/sources"
COMPANY = "Example Co (fictional)"
NOT_MATCHING = "Pick and pack orders on the night shift in the warehouse. " * 8


# --- the mocked board -----------------------------------------------------------


def gh_job(n, *, match=True, **over):
    """A Greenhouse record. A matching one mentions "claims platforms" (a
    responsibility keyword in the sample policy) in the description only."""
    text = LONG if match else NOT_MATCHING
    raw = {
        "id": 4000000 + n,
        "title": f"Engineering Lead {n}" if match else f"Warehouse Associate {n}",
        "absolute_url": f"https://boards.greenhouse.io/exampleco/jobs/{4000000 + n}",
        "location": {"name": "Remote"},
        "content": html.escape(f"<p>{text}</p>"),
    }
    return raw | over


class Board:
    """The fake feed: what it serves and how often it was asked."""

    def __init__(self):
        self.jobs = []
        self.status = 200
        self.headers = {}
        self.calls = 0

    def __call__(self, request):
        self.calls += 1
        if self.status != 200:
            return httpx.Response(self.status, headers=self.headers)
        return httpx.Response(200, json={"jobs": self.jobs})


@pytest.fixture
def board(monkeypatch):
    served = Board()
    real = feed_fetch.fetch_feed

    async def through_mock(url, hosts, transport=None, **kw):
        return await real(url, hosts, transport=httpx.MockTransport(served), **kw)

    monkeypatch.setattr(source_service, "fetch_feed", through_mock)
    monkeypatch.setattr(feed_fetch, "resolve_public_ip", lambda url: "93.184.216.34")
    return served


@pytest.fixture
def rater(monkeypatch):
    model = Rater()
    monkeypatch.setattr(work_queue, "call_model", model)
    return model


@pytest.fixture
def search_on(monkeypatch, rater):
    """Search, AI and the module on, with an approved profile and policy
    already in place (the `approved` fixture runs first)."""
    monkeypatch.setattr(settings, "career_search_enabled", True)
    monkeypatch.setattr(settings, "career_ai_enabled", True)
    monkeypatch.setattr(settings, "career_qualification_model", "test-model")
    monkeypatch.setattr(
        settings,
        "career_model_prices",
        {"test-model": ModelPrice(input_per_mtok=1.0, output_per_mtok=10.0)},
    )


@pytest.fixture
def env(approved, board, search_on):
    return approved


# --- helpers --------------------------------------------------------------------


def _form(token, **over):
    return {
        "csrf_token": token,
        "provider": "greenhouse",
        "board_key": "exampleco",
        "company_name": COMPANY,
        "interval_minutes": "60",
    } | over


def _follow(client, **over):
    return client.post(
        SOURCES, data=_form(_csrf(client, SOURCES), **over), follow_redirects=False
    )


def _sources(client, user_id=None):
    return _rows(client, CareerSearchSources, user_id)


def _source(client, user_id=None):
    (row,) = _sources(client, user_id)
    return row


def _add_source(client, **over):
    response = _follow(client, **over)
    assert response.status_code == 303, response.text[:300]
    assert response.headers["location"] == f"{SOURCES}?msg=added"
    return _sources(client)[-1]


def _act(client, source_id, action, token=None, **kw):
    return client.post(
        f"{SOURCES}/{source_id}/{action}",
        data={"csrf_token": token or _csrf(client, SOURCES)},
        follow_redirects=False,
        **kw,
    )


def _patch_source(client, source_id, **values):
    client.portal.call(
        db_ops.execute_one,
        update(CareerSearchSources)
        .where(CareerSearchSources.pkid == source_id)
        .values(**values),
    )


def _due_now(client, source_id):
    _patch_source(
        client, source_id, next_due_at=_past(), backoff_until=None, lease_token=None
    )


def _pass(client, *argv):
    return client.portal.call(worker.run_pass, worker.parse_args(list(argv)))


def _runs(client, user_id=None):
    return _rows(client, CareerSearchRuns, user_id)


def _opps(client, user_id=None):
    return _rows(client, CareerOpportunities, user_id)


def _alerts(client, user_id=None):
    return _rows(client, CareerNotificationOutbox, user_id)


def _titles(client, user_id=None):
    return sorted(o.title for o in _opps(client, user_id))


def _near(moment, expected, seconds=30):
    return abs((moment - expected).total_seconds()) <= seconds


def _paste(client, job_id):
    response = client.post(
        NEW,
        data={
            "csrf_token": _csrf(client),
            "source_label": "Pasted by hand",
            "work_mode": "unknown",
            "url": f"https://boards.greenhouse.io/exampleco/jobs/{job_id}",
            "title": "Engineering Lead",
            "company": COMPANY,
            "description": LONG,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text[:300]


def _pause_search(client, user_id):
    client.portal.call(
        db_ops.execute_one,
        insert(CareerAccounts).values(
            pkid=str(uuid.uuid4()), user_id=user_id, search_paused=True
        ),
    )


def _module_user(user_id, admin=False):
    return ModuleUser(user_id=user_id, is_admin=admin, timezone="UTC")


# --- 5. adding a source ---------------------------------------------------------


def test_add_source(env):
    response = _follow(env, board_key="ExampleCo")
    assert response.status_code == 303
    assert response.headers["location"] == f"{SOURCES}?msg=added"
    row = _source(env)
    assert (row.board_key, row.status, row.provider) == (
        "exampleco",
        "new",
        "greenhouse",
    )
    assert (row.company_name, row.enabled, row.interval_minutes) == (COMPANY, True, 60)
    assert row.user_id == _admin_id(env)
    page = env.get(SOURCES)
    assert COMPANY in page.text
    assert "exampleco" in page.text
    assert "Not run yet" in page.text


def test_bad_board_key_is_a_form_error(env):
    response = _follow(env, board_key="../etc")
    assert response.status_code == 200
    assert "../etc" not in response.text.replace("&#47;", "/").split("<form")[0]
    assert "error" in response.text.lower() or "invalid" in response.text.lower()
    assert _sources(env) == []


def test_interval_under_thirty_is_a_form_error(env):
    response = _follow(env, interval_minutes="29")
    assert response.status_code == 200
    assert _sources(env) == []
    assert _follow(env, interval_minutes="30").status_code == 303
    assert _source(env).interval_minutes == 30


def test_unknown_provider_is_a_form_error(env):
    assert _follow(env, provider="workday").status_code == 200
    assert _sources(env) == []


def test_the_same_board_twice_is_a_duplicate(env):
    _add_source(env)
    response = _follow(env, board_key="EXAMPLECO", company_name="Another name")
    assert response.status_code == 303
    assert response.headers["location"] == f"{SOURCES}?msg=duplicate"
    assert len(_sources(env)) == 1
    assert _source(env).company_name == COMPANY
    assert "already follow" in env.get(f"{SOURCES}?msg=duplicate").text


# --- 6. actions -----------------------------------------------------------------


def test_disable_then_enable(env):
    source = _add_source(env)
    response = _act(env, source.pkid, "disable")
    assert (response.status_code, response.headers["location"]) == (
        303,
        f"{SOURCES}?msg=disabled",
    )
    assert _source(env).enabled is False
    assert "(disabled)" in env.get(SOURCES).text

    _patch_source(
        env,
        source.pkid,
        next_due_at=_now() + timedelta(days=1),
        backoff_until=_now() + timedelta(days=1),
        consecutive_failures=3,
    )
    response = _act(env, source.pkid, "enable")
    assert response.headers["location"] == f"{SOURCES}?msg=enabled"
    row = _source(env)
    assert row.enabled is True
    assert row.backoff_until is None
    assert _near(row.next_due_at, _now())


def test_delete_removes_source_and_runs_but_keeps_opportunities(env, board):
    source = _add_source(env)
    board.jobs = [gh_job(1)]
    _pass(env)
    assert len(_runs(env)) == 1
    assert len(_opps(env)) == 1

    response = _act(env, source.pkid, "delete")
    assert response.headers["location"] == f"{SOURCES}?msg=deleted"
    assert _sources(env) == []
    assert _runs(env) == []
    assert len(_opps(env)) == 1


def test_unknown_action_is_404(env):
    source = _add_source(env)
    assert _act(env, source.pkid, "explode", headers=JSON).status_code == 404
    assert _act(env, str(uuid.uuid4()), "disable", headers=JSON).status_code == 404
    assert _act(env, str(uuid.uuid4()), "delete", headers=JSON).status_code == 404
    assert _source(env).enabled is True


# --- 7. the search gates on the page --------------------------------------------


@pytest.mark.parametrize("action", ["run", "check"])
def test_run_and_check_with_search_off(env, board, monkeypatch, action):
    monkeypatch.setattr(settings, "career_search_enabled", False)
    source = _add_source(env)
    response = _act(env, source.pkid, action)
    assert response.status_code == 303
    assert response.headers["location"] == f"{SOURCES}?msg=run_off"
    assert board.calls == 0
    assert "switched off" in env.get(SOURCES).text
    assert "switched off" in env.get(f"{SOURCES}?msg=run_off").text


@pytest.mark.parametrize("action", ["run", "check"])
def test_run_and_check_with_search_paused(env, board, action):
    source = _add_source(env)
    _pause_search(env, _admin_id(env))
    response = _act(env, source.pkid, action)
    assert response.headers["location"] == f"{SOURCES}?msg=run_paused"
    assert board.calls == 0
    assert "paused for your account" in env.get(SOURCES).text


# --- 8. check -------------------------------------------------------------------


def test_check_reports_counts_and_stores_nothing(env, board):
    source = _add_source(env)
    board.jobs = [gh_job(1), gh_job(2), gh_job(3, match=False), {"title": "broken"}]
    response = _act(env, source.pkid, "check")
    assert response.status_code == 303
    assert response.headers["location"] == f"{SOURCES}?msg=checked&jobs=3&matched=2"
    assert board.calls == 1
    assert _opps(env) == []
    assert _runs(env) == []
    assert _items(env) == []
    row = _source(env)
    assert (row.status, row.last_run_at) == ("new", None)
    assert "The board has 3 jobs; 2 match" in env.get(response.headers["location"]).text


def test_check_failure_names_the_error(env, board):
    source = _add_source(env)
    board.status = 404
    response = _act(env, source.pkid, "check")
    assert response.headers["location"] == f"{SOURCES}?msg=check_failed&error=not_found"
    assert (
        "couldn&#39;t be read: not_found" in env.get(response.headers["location"]).text
        or "read: not_found" in env.get(response.headers["location"]).text
    )
    assert _source(env).enabled is True  # a check never changes the source


def test_forged_check_error_renders_unknown(env):
    forged = "<script>alert(1)</script>"
    text = env.get(f"{SOURCES}?msg=check_failed&error={forged}").text
    assert forged not in text
    assert "alert(1)" not in text
    assert "read: unknown" in text


def test_unknown_msg_shows_nothing(env):
    text = env.get(f"{SOURCES}?msg=%3Cb%3Ehello%3C/b%3E").text
    assert "<b>hello</b>" not in text


# --- 9. the first run -----------------------------------------------------------


def test_first_run_imports_only_matching_jobs(env, board):
    _add_source(env)
    board.jobs = [gh_job(1), gh_job(2), gh_job(3, match=False)]
    report = _pass(env, "--process", "due")
    assert report.results["source_succeeded"] == 1

    assert _titles(env) == ["Engineering Lead 1", "Engineering Lead 2"]
    (run,) = _runs(env)
    assert run.outcome == "succeeded"
    assert run.trigger == "schedule"
    assert run.complete_snapshot is True
    assert run.counts_json["fetched"] == 3
    assert run.counts_json["matched"] == 2
    assert run.counts_json["new"] == 2
    assert run.counts_json["skipped_triage"] == 1
    assert run.counts_json["seen_again"] == 0
    assert run.counts_json["deferred"] == 0
    assert run.counts_json["parse_errors"] == 0
    assert run.counts_json["queued"] == 2

    source = _source(env)
    assert source.status == "ok"
    assert source.last_error_code is None
    assert source.last_success_at is not None
    assert _near(source.next_due_at, _now() + timedelta(minutes=60))
    assert source.lease_token is None
    assert source.lease_expires_at is None
    assert source.consecutive_failures == 0

    found = _rows(env, CareerOpportunitySources)
    assert {f.source_type for f in found} == {"feed_greenhouse"}
    assert {f.source_label for f in found} == {f"Greenhouse: {COMPANY}"}
    identities = {f.identity_key for f in found}
    assert {
        "provider:greenhouse:exampleco:4000001",
        "provider:greenhouse:exampleco:4000002",
    } <= identities
    companies = _rows(env, CareerCompanies)
    assert [c.display_name for c in companies] == [COMPANY]
    assert {o.company_id for o in _opps(env)} == {companies[0].pkid}
    assert {o.completeness for o in _opps(env)} == {"complete"}


def test_run_with_a_broken_record_is_partial(env, board):
    _add_source(env)
    board.jobs = [gh_job(1), {"title": "broken"}, gh_job(2, match=False)]
    report = _pass(env, "--process", "due")
    assert report.results["source_partial"] == 1
    (run,) = _runs(env)
    assert run.outcome == "partial"
    assert run.complete_snapshot is False
    assert run.counts_json["parse_errors"] == 1
    assert run.counts_json["fetched"] == 2
    assert run.counts_json["new"] == 1
    assert _titles(env) == ["Engineering Lead 1"]
    assert _source(env).status == "ok"
    assert _source(env).last_success_at is not None


def test_posted_date_comes_only_from_first_published(env, board):
    _add_source(env)
    board.jobs = [
        gh_job(1, first_published="2026-11-20T09:00:00Z"),
        gh_job(2, updated_at="2026-11-27T09:00:00Z"),
    ]
    _pass(env, "--process", "due")
    by_title = {o.title: o for o in _opps(env)}
    one, two = by_title["Engineering Lead 1"], by_title["Engineering Lead 2"]
    assert (one.posted_at.year, one.posted_at.month, one.posted_at.day) == (
        2026,
        11,
        20,
    )
    assert one.posted_date_source == "posting"
    assert two.posted_at is None
    assert two.posted_date_source is None


def test_the_page_shows_what_the_last_run_found(env, board):
    _add_source(env)
    board.jobs = [gh_job(1), gh_job(2, match=False)]
    _pass(env, "--process", "due")
    text = env.get(SOURCES).text
    assert "2 jobs, 1 matched, 1 new" in text
    assert "OK" in text


# --- 10. the baseline run -------------------------------------------------------


def test_baseline_run_assesses_without_alerts_then_new_jobs_alert(env, board, rater):
    source = _add_source(env)
    board.jobs = [gh_job(1), gh_job(2)]
    _pass(env)  # sources, then the work pass
    items = _items(env)
    assert len(items) == 2
    assert [i.payload_json["alert"] for i in items] == [False, False]
    assert {i.state for i in items} == {"completed"}
    assert rater.calls == 2
    assert _alerts(env) == []  # high assessments, no alerts

    # A job that first appears on a later run alerts.
    board.jobs = [gh_job(1), gh_job(2), gh_job(3)]
    _due_now(env, source.pkid)
    _pass(env)
    new_items = [i for i in _items(env) if i.pkid not in {x.pkid for x in items}]
    assert len(new_items) == 1
    assert new_items[0].payload_json["alert"] is True
    assert rater.calls == 3
    alerts = _alerts(env)
    assert len(alerts) == 1
    new_opp = [o for o in _opps(env) if o.title == "Engineering Lead 3"][0]
    assert alerts[0].opportunity_id == new_opp.pkid


def test_baseline_lasts_until_a_run_defers_nothing(env, board, monkeypatch):
    monkeypatch.setattr(source_service, "MAX_NEW_PER_RUN", 2)
    source = _add_source(env)
    board.jobs = [gh_job(n) for n in range(1, 6)]
    seen = set()

    def run_and_new_items():
        _due_now(env, source.pkid)
        _pass(env)
        items = [i for i in _items(env) if i.pkid not in seen]
        seen.update(i.pkid for i in items)
        return items, _source(env)

    items, row = run_and_new_items()  # 2 new, 3 deferred
    assert len(items) == 2
    assert row.baseline_done is False
    assert [i.payload_json["alert"] for i in items] == [False, False]
    items, row = run_and_new_items()  # 2 new, 1 deferred
    assert len(items) == 2
    assert row.baseline_done is False
    assert [i.payload_json["alert"] for i in items] == [False, False]
    items, row = run_and_new_items()  # 1 new, 0 deferred: still baseline
    assert len(items) == 1
    assert row.baseline_done is True
    assert items[0].payload_json["alert"] is False
    assert len(_opps(env)) == 5
    assert _alerts(env) == []

    board.jobs = [gh_job(n) for n in range(1, 7)]  # a genuinely new job
    items, row = run_and_new_items()
    assert len(items) == 1
    assert items[0].payload_json["alert"] is True
    alerts = _alerts(env)
    assert len(alerts) == 1
    late = [o for o in _opps(env) if o.title == "Engineering Lead 6"][0]
    assert alerts[0].opportunity_id == late.pkid


# --- 11. an unchanged feed ------------------------------------------------------


def test_second_run_of_an_unchanged_feed_adds_nothing(env, board, rater):
    source = _add_source(env)
    board.jobs = [gh_job(1), gh_job(2)]
    _pass(env)
    items_before = {i.pkid for i in _items(env)}
    calls_before = rater.calls

    _due_now(env, source.pkid)
    _pass(env)
    runs = sorted(_runs(env), key=lambda r: r.started_at)
    assert len(runs) == 2
    second = runs[1].counts_json
    assert (second["new"], second["seen_again"], second["queued"]) == (0, 2, 0)
    assert {i.pkid for i in _items(env)} == items_before
    assert len(_opps(env)) == 2
    assert rater.calls == calls_before


# --- 12. the per-run cap --------------------------------------------------------


def test_max_new_per_run(env, board, monkeypatch):
    monkeypatch.setattr(source_service, "MAX_NEW_PER_RUN", 2)
    source = _add_source(env)
    board.jobs = [gh_job(n) for n in range(1, 6)]
    _pass(env, "--process", "due")
    (run,) = _runs(env)
    assert run.counts_json["matched"] == 5
    assert (run.counts_json["new"], run.counts_json["deferred"]) == (2, 3)
    assert len(_opps(env)) == 2

    # Jobs already imported don't count against the cap, so each later run
    # takes up to two more until the board is done.
    _due_now(env, source.pkid)
    _pass(env, "--process", "due")
    assert len(_opps(env)) == 4
    _due_now(env, source.pkid)
    _pass(env, "--process", "due")
    assert len(_opps(env)) == 5
    last = sorted(_runs(env), key=lambda r: r.started_at)[-1]
    assert (last.counts_json["new"], last.counts_json["deferred"]) == (1, 0)
    assert _titles(env) == [f"Engineering Lead {n}" for n in range(1, 6)]


# --- 13. dedup against a manual import ------------------------------------------


def test_feed_job_already_pasted_by_hand_is_one_opportunity(env, board):
    _add_source(env)
    _paste(env, 4000001)
    assert len(_opps(env)) == 1
    board.jobs = [gh_job(1)]
    _pass(env, "--process", "due")
    assert len(_opps(env)) == 1
    (run,) = _runs(env)
    assert (run.counts_json["new"], run.counts_json["seen_again"]) == (0, 1)


# --- 14. errors -----------------------------------------------------------------


@pytest.mark.parametrize(
    "status,state,code",
    [(404, "invalid", "not_found"), (403, "auth", "auth"), (401, "auth", "auth")],
)
def test_wrong_or_private_board_disables_the_source(env, board, status, state, code):
    _add_source(env)
    board.status = status
    report = _pass(env, "--process", "due")
    assert report.results["source_failed"] == 1
    source = _source(env)
    assert (source.status, source.enabled, source.last_error_code) == (
        state,
        False,
        code,
    )
    assert source.lease_token is None
    (run,) = _runs(env)
    assert (run.outcome, run.error_code) == ("failed", code)
    assert run.complete_snapshot is False
    label = source_service.STATUS_LABELS[state].replace("'", "&#39;")  # Jinja escaping
    assert label in env.get(SOURCES).text

    # Disabled, so a later pass doesn't try again.
    board.calls = 0
    _pass(env, "--process", "due")
    assert board.calls == 0


def test_rate_limit_backs_off_for_retry_after_and_stays_enabled(env, board):
    _add_source(env)
    board.status = 429
    board.headers = {"retry-after": "120"}
    _pass(env, "--process", "due")
    source = _source(env)
    assert (source.status, source.enabled) == ("rate_limited", True)
    assert _near(source.backoff_until, _now() + timedelta(seconds=120))
    assert source.last_error_code == "rate_limited"


def test_rate_limit_without_retry_after_waits_thirty_minutes(env, board):
    _add_source(env)
    board.status = 429
    _pass(env, "--process", "due")
    assert _near(_source(env).backoff_until, _now() + timedelta(minutes=30))


def test_server_errors_back_off_five_then_fifteen_minutes(env, board):
    source = _add_source(env)
    board.status = 500
    _pass(env, "--process", "due")
    row = _source(env)
    assert (row.status, row.enabled, row.consecutive_failures) == ("error", True, 1)
    assert row.last_error_code == "server"
    assert _near(row.backoff_until, _now() + timedelta(minutes=5))

    # In backoff: not due, so no fetch.
    board.calls = 0
    _pass(env, "--process", "due")
    assert board.calls == 0
    assert _source(env).consecutive_failures == 1

    _patch_source(env, source.pkid, backoff_until=_past())
    _pass(env, "--process", "due")
    row = _source(env)
    assert row.consecutive_failures == 2
    assert _near(row.backoff_until, _now() + timedelta(minutes=15))
    assert board.calls == 1


def test_success_after_failures_resets_the_count(env, board):
    source = _add_source(env)
    board.status = 500
    _pass(env, "--process", "due")
    assert _source(env).consecutive_failures == 1

    board.status = 200
    board.jobs = [gh_job(1)]
    _patch_source(env, source.pkid, backoff_until=_past())
    _pass(env, "--process", "due")
    row = _source(env)
    assert (row.status, row.consecutive_failures) == ("ok", 0)
    assert row.last_error_code is None
    assert row.backoff_until is None
    assert row.last_success_at is not None


@pytest.mark.parametrize("backoff", [True, False])
def test_a_source_in_backoff_is_not_due(env, board, backoff):
    source = _add_source(env)
    if backoff:
        _patch_source(env, source.pkid, backoff_until=_now() + timedelta(hours=1))
    else:
        _patch_source(env, source.pkid, next_due_at=_now() + timedelta(hours=1))
    ids = env.portal.call(source_service.due_source_ids)
    assert ids == []
    _pass(env, "--process", "due")
    assert board.calls == 0
    _patch_source(env, source.pkid, next_due_at=_past(), backoff_until=_past())
    assert [s for _, s in env.portal.call(source_service.due_source_ids)] == [
        source.pkid
    ]


# --- 15. gates (AC-27) ----------------------------------------------------------


def test_search_off_makes_no_fetch_but_manual_import_works(env, board, monkeypatch):
    _add_source(env)
    monkeypatch.setattr(settings, "career_search_enabled", False)
    report = _pass(env)
    assert board.calls == 0
    assert "search off" in report.notes
    assert _runs(env) == []
    _paste(env, 4000009)  # manual import is unaffected
    assert len(_opps(env)) == 1
    assert len(_items(env)) == 1  # and still queued for assessment


def test_a_paused_user_is_skipped(env, board):
    _add_source(env)
    _pause_search(env, _admin_id(env))
    report = _pass(env, "--process", "due")
    assert report.skipped_users == 1
    assert report.planned == 0
    assert board.calls == 0
    assert _runs(env) == []


def test_a_user_without_the_career_role_is_skipped(env, board):
    other = create_user(env, roles={})
    env.portal.call(
        source_service.add_source, other, "greenhouse", "exampleco", COMPANY, 60
    )
    report = _pass(env, "--process", "due")
    assert report.skipped_users == 1
    assert report.planned == 0
    assert board.calls == 0
    assert _runs(env) == []


def test_career_module_off_runs_nothing(env, board, monkeypatch):
    _add_source(env)
    monkeypatch.setattr(settings, "career_enabled", False)
    report = _pass(env)
    assert report.reason == "career module off"
    assert board.calls == 0


def test_dry_run_plans_but_does_not_fetch(env, board):
    _add_source(env)
    report = _pass(env, "--process", "due", "--dry-run")
    assert report.planned == 1
    assert board.calls == 0
    assert _runs(env) == []


# --- 16. leases -----------------------------------------------------------------


def test_claiming_twice_gives_one_claim(env, board):
    source = _add_source(env)
    board.jobs = [gh_job(1)]
    admin = _module_user(_admin_id(env), admin=True)

    async def both():
        return await asyncio.gather(
            source_service.run_source(admin, source.pkid),
            source_service.run_source(admin, source.pkid),
        )

    results = env.portal.call(both)
    assert sorted(outcome.value for outcome, _ in results) == [
        "not_claimed",
        "succeeded",
    ]
    assert board.calls == 1
    assert len(_runs(env)) == 1
    assert len(_opps(env)) == 1


def test_a_live_lease_is_not_due_and_an_expired_one_is(env, board):
    source = _add_source(env)
    board.jobs = [gh_job(1)]
    _patch_source(
        env,
        source.pkid,
        lease_token="other",
        lease_expires_at=_now() + timedelta(minutes=5),
    )
    assert env.portal.call(source_service.due_source_ids) == []
    _pass(env, "--process", "due")
    assert board.calls == 0

    _patch_source(env, source.pkid, lease_expires_at=_past())
    assert [s for _, s in env.portal.call(source_service.due_source_ids)] == [
        source.pkid
    ]
    report = _pass(env, "--process", "due")
    assert report.results["source_succeeded"] == 1
    row = _source(env)
    assert (row.lease_token, row.lease_expires_at) == (None, None)


def test_source_flag_runs_a_source_that_is_not_due(env, board):
    source = _add_source(env)
    board.jobs = [gh_job(1)]
    _patch_source(env, source.pkid, next_due_at=_now() + timedelta(days=1))
    assert _pass(env, "--process", "due").planned == 0
    assert board.calls == 0

    report = _pass(env, "--source", source.pkid)
    assert report.results["source_succeeded"] == 1
    assert board.calls == 1
    assert len(_opps(env)) == 1


def test_source_flag_does_not_override_a_live_lease(env, board):
    source = _add_source(env)
    _patch_source(
        env,
        source.pkid,
        lease_token="other",
        lease_expires_at=_now() + timedelta(minutes=5),
    )
    report = _pass(env, "--source", source.pkid)
    assert report.results["source_not_claimed"] == 1
    assert board.calls == 0
    assert _runs(env) == []
    assert _source(env).lease_token == "other"


def test_source_flag_does_not_run_a_disabled_source(env, board):
    source = _add_source(env)
    _patch_source(env, source.pkid, enabled=False)
    report = _pass(env, "--source", source.pkid)
    assert report.planned == 0
    assert board.calls == 0


# --- 17. isolation --------------------------------------------------------------


def test_another_user_cannot_touch_the_admins_source(env, board):
    source = _add_source(env)
    before = _source(env)
    other = _other_user_with_documents(env)
    token = _csrf(env, SOURCES)
    for action in ("enable", "disable", "run", "check", "delete", "bogus"):
        response = _act(env, source.pkid, action, token, headers=JSON)
        assert response.status_code == 404, action
    assert board.calls == 0
    page = env.get(SOURCES).text
    assert "exampleco" not in page
    assert COMPANY not in page
    assert _sources(env, other) == []

    after = _source(env)
    assert (after.enabled, after.status, after.next_due_at, after.user_id) == (
        before.enabled,
        before.status,
        before.next_due_at,
        before.user_id,
    )
    assert after.pkid == source.pkid
    assert _runs(env) == []


def test_two_users_following_the_same_board_are_independent(env, board):
    admin = _admin_id(env)
    _add_source(env)
    board.jobs = [gh_job(1), gh_job(2)]
    other = _other_user_with_documents(env)
    response = _follow(env)
    assert response.headers["location"] == f"{SOURCES}?msg=added"
    assert len(_sources(env, other)) == 1
    assert len(_sources(env, admin)) == 1

    report = _pass(env, "--process", "due")
    assert report.results["source_succeeded"] == 2
    assert board.calls == 2
    for uid in (admin, other):
        assert _titles(env, uid) == ["Engineering Lead 1", "Engineering Lead 2"]
        assert len(_runs(env, uid)) == 1
    assert {o.pkid for o in _opps(env, admin)}.isdisjoint(
        {o.pkid for o in _opps(env, other)}
    )

    # Removing one user's source leaves the other's alone.
    mine = _source(env, other)
    assert _act(env, mine.pkid, "delete").status_code == 303
    assert _sources(env, other) == []
    assert len(_sources(env, admin)) == 1


# --- 18. CSRF and access --------------------------------------------------------


def test_posts_without_csrf_are_403(env):
    source = _add_source(env)
    assert env.post(SOURCES, data=_form(""), headers=JSON).status_code == 403
    assert env.post(SOURCES, data={}, headers=JSON).status_code == 403
    for action in ("enable", "disable", "run", "check", "delete"):
        response = env.post(
            f"{SOURCES}/{source.pkid}/{action}", headers=JSON, follow_redirects=False
        )
        assert response.status_code == 403, action
    assert len(_sources(env)) == 1
    assert _source(env).enabled is True


def test_without_the_career_role_everything_is_404(env, board):
    source = _add_source(env)
    nobody = create_user(env, roles={})
    login_as(env, nobody)
    assert env.get(SOURCES, headers=JSON).status_code == 404
    assert env.post(SOURCES, data=_form("x"), headers=JSON).status_code == 404
    for action in ("enable", "disable", "run", "check", "delete"):
        response = env.post(
            f"{SOURCES}/{source.pkid}/{action}",
            data={"csrf_token": "x"},
            headers=JSON,
            follow_redirects=False,
        )
        assert response.status_code == 404, action
    assert board.calls == 0
    assert _sources(env, nobody) == []
    assert len(_sources(env)) == 1
