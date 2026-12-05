# -*- coding: utf-8 -*-
"""
The career metrics page (spec section 16, AC-34): the pure helpers, the
funnel, conversion, timings, sources and AI usage, windows, per-user
isolation and access.

Synthetic data only. States the routes can't reach quickly (assessment
priority, posted dates, first_seen_at in the past, usage and run rows) are
written straight to the database.
"""

# ruff: noqa: F401, F811
# Fixtures are imported so pytest finds them by name; F811 is that use.

import uuid
from collections import Counter
from datetime import timedelta

import pytest
from sqlalchemy import insert, update

from src.db_tables import (
    CareerApplications,
    CareerAssessments,
    CareerJobSnapshots,
    CareerOpportunities,
    CareerPolicyVersions,
    CareerProfileVersions,
    CareerSearchRuns,
    CareerUsageLedger,
)
from src.functions.career import metrics_service
from src.functions.career.metrics_service import Rate, spread
from src.functions.encrypt import encrypt_text
from src.resources import db_ops
from tests.helpers import create_user, login_as
from tests.test_career_applications import (
    TODAY,
    _app,
    _event,
    _opp,
    _record_ok,
    _stage,
    career_on,
)
from tests.test_career_qualification import (
    JSON,
    _admin_id,
    _now,
    _rows,
    approved,
    client_,
)
from tests.test_career_sources import (
    COMPANY,
    _add_source,
    _pass,
    _paste,
    _patch_source,
    _runs,
    board,
    env,
    gh_job,
    rater,
    search_on,
)

PAGE = "/career/metrics"


# --- helpers ---------------------------------------------------------------------


def _compute(client, user_id=None, days=90):
    return client.portal.call(
        metrics_service.compute, user_id or _admin_id(client), days
    )


def _funnel(m):
    return {key: count for key, _, count in m.funnel}


def _patch_opp(client, opp, **values):
    client.portal.call(
        db_ops.execute_one,
        update(CareerOpportunities)
        .where(CareerOpportunities.pkid == opp)
        .values(**values),
    )


def _patch_app(client, app_id, **values):
    client.portal.call(
        db_ops.execute_one,
        update(CareerApplications)
        .where(CareerApplications.pkid == app_id)
        .values(**values),
    )


def _assess(client, opp, priority, created=None):
    """An assessment row with a chosen priority and creation time."""
    (snapshot,) = [
        s for s in _rows(client, CareerJobSnapshots) if s.opportunity_id == opp
    ][:1]
    profile = _rows(client, CareerProfileVersions)[0]
    policy = _rows(client, CareerPolicyVersions)[0]
    values = {
        "pkid": str(uuid.uuid4()),
        "user_id": _admin_id(client),
        "opportunity_id": opp,
        "snapshot_id": snapshot.pkid,
        "profile_version_id": profile.pkid,
        "policy_version_id": policy.pkid,
        "evaluation_key": uuid.uuid4().hex,
        "provider": "test",
        "model": "test-model",
        "prompt_version": "1",
        "prompt_hash": "0" * 64,
        "output_schema_version": "1",
        "formula_version": "1",
        "encrypted_result": encrypt_text("{}"),
        "fit_coverage": 0,
        "eligibility": "eligible",
        "encrypted_eligibility_reasons": encrypt_text("[]"),
        "priority": priority,
    }
    if created is not None:
        values["date_created"] = created
    client.portal.call(db_ops.execute_one, insert(CareerAssessments).values(**values))


def _usage(client, user_id, status, reserved, actual=None, at=None, op="qualification"):
    client.portal.call(
        db_ops.execute_one,
        insert(CareerUsageLedger).values(
            pkid=str(uuid.uuid4()),
            user_id=user_id,
            operation=op,
            model="test-model",
            reserved_micros=reserved,
            actual_micros=actual,
            status=status,
            reserved_at=at or _now(),
        ),
    )


def _ago(days):
    return _now() - timedelta(days=days)


# --- pure helpers ----------------------------------------------------------------


