# -*- coding: utf-8 -*-
"""
Career job feeds, part two: the Lever and Ashby adapters (pure), and closure
detection ("may have closed") through the worker against a mocked board,
including adoption of hand-pasted jobs, deleting a feed, and isolation.

Synthetic data only (employer "Example Co (fictional)", board "exampleco").
"""

# ruff: noqa: F401, F811

from datetime import datetime, timedelta

import pytest
from sqlalchemy import update

from src.db_tables import CareerApplications, CareerOpportunitySources
from src.functions.career.providers import ADAPTERS, FeedJob, ParsedFeed
from src.resources import db_ops
from tests.helpers import login_as

# Fixtures are imported so pytest finds them; F811 is the by-name use below.
from tests.test_career_applications import _record_ok
from tests.test_career_qualification import (
    _admin_id,
    _now,
    _other_user_with_documents,
    _rows,
    approved,
    career_on,
    client_,
    user,
)
from tests.test_career_sources import (
    COMPANY,
    SOURCES,
    Board,
    _act,
    _add_source,
    _due_now,
    _follow,
    _opps,
    _pass,
    _paste,
    _runs,
    _source,
    _sources,
    board,
    env,
    gh_job,
    rater,
    search_on,
)

LEVER = ADAPTERS["lever"]
LEVER_EU = ADAPTERS["lever_eu"]
ASHBY = ADAPTERS["ashby"]


# --- Lever adapter (pure) -------------------------------------------------------


def _lever(n=1, **over):
    return {
        "id": f"AbC-{n}",
        "text": f"Engineering Lead {n}",
        "hostedUrl": f"https://jobs.lever.co/exampleco/abc-{n}",
        "categories": {"location": "Remote - Ireland"},
        "description": "<p>Intro paragraph.</p>",
        "lists": [{"text": "What you will do", "content": "<li>Lead the team</li>"}],
        "additional": "<p>Closing words.</p>",
        "createdAt": 1700000000000,
        "workplaceType": "remote",
    } | over


def test_lever_parse_builds_paragraphs_from_every_part():
    feed = LEVER.parse([_lever()])
    assert isinstance(feed, ParsedFeed)
    assert feed.complete is True
    assert feed.parse_errors == 0
    (job,) = feed.jobs
    text = " | ".join(job.paragraphs)
    for piece in ("Intro paragraph.", "What you will do", "Lead the team"):
        assert piece in text
    assert "Closing words." in text
    assert text.index("Intro paragraph.") < text.index("What you will do")
    assert text.index("Lead the team") < text.index("Closing words.")
    assert job.external_id == "AbC-1"
    assert job.title == "Engineering Lead 1"
    assert job.url == "https://jobs.lever.co/exampleco/abc-1"
    assert job.location == "Remote - Ireland"


def test_lever_posted_at_is_never_taken_from_created_at():
    (job,) = LEVER.parse([_lever(createdAt=1700000000000)]).jobs
    assert job.posted_at is None


@pytest.mark.parametrize(
    "value,expected",
    [
        ("remote", "remote"),
        ("hybrid", "hybrid"),
        ("onsite", "onsite"),
        ("on-site", "onsite"),
        ("Remote", "remote"),
        ("somewhere", "unknown"),
        (None, "unknown"),
    ],
)
def test_lever_workplace_type(value, expected):
    (job,) = LEVER.parse([_lever(workplaceType=value)]).jobs
    assert job.work_mode == expected


def test_lever_missing_workplace_type_is_unknown():
    raw = _lever()
    del raw["workplaceType"]
    (job,) = LEVER.parse([raw]).jobs
    assert job.work_mode == "unknown"


def test_lever_bad_records_are_counted_and_the_rest_kept():
    feed = LEVER.parse([_lever(1), {"text": "no id"}, {"id": "x"}, _lever(2)])
    assert [j.external_id for j in feed.jobs] == ["AbC-1", "AbC-2"]
    assert feed.parse_errors == 2
    assert feed.complete is True


@pytest.mark.parametrize("data", [{"jobs": []}, None, "nope"])
def test_lever_is_complete_only_for_a_list(data):
    feed = LEVER.parse(data)
    assert (feed.complete, feed.jobs) == (False, [])