def test_rate_zero_denominator_is_none_not_zero():
    assert Rate(0, 0).percent is None
    assert Rate(3, 4).percent == 75.0
    assert Rate(0, 5).percent == 0.0


def _days(*values):
    base = _now()
    return [(base, base + timedelta(days=v)) for v in values]


def test_spread_odd_median():
    s = spread(_days(5, 1, 3))
    assert (s.count, s.median_days) == (3, 3.0)


def test_spread_even_median_is_mean_of_middle_two():
    s = spread(_days(4, 1, 2, 10))
    assert s.median_days == 3.0


def test_spread_p90_nearest_rank():
    s = spread(_days(*range(1, 11)))
    assert s.p90_days == 9.0  # sorted[ceil(0.9 * 10) - 1]
    one = spread(_days(7))
    assert (one.count, one.median_days, one.p90_days) == (1, 7.0, 7.0)


def test_spread_counts_missing_and_dropped_apart():
    base = _now()
    s = spread(
        [
            (None, base),
            (base, None),
            (None, None),
            (base, base - timedelta(days=1)),
            (base, base + timedelta(days=2)),
        ]
    )
    assert (s.count, s.missing, s.dropped) == (1, 3, 1)
    assert s.median_days == 2.0


def test_spread_empty():
    s = spread([])
    assert (s.count, s.median_days, s.p90_days, s.missing, s.dropped) == (
        0,
        None,
        None,
        0,
        0,
    )


def test_percentile_helper():
    assert metrics_service._median([1.0, 2.0, 3.0, 4.0]) == 2.5
    assert metrics_service._median([1.0, 2.0, 3.0]) == 2.0
    assert metrics_service._percentile([1.0, 2.0, 3.0, 4.0], 0.9) == 4.0
    assert metrics_service._percentile([5.0], 0.9) == 5.0


# --- empty user and the page -----------------------------------------------------


def test_empty_user_page(client_):
    response = client_.get(PAGE)
    assert response.status_code == 200
    assert response.text.count("unavailable") == 4
    assert "No AI calls in this window" in response.text
    m = _compute(client_)
    assert all(count == 0 for count in _funnel(m).values())
    assert (m.applications, m.applied_jobs, m.usage_micros) == (0, 0, 0)
    assert m.response_rate.percent is None
    assert m.sources == []


def test_sidebar_has_a_metrics_link(client_):
    assert 'href="/career/metrics"' in client_.get(PAGE).text


@pytest.mark.parametrize("query", ["?days=abc", "?days=7", "?days=-5", ""])
def test_unknown_days_uses_the_default_window(client_, query):
    response = client_.get(PAGE + query)
    assert response.status_code == 200
    assert '<option value="90" selected>' in response.text
    assert response.text.count(" selected") == 1


def test_known_days_is_selected(client_):
    text = client_.get(PAGE + "?days=30").text
    assert '<option value="30" selected>' in text


def test_unknown_days_in_compute_falls_back_to_90(client_):
    assert _compute(client_, days=7).days == 90


def test_user_without_career_role_gets_404(client_):
    plain = create_user(client_, roles={})
    login_as(client_, plain, roles={})
    assert client_.get(PAGE, headers=JSON).status_code == 404


def test_module_off_gets_404(client_, monkeypatch):
    from src.settings import settings

    monkeypatch.setattr(settings, "career_enabled", False)
    assert client_.get(PAGE, headers=JSON).status_code == 404


# --- funnel and conversion -------------------------------------------------------


def test_two_attempts_count_the_job_once_in_the_funnel(client_):
    opp = _opp(client_)
    first = _record_ok(client_, opp)
    # A second attempt needs the first one closed.
    assert _stage(client_, first, "withdrawn", 1).status_code == 303
    _record_ok(client_, opp, another_attempt="on", attempt_reason="Reposted")
    m = _compute(client_)
    funnel = _funnel(m)
    assert funnel["discovered"] == 1
    assert funnel["applied"] == 1
    assert funnel["shortlisted"] == 1  # a submitted application counts
    assert m.applications == 2
    assert m.applied_jobs == 1
    assert m.response_rate.denominator == 2
    assert m.interview_rate.denominator == 2
    assert m.awaiting == 1


def test_rejected_after_interviewing_counts_in_both(client_):
    opp = _opp(client_)
    app_id = _record_ok(client_, opp)
    assert _stage(client_, app_id, "interviewing", 1).status_code == 303
    assert _stage(client_, app_id, "rejected", 2).status_code == 303
    m = _compute(client_)
    funnel = _funnel(m)
    assert funnel["responded"] == funnel["interview"] == 1
    assert funnel["offer"] == 0
    assert m.rejected == 1
    assert m.interview_rate.percent == 100.0
    assert m.response_rate.percent == 100.0
    assert m.awaiting == 0


def test_no_response_is_not_a_response(client_):
    opp = _opp(client_)
    app_id = _record_ok(client_, opp)
    assert _stage(client_, app_id, "no_response", 1).status_code == 303
    m = _compute(client_)
    assert _funnel(m)["responded"] == 0
    assert m.response_rate == Rate(0, 1)
    assert m.no_response == 1
    assert m.awaiting == 0
    assert m.rejected == 0


def test_submitted_is_awaiting(client_):
    _record_ok(client_, _opp(client_))
    m = _compute(client_)
    assert (m.awaiting, m.no_response, m.rejected) == (1, 0, 0)
    assert m.response_rate == Rate(0, 1)


def test_offer_stage_counts_through_the_funnel(client_):
    app_id = _record_ok(client_, _opp(client_))
    _stage(client_, app_id, "offer", 1)
    funnel = _funnel(_compute(client_))
    assert funnel["responded"] == funnel["interview"] == funnel["offer"] == 1


def test_interview_event_counts_without_a_stage_change(client_):
    app_id = _record_ok(client_, _opp(client_))
    response = _event(
        client_,
        app_id,
        kind="interview",
        event_on=TODAY.isoformat(),
        summary="Synthetic interview",
    )
    assert response.status_code == 303
    assert _app(client_, app_id).stage == "submitted"
    m = _compute(client_)
    assert _funnel(m)["interview"] == 1
    assert _funnel(m)["responded"] == 1
    assert m.interview_rate == Rate(1, 1)


def test_referral_rate_uses_only_referral_attempts(client_):
    direct = _record_ok(client_, _opp(client_, "Direct Role"), channel="direct")
    referral = _record_ok(client_, _opp(client_, "Referral Role"), channel="referral")
    _stage(client_, direct, "interviewing", 1)
    m = _compute(client_)
    assert m.referral_interview_rate == Rate(0, 1)
    assert m.interview_rate == Rate(1, 2)
    _stage(client_, referral, "interviewing", 1)
    assert _compute(client_).referral_interview_rate == Rate(1, 1)


def test_shortlisted_review_state_counts_without_an_application(client_):
    opp = _opp(client_)
    _patch_opp(client_, opp, review_state="shortlisted")
    funnel = _funnel(_compute(client_))
    assert funnel["shortlisted"] == 1
    assert funnel["applied"] == 0


def test_assessed_and_high_use_the_latest_assessment(approved):
    client_ = approved
    older_high = _opp(client_, "Went Down")
    newer_high = _opp(client_, "Went Up")
    medium = _opp(client_, "Stayed Medium")
    _assess(client_, older_high, "high", _ago(5))
    _assess(client_, older_high, "low", _ago(1))
    _assess(client_, newer_high, "low", _ago(5))
    _assess(client_, newer_high, "high_investigate", _ago(1))
    _assess(client_, medium, "medium", _ago(1))
    funnel = _funnel(_compute(client_))
    assert funnel["discovered"] == 3
    assert funnel["assessed"] == 3
    assert funnel["high"] == 1


# --- window ----------------------------------------------------------------------