def test_lever_empty_list_is_a_complete_empty_board():
    feed = LEVER.parse([])
    assert (feed.complete, feed.jobs, feed.parse_errors) == (True, [], 0)


def test_lever_feed_urls_and_hosts():
    assert (
        LEVER.feed_url("exampleco")
        == "https://api.lever.co/v0/postings/exampleco?mode=json"
    )
    assert (
        LEVER_EU.feed_url("exampleco")
        == "https://api.eu.lever.co/v0/postings/exampleco?mode=json"
    )
    assert LEVER.allowed_hosts == frozenset({"api.lever.co"})
    assert LEVER_EU.allowed_hosts == frozenset({"api.eu.lever.co"})
    assert LEVER.provider == "lever"
    assert LEVER_EU.provider == "lever_eu"


@pytest.mark.parametrize("adapter", [LEVER, LEVER_EU, ASHBY])
def test_invalid_key_cannot_make_a_feed_url(adapter):
    for key in ("", "../x", "a/b", "-x"):
        with pytest.raises(ValueError):
            adapter.feed_url(key)


@pytest.mark.parametrize("adapter", [LEVER, LEVER_EU])
def test_lever_identity_is_shared_by_both_hosts(adapter):
    job = LEVER.parse([_lever(1)]).jobs[0]
    assert adapter.identity("ExampleCo", job) == "provider:lever:exampleco:abc-1"


# --- Ashby adapter (pure) -------------------------------------------------------


def _ashby(n=1, **over):
    return {
        "id": f"Ab-{n}",
        "title": f"Platform Lead {n}",
        "jobUrl": f"https://jobs.ashbyhq.com/exampleco/ab-{n}",
        "location": "Dublin",
        "isListed": True,
        "isRemote": False,
        "workplaceType": "Hybrid",
        "publishedAt": "2026-11-20T09:30:00.000+00:00",
        "descriptionHtml": "<p>First para.</p><p>Second para.</p>",
    } | over


def test_ashby_parse_basic():
    feed = ASHBY.parse({"jobs": [_ashby()]})
    assert feed.complete is True
    assert feed.parse_errors == 0
    (job,) = feed.jobs
    assert job.external_id == "Ab-1"
    assert job.title == "Platform Lead 1"
    assert job.url == "https://jobs.ashbyhq.com/exampleco/ab-1"
    assert job.location == "Dublin"
    assert job.work_mode == "hybrid"
    text = " | ".join(job.paragraphs)
    assert "First para." in text
    assert "Second para." in text


def test_ashby_unlisted_jobs_are_skipped_without_an_error():
    feed = ASHBY.parse({"jobs": [_ashby(1), _ashby(2, isListed=False)]})
    assert [j.external_id for j in feed.jobs] == ["Ab-1"]
    assert feed.parse_errors == 0
    assert feed.complete is True


def test_ashby_published_at_is_naive_utc():
    (job,) = ASHBY.parse(
        {"jobs": [_ashby(publishedAt="2026-11-20T11:30:00+02:00")]}
    ).jobs
    assert job.posted_at == datetime(2026, 11, 20, 9, 30)
    assert job.posted_at.tzinfo is None
    (z,) = ASHBY.parse({"jobs": [_ashby(publishedAt="2026-11-20T09:30:00Z")]}).jobs
    assert z.posted_at == datetime(2026, 11, 20, 9, 30)


def test_ashby_missing_or_bad_published_at_is_none():
    assert ASHBY.parse({"jobs": [_ashby(publishedAt=None)]}).jobs[0].posted_at is None
    assert ASHBY.parse({"jobs": [_ashby(publishedAt="soon")]}).jobs[0].posted_at is None


def test_ashby_remote_flag_only_fills_in_an_unknown_mode():
    (a,) = ASHBY.parse({"jobs": [_ashby(workplaceType=None, isRemote=True)]}).jobs
    assert a.work_mode == "remote"
    (b,) = ASHBY.parse({"jobs": [_ashby(workplaceType="OnSite", isRemote=True)]}).jobs
    assert b.work_mode == "onsite"
    (c,) = ASHBY.parse({"jobs": [_ashby(workplaceType=None, isRemote=False)]}).jobs
    assert c.work_mode == "unknown"