def test_job_first_seen_long_ago_follows_the_window(client_):
    opp = _opp(client_)
    _patch_opp(client_, opp, first_seen_at=_ago(200))
    assert _funnel(_compute(client_, days=0))["discovered"] == 1
    assert _funnel(_compute(client_, days=365))["discovered"] == 1
    assert _funnel(_compute(client_, days=90))["discovered"] == 0


def test_old_application_follows_the_window(client_):
    app_id = _record_ok(client_, _opp(client_))
    _patch_app(client_, app_id, submitted_at=_ago(200))
    assert _compute(client_, days=90).applications == 0
    assert _compute(client_, days=90).response_rate.percent is None
    assert _compute(client_, days=365).applications == 1
    assert _compute(client_, days=0).applications == 1
    # The funnel is by first seen, so the job is still in it.
    assert _funnel(_compute(client_, days=90))["applied"] == 1


# --- timings ---------------------------------------------------------------------


def test_discovery_to_application_uses_the_first_attempt_only(client_):
    opp = _opp(client_)
    first = _record_ok(client_, opp)
    assert _stage(client_, first, "withdrawn", 1).status_code == 303
    second = _record_ok(client_, opp, another_attempt="on", attempt_reason="Reposted")
    _patch_opp(client_, opp, first_seen_at=_ago(10))
    _patch_app(client_, first, submitted_at=_ago(4))
    _patch_app(client_, second, submitted_at=_ago(2))
    s = _compute(client_).discovery_to_application
    assert s.count == 1
    assert s.median_days == pytest.approx(6.0, abs=0.01)


def test_posting_to_discovery_and_coverage(client_):
    now = _now()
    good = _opp(client_, "Posting Date")
    user_date = _opp(client_, "User Date")
    future = _opp(client_, "Future Date")
    none = _opp(client_, "No Date")
    _patch_opp(
        client_,
        good,
        first_seen_at=now,
        posted_at=now - timedelta(days=3),
        posted_date_source="posting",
    )
    _patch_opp(
        client_,
        user_date,
        first_seen_at=now,
        posted_at=now - timedelta(days=5),
        posted_date_source="user",
    )
    _patch_opp(
        client_,
        future,
        first_seen_at=now,
        posted_at=now + timedelta(days=2),
        posted_date_source="posting",
    )
    m = _compute(client_)
    assert none
    assert m.posting_to_discovery.count == 1
    assert m.posting_to_discovery.dropped == 1
    assert m.posting_to_discovery.median_days == pytest.approx(3.0, abs=0.01)
    assert m.posted_date_coverage == Rate(2, 4)


# --- sources ---------------------------------------------------------------------


def test_feed_source_row_and_run_totals(env, board):
    _add_source(env)
    board.jobs = [gh_job(1), gh_job(2)]
    _pass(env, "--process", "due")
    m = _compute(env)
    (row,) = m.sources
    assert COMPANY in row.label
    assert row.provider == "greenhouse"
    assert (row.first_source, row.listed) == (2, 2)
    assert row.runs == Counter({"succeeded": 1})
    assert (row.fetched, row.new) == (2, 2)
    assert row.enabled is True
    assert row.stale is False
    assert row.last_success_at is not None
    assert COMPANY in env.get(PAGE).text


def test_run_counts_are_summed_and_a_bad_value_counts_as_zero(env):
    source = _add_source(env)
    for outcome, counts in [
        ("succeeded", {"fetched": 5, "new": 2, "deferred": 1}),
        ("partial", {"fetched": 3, "parse_errors": 1, "new": "x"}),
        ("failed", {}),
    ]:
        env.portal.call(
            db_ops.execute_one,
            insert(CareerSearchRuns).values(
                pkid=str(uuid.uuid4()),
                user_id=source.user_id,
                source_id=source.pkid,
                trigger="manual",
                started_at=_ago(1),
                ended_at=_ago(1) + timedelta(seconds=3),
                outcome=outcome,
                counts_json=counts,
            ),
        )
    (row,) = _compute(env).sources
    assert row.runs == Counter({"succeeded": 1, "partial": 1, "failed": 1})
    assert (row.fetched, row.new, row.parse_errors, row.deferred) == (8, 2, 1, 1)