def test_ashby_bad_records_are_counted_and_the_rest_kept():
    feed = ASHBY.parse({"jobs": [_ashby(1), {"title": "no id"}, _ashby(2)]})
    assert [j.external_id for j in feed.jobs] == ["Ab-1", "Ab-2"]
    assert feed.parse_errors == 1


@pytest.mark.parametrize("data", [{"jobs": "x"}, {}, [], None, {"other": []}])
def test_ashby_incomplete_unless_jobs_is_a_list(data):
    feed = ASHBY.parse(data)
    assert (feed.complete, feed.jobs) == (False, [])


def test_ashby_identity_and_feed_url():
    job = ASHBY.parse({"jobs": [_ashby(1)]}).jobs[0]
    assert ASHBY.identity("ExampleCo", job) == "provider:ashby:exampleco:ab-1"
    url = ASHBY.feed_url("exampleco")
    assert url.startswith("https://api.ashbyhq.com/posting-api/job-board/exampleco")
    assert "includeCompensation=true" in url
    assert ASHBY.allowed_hosts == frozenset({"api.ashbyhq.com"})


@pytest.mark.parametrize("adapter", [LEVER, LEVER_EU, ASHBY])
def test_site_board_keys(adapter):
    for key in ("example.co", "Example-Co_1", "a", "a" * 100):
        assert adapter.valid_board_key(key) is True, key
    for key in ("", "-x", "a/b", "a" * 101, ".x", "x y", "a?b"):
        assert adapter.valid_board_key(key) is False, key


def test_feed_job_work_mode_defaults_to_unknown():
    job = FeedJob("1", "T", None, None, None, None, ())
    assert job.work_mode == "unknown"


# --- helpers for the closure tests ---------------------------------------------


def _link_rows(client, user_id=None):
    return _rows(client, CareerOpportunitySources, user_id)


def _opp_rows(client, opp_id):
    return [r for r in _link_rows(client) if r.opportunity_id == opp_id]


def _state(client, title, user_id=None):
    (opp,) = [o for o in _opps(client, user_id) if o.title == title]
    return opp.availability_state


def _opp_by_title(client, title, user_id=None):
    (opp,) = [o for o in _opps(client, user_id) if o.title == title]
    return opp


def _age(client):
    """Moves every identity row's last_seen_at two hours back (the interval
    gate: at least one interval since the job was last listed)."""
    client.portal.call(
        db_ops.execute_one,
        update(CareerOpportunitySources).values(
            last_seen_at=_now() - timedelta(hours=2)
        ),
    )


def _run(client, source):
    _due_now(client, source.pkid)
    return _pass(client, "--process", "due")


def _last_run(client, user_id=None):
    return sorted(_runs(client, user_id), key=lambda r: r.started_at)[-1]


E1 = "Engineering Lead 1"
E2 = "Engineering Lead 2"


# --- closure detection ----------------------------------------------------------


def test_listed_job_resets_every_one_of_its_identity_rows(env, board):
    _add_source(env)
    board.jobs = [gh_job(1)]
    _pass(env, "--process", "due")
    opp = _opp_by_title(env, E1)
    rows = _opp_rows(env, opp.pkid)
    assert len(rows) >= 2  # provider ID and URL
    # Make them look missed, then list the job again.
    env.portal.call(
        db_ops.execute_one,
        update(CareerOpportunitySources).values(consecutive_misses=3),
    )
    _run(env, _source(env))
    assert all(r.consecutive_misses == 0 for r in _opp_rows(env, opp.pkid))
    assert _state(env, E1) == "open"


def test_dropped_job_needs_two_misses_and_an_interval(env, board):
    source = _add_source(env)
    board.jobs = [gh_job(1), gh_job(2)]
    _pass(env, "--process", "due")
    assert _state(env, E1) == "open"
    opp = _opp_by_title(env, E1)

    board.jobs = [gh_job(2)]
    _run(env, source)
    assert {r.consecutive_misses for r in _opp_rows(env, opp.pkid)} == {1}
    assert _state(env, E1) == "open"

    _run(env, source)  # back to back: the interval has not passed
    assert {r.consecutive_misses for r in _opp_rows(env, opp.pkid)} == {2}
    assert _state(env, E1) == "open"
    assert _state(env, E2) == "open"

    _age(env)
    _run(env, source)
    assert _state(env, E1) == "possibly_closed"
    assert _state(env, E2) == "open"
    assert _last_run(env).counts_json["possibly_closed"] == 1
    assert _last_run(env).complete_snapshot is True


def test_possibly_closed_job_listed_again_is_open(env, board):
    source = _add_source(env)
    board.jobs = [gh_job(1), gh_job(2)]
    _pass(env, "--process", "due")
    opp = _opp_by_title(env, E1)
    board.jobs = [gh_job(2)]
    _run(env, source)
    _run(env, source)
    _age(env)
    _run(env, source)
    assert _state(env, E1) == "possibly_closed"

    board.jobs = [gh_job(1), gh_job(2)]
    _run(env, source)
    assert _state(env, E1) == "open"
    assert all(r.consecutive_misses == 0 for r in _opp_rows(env, opp.pkid))
    assert _last_run(env).counts_json["confirmed_open"] >= 1


def test_failed_run_changes_no_misses_and_no_state(env, board):
    source = _add_source(env)
    board.jobs = [gh_job(1)]
    _pass(env, "--process", "due")
    _age(env)
    before = {r.pkid: r.consecutive_misses for r in _link_rows(env)}
    board.jobs = []
    board.status = 500
    _run(env, source)
    assert _last_run(env).outcome == "failed"
    assert {r.pkid: r.consecutive_misses for r in _link_rows(env)} == before
    assert _state(env, E1) == "open"


def test_partial_run_changes_no_misses_and_no_state(env, board):
    source = _add_source(env)
    board.jobs = [gh_job(1)]
    _pass(env, "--process", "due")
    _age(env)
    board.jobs = [{"title": "broken"}]
    for _ in range(3):
        _run(env, source)
        assert _last_run(env).outcome == "partial"
    assert all(r.consecutive_misses == 0 for r in _link_rows(env))
    assert _state(env, E1) == "open"


def _close(env, board, source):
    """Drops job 1 from the feed until it is possibly closed."""
    board.jobs = [gh_job(2)]
    _run(env, source)
    _run(env, source)
    _age(env)
    _run(env, source)
    assert _state(env, E1) == "possibly_closed"


def test_an_application_is_untouched_when_its_job_may_have_closed(env, board):
    source = _add_source(env)
    board.jobs = [gh_job(1), gh_job(2)]
    _pass(env, "--process", "due")
    opp = _opp_by_title(env, E1)
    _record_ok(env, opp.pkid)
    (before,) = _rows(env, CareerApplications)
    snapshot = {c.name: getattr(before, c.name) for c in before.__table__.columns}

    _close(env, board, source)
    (after,) = _rows(env, CareerApplications)
    assert {c.name: getattr(after, c.name) for c in after.__table__.columns} == snapshot


def test_hand_pasted_job_the_feed_never_listed_is_never_judged(env, board):
    source = _add_source(env)
    _paste(env, 4999999)
    board.jobs = [gh_job(2)]
    for _ in range(2):
        _run(env, source)
    _age(env)
    _run(env, source)
    (opp,) = [o for o in _opps(env) if o.title != E2]
    assert opp.availability_state == "unverified"
    rows = _opp_rows(env, opp.pkid)
    assert rows
    assert all(r.search_source_id is None and r.consecutive_misses == 0 for r in rows)


def test_feed_adopts_a_hand_pasted_job(env, board):
    source = _add_source(env)
    _paste(env, 4000001)
    (pasted,) = _opps(env)
    assert all(r.search_source_id is None for r in _opp_rows(env, pasted.pkid))

    board.jobs = [gh_job(1)]
    _pass(env, "--process", "due")
    (opp,) = _opps(env)
    assert opp.pkid == pasted.pkid
    rows = _opp_rows(env, opp.pkid)
    assert rows
    assert all(r.search_source_id == source.pkid for r in rows)
    assert all(r.consecutive_misses == 0 for r in rows)


def test_adopted_job_is_then_judged_like_any_feed_job(env, board):
    source = _add_source(env)
    _paste(env, 4000001)
    board.jobs = [gh_job(1)]
    _pass(env, "--process", "due")
    board.jobs = [gh_job(2)]
    _run(env, source)
    _run(env, source)
    _age(env)
    _run(env, source)
    assert _state(env, "Engineering Lead") == "possibly_closed"