def test_hand_pasted_job_lands_in_the_pasted_row(env, board):
    _add_source(env)
    board.jobs = [gh_job(1)]
    _pass(env, "--process", "due")
    _opp(env, "Pasted By Hand")
    rows = {r.label: r for r in _compute(env).sources}
    pasted = rows["Pasted by hand or a removed source"]
    assert (pasted.first_source, pasted.listed) == (1, 1)
    assert pasted.provider is None
    assert pasted.stale is False
    feed = next(r for r in rows.values() if r.provider)
    assert feed.first_source == 1
    assert "Pasted by hand or a removed source" in env.get(PAGE).text


def test_stale_source(env):
    source = _add_source(env)
    fresh = _compute(env).sources[0]
    assert fresh.stale is False  # never succeeded, but only just added
    _patch_source(
        env, source.pkid, last_success_at=_ago(1), date_created=_ago(30), enabled=True
    )
    assert _compute(env).sources[0].stale is True
    assert "stale" in env.get(PAGE).text
    _patch_source(env, source.pkid, last_success_at=_now())
    assert _compute(env).sources[0].stale is False
    _patch_source(env, source.pkid, last_success_at=_ago(1), enabled=False)
    assert _compute(env).sources[0].stale is False


# --- usage -----------------------------------------------------------------------


def test_usage_counts_cost_by_status_and_window(client_):
    uid = _admin_id(client_)
    _usage(client_, uid, "settled", reserved=900, actual=500)
    _usage(client_, uid, "reserved", reserved=200)
    _usage(client_, uid, "uncertain", reserved=300)
    _usage(client_, uid, "released", reserved=9999)
    _usage(client_, uid, "settled", reserved=7000, actual=7000, at=_ago(200))
    m = _compute(client_, days=90)
    (row,) = m.usage
    assert (row.operation, row.model) == ("qualification", "test-model")
    assert (row.calls, row.micros) == (3, 1000)
    assert m.usage_micros == 1000
    assert "0.0010" in client_.get(PAGE).text
    assert _compute(client_, days=0).usage_micros == 8000


# --- isolation -------------------------------------------------------------------


def test_another_users_data_never_appears(client_):
    admin = _admin_id(client_)
    app_id = _record_ok(client_, _opp(client_, "Mine"))
    _stage(client_, app_id, "interviewing", 1)
    _usage(client_, admin, "settled", reserved=100, actual=100)

    other = create_user(client_, roles={"career": True})
    login_as(client_, other, roles={"career": True})
    theirs = _record_ok(client_, _opp(client_, "Theirs One"), channel="referral")
    _record_ok(client_, _opp(client_, "Theirs Two"))
    _stage(client_, theirs, "offer", 1)
    _usage(client_, other, "settled", reserved=5000, actual=5000)

    mine = _compute(client_, admin)
    assert _funnel(mine)["discovered"] == 1
    assert (mine.applications, mine.applied_jobs) == (1, 1)
    assert _funnel(mine)["offer"] == 0
    assert mine.referral_interview_rate == Rate(0, 0)
    assert mine.usage_micros == 100

    theirs_m = _compute(client_, other)
    assert _funnel(theirs_m)["discovered"] == 2
    assert theirs_m.applications == 2
    assert theirs_m.usage_micros == 5000


def test_a_user_with_nothing_sees_zeros(client_):
    _record_ok(client_, _opp(client_, "Admin Only"))
    _usage(client_, _admin_id(client_), "settled", reserved=100, actual=100)
    other = create_user(client_, roles={"career": True})
    login_as(client_, other, roles={"career": True})
    response = client_.get(PAGE)
    assert response.status_code == 200
    assert response.text.count("unavailable") == 4
    assert "No AI calls in this window" in response.text
    assert "No jobs or sources yet" in response.text
    m = _compute(client_, other)
    assert all(count == 0 for count in _funnel(m).values())