def test_pages_show_that_a_job_may_have_closed(env, board):
    source = _add_source(env)
    board.jobs = [gh_job(1), gh_job(2)]
    _pass(env, "--process", "due")
    opp = _opp_by_title(env, E1)
    assert "may have closed" not in env.get("/career/opportunities").text
    _close(env, board, source)
    assert "may have closed" in env.get("/career/opportunities").text
    detail = env.get(f"/career/opportunities/{opp.pkid}")
    assert detail.status_code == 200
    assert "May have closed" in detail.text


def test_deleting_the_source_after_closure_unlinks_and_unverifies(env, board):
    source = _add_source(env)
    board.jobs = [gh_job(1), gh_job(2)]
    _pass(env, "--process", "due")
    _close(env, board, source)

    assert _act(env, source.pkid, "delete").status_code == 303
    assert _sources(env) == []
    assert len(_opps(env)) == 2
    assert _state(env, E1) == "unverified"
    assert _state(env, E2) == "unverified"
    rows = _link_rows(env)
    assert rows
    assert all(r.search_source_id is None and r.consecutive_misses == 0 for r in rows)


def test_two_users_following_one_board_are_judged_separately(env, board):
    admin = _admin_id(env)
    src_a = _add_source(env)
    board.jobs = [gh_job(1), gh_job(2)]
    other = _other_user_with_documents(env)
    src_b = _add_source(env)
    assert src_a.pkid != src_b.pkid
    _pass(env, "--process", "due")
    for uid in (admin, other):
        assert _state(env, E1, uid) == "open"

    board.jobs = [gh_job(2)]
    _age(env)
    _due_now(env, src_b.pkid)  # only B's feed runs (A's is not due for an hour)
    _pass(env, "--process", "due")
    _due_now(env, src_b.pkid)
    _pass(env, "--process", "due")

    assert len(_runs(env, other)) == 3
    assert len(_runs(env, admin)) == 1
    assert _state(env, E1, other) == "possibly_closed"
    assert _state(env, E1, admin) == "open"
    assert all(r.consecutive_misses == 0 for r in _link_rows(env, admin))
    assert any(r.consecutive_misses > 0 for r in _link_rows(env, other))


# --- the form -------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["greenhouse", "lever", "lever_eu", "ashby"])
def test_form_accepts_each_provider(env, provider):
    response = _follow(env, provider=provider)
    assert response.status_code == 303
    assert response.headers["location"] == f"{SOURCES}?msg=added"
    assert _source(env).provider == provider


@pytest.mark.parametrize("provider", ["lever", "lever_eu", "ashby"])
def test_form_accepts_a_key_with_a_dot(env, provider):
    response = _follow(env, provider=provider, board_key="example.co")
    assert response.status_code == 303
    assert response.headers["location"] == f"{SOURCES}?msg=added"
    assert _source(env).board_key == "example.co"


def test_greenhouse_still_refuses_a_dotted_key(env):
    response = _follow(env, provider="greenhouse", board_key="example.co")
    assert response.headers["location"] == f"{SOURCES}?msg=bad_key"
    assert _sources(env) == []


def test_form_rejects_other_providers(env):
    assert _follow(env, provider="workday").status_code == 200
    assert _sources(env) == []


@pytest.mark.parametrize(
    ("url", "adapter", "board_key"),
    [
        ("https://jobs.lever.co/ExampleCo/{id}", "lever", "ExampleCo"),
        ("https://jobs.eu.lever.co/exampleco/{id}/apply", "lever_eu", "exampleco"),
        ("https://jobs.ashbyhq.com/ExampleCo/{id}", "ashby", "ExampleCo"),
    ],
)
@pytest.mark.parametrize("case", [str.lower, str.upper])
def test_pasted_url_identity_matches_the_feed_in_any_case(
    url, adapter, board_key, case
):
    from src.functions.career.job_urls import provider_identity

    job_id = case("0f8e2c1a-1234-4abc-9def-0123456789ab")
    job = FeedJob(
        external_id=job_id, title="t", url=None, location=None,
        requisition_id=None, posted_at=None, paragraphs=(),
    )  # fmt: skip
    expected = ADAPTERS[adapter].identity(board_key, job)
    assert provider_identity(url.format(id=job_id)) == expected
