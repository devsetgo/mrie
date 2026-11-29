# -*- coding: utf-8 -*-
"""
Career application tracking (FR-07): recording, stages, timeline, lists,
dashboard follow-ups, per-user isolation and CSRF.

Synthetic data only. AI stays off; only the career module is switched on.
"""

import re
from datetime import date, timedelta

import pytest

from src.db_tables import CareerApplications, CareerEvents
from src.functions.career import application_service
from src.settings import settings
from tests.helpers import create_user, login_as
from tests.test_career_qualification import (
    JSON,
    LONG,
    _add,
    _admin_id,
    _csrf,
    _rows,
)

TODAY = date.today()
APP_PATH = re.compile(r"/career/applications/([0-9a-f-]{36})\?msg=recorded")


@pytest.fixture(autouse=True)
def career_on(monkeypatch):
    monkeypatch.setattr(settings, "career_enabled", True)


@pytest.fixture
def client(logged_in_client):
    return logged_in_client


# --- helpers ---------------------------------------------------------------------


def _resume(client, label="Synthetic v1", *, approve=True, text=None):
    token = _csrf(client, "/career/resumes")
    response = client.post(
        "/career/resumes",
        data={"csrf_token": token, "version_label": label},
        files={
            "resume_file": (
                "cv.txt",
                (text or f"Synthetic {label}").encode(),
                "text/plain",
            )
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text[:300]
    rid = re.search(r"/resumes/([0-9a-f-]{36})", response.headers["location"]).group(1)
    if approve:
        client.post(
            f"/career/resumes/{rid}/approve",
            data={"csrf_token": token},
            follow_redirects=False,
        )
    return rid


def _resume_action(client, rid, action):
    return client.post(
        f"/career/resumes/{rid}/{action}",
        data={"csrf_token": _csrf(client, "/career/resumes")},
        headers=JSON,
        follow_redirects=False,
    )


def _opp(client, title="Application Test Role"):
    return _add(client, title=title, text=LONG + title)


def _record(client, opp, token=None, **fields):
    data = {
        "csrf_token": token
        or _csrf(client, f"/career/applications/new?opportunity={opp}"),
        "resume_id": "",
        "submitted_on": TODAY.isoformat(),
        "channel": "direct",
        "follow_up_on": "",
    }
    data.update(fields)
    return client.post(
        f"/career/applications/new?opportunity={opp}",
        data=data,
        follow_redirects=False,
    )


def _record_ok(client, opp, **fields):
    response = _record(client, opp, **fields)
    assert response.status_code == 303, response.text[:400]
    return APP_PATH.fullmatch(response.headers["location"]).group(1)


def _apps(client, opp=None):
    rows = _rows(client, CareerApplications)
    return [r for r in rows if opp is None or r.opportunity_id == opp]


def _app(client, app_id):
    return next(r for r in _rows(client, CareerApplications) if r.pkid == app_id)


def _events(client, app_id):
    return [e for e in _rows(client, CareerEvents) if e.application_id == app_id]


def _stage(client, app_id, stage, revision, note=None, token=None, **kw):
    data = {
        "csrf_token": token or _csrf(client, f"/career/applications/{app_id}"),
        "stage": stage,
        "revision": str(revision),
    }
    if note is not None:
        data["note"] = note
    return client.post(
        f"/career/applications/{app_id}/stage",
        data=data,
        follow_redirects=False,
        **kw,
    )


def _event(client, app_id, token=None, **fields):
    data = {"csrf_token": token or _csrf(client, f"/career/applications/{app_id}")}
    data.update(fields)
    return client.post(
        f"/career/applications/{app_id}/events", data=data, follow_redirects=False
    )


def _msg(response):
    assert response.status_code == 303, response.text[:400]
    return response.headers["location"].split("msg=")[1]


def _page(client, app_id):
    response = client.get(f"/career/applications/{app_id}")
    assert response.status_code == 200
    return response.text


# --- recording -------------------------------------------------------------------


def test_new_page_offers_approved_resumes_only(client):
    opp = _opp(client)
    default = _resume(client, "Default Approved")
    client.post(
        f"/career/resumes/{default}/default",
        data={"csrf_token": _csrf(client, "/career/resumes")},
        follow_redirects=False,
    )
    _resume(client, "Other Approved")
    _resume(client, "Never Approved", approve=False)
    retired = _resume(client, "Retired One")
    _resume_action(client, retired, "retire")

    html = client.get(f"/career/applications/new?opportunity={opp}").text
    assert "Default Approved" in html
    assert "Other Approved" in html
    assert "No résumé recorded" in html
    assert "Never Approved" not in html
    assert "Retired One" not in html
    block = re.search(r'<select[^>]*name="resume_id".*?</select>', html, re.S).group(0)
    selected = re.search(
        r'<option[^>]*value="([^"]*)"[^>]*selected', block
    ) or re.search(r'<option[^>]*selected[^>]*value="([^"]*)"', block)
    assert selected
    assert selected.group(1) == default


def test_new_page_404_without_unknown_or_foreign_opportunity(client):
    opp = _opp(client)
    assert client.get("/career/applications/new", headers=JSON).status_code == 404
    made_up = "00000000-0000-4000-8000-000000000000"
    assert (
        client.get(
            f"/career/applications/new?opportunity={made_up}", headers=JSON
        ).status_code
        == 404
    )
    other = create_user(client, roles={"career": True})
    login_as(client, other, roles={"career": True})
    response = client.get(f"/career/applications/new?opportunity={opp}", headers=JSON)
    assert response.status_code == 404


def test_valid_post_records_application(client):
    opp = _opp(client)
    rid = _resume(client, "Label A")
    day = (TODAY - timedelta(days=3)).isoformat()
    app_id = _record_ok(
        client,
        opp,
        resume_id=rid,
        submitted_on=day,
        confirmation="CONF-SECRET-123",
        notes="Private synthetic note",
    )
    row = _app(client, app_id)
    assert row.stage == "submitted"
    assert row.submitted_at.date().isoformat() == day
    assert row.attempt_no == 1
    assert row.resume_id == rid
    assert row.revision == 1
    assert b"CONF-SECRET-123" not in row.encrypted_confirmation
    assert b"Private synthetic note" not in row.encrypted_notes
    events = _events(client, app_id)
    assert len(events) == 1
    assert events[0].event_type == "stage"
    assert events[0].application_id == app_id
    html = _page(client, app_id)
    assert "Submitted" in html
    assert "Label A" in html
    assert "CONF-SECRET-123" in html


def test_redirect_target_is_the_detail_page(client):
    opp = _opp(client)
    response = _record(client, opp)
    assert response.status_code == 303
    assert APP_PATH.fullmatch(response.headers["location"])


def test_empty_date_is_a_draft(client):
    opp = _opp(client)
    app_id = _record_ok(client, opp, submitted_on="")
    row = _app(client, app_id)
    assert row.stage == "draft"
    assert row.submitted_at is None
    assert "Not submitted yet" in _page(client, app_id)


def test_second_application_needs_another_attempt_and_reason(client):
    opp = _opp(client)
    _record_ok(client, opp)

    response = _record(client, opp)
    assert response.status_code == 200
    assert "already recorded an application" in response.text
    assert len(_apps(client, opp)) == 1

    response = _record(client, opp, another_attempt="on")
    assert response.status_code == 200
    assert "Say why" in response.text
    assert len(_apps(client, opp)) == 1

    app_id = _record_ok(
        client, opp, another_attempt="on", attempt_reason="Reposted with new scope"
    )
    assert _app(client, app_id).attempt_no == 2
    assert len(_apps(client, opp)) == 2


def test_resume_checks(client):
    opp = _opp(client)
    unapproved = _resume(client, "Not Approved", approve=False)
    retired = _resume(client, "Gets Retired")
    _resume_action(client, retired, "retire")

    other = create_user(client, roles={"career": True})
    admin_token_client_user = _admin_id(client)
    assert admin_token_client_user != other
    login_as(client, other, roles={"career": True})
    foreign = _resume(client, "Foreign Approved")
    # back to the admin
    client.cookies.clear()
    client.get("/users/dev-login", follow_redirects=False)

    made_up = "11111111-1111-4111-8111-111111111111"
    for bad in (made_up, foreign, unapproved, retired):
        response = _record(client, opp, resume_id=bad)
        assert response.status_code == 200, bad
        assert "approved résumés" in response.text
    assert _apps(client, opp) == []

    app_id = _record_ok(client, opp, resume_id="")
    assert _app(client, app_id).resume_id is None


def test_retiring_a_resume_keeps_the_exact_version(client):
    opp = _opp(client)
    rid = _resume(client, "Kept Label")
    app_id = _record_ok(client, opp, resume_id=rid)
    assert _resume_action(client, rid, "retire").status_code < 400
    assert _app(client, app_id).resume_id == rid
    assert "Kept Label" in _page(client, app_id)


# --- stages ----------------------------------------------------------------------


def test_stage_move_stale_unchanged_and_unknown(client):
    opp = _opp(client)
    app_id = _record_ok(client, opp)

    assert (
        _msg(_stage(client, app_id, "interviewing", 1, note="Panel booked")) == "s_done"
    )
    row = _app(client, app_id)
    assert (row.stage, row.revision) == ("interviewing", 2)
    events = _events(client, app_id)
    assert len(events) == 2
    assert "Panel booked" in _page(client, app_id)
    detail = client.portal.call(
        application_service.get_application, _admin_id(client), app_id
    )
    latest = detail.timeline[0]
    assert (latest.from_stage, latest.to_stage) == ("submitted", "interviewing")

    assert _msg(_stage(client, app_id, "interviewing", 2)) == "s_unchanged"
    assert _msg(_stage(client, app_id, "offer", 1)) == "s_stale"
    assert _app(client, app_id).stage == "interviewing"
    assert len(_events(client, app_id)) == 2

    response = _stage(client, app_id, "nonsense", 2, headers=JSON)
    assert response.status_code == 400


@pytest.mark.parametrize("closed", ["rejected", "withdrawn", "accepted"])
def test_closed_stage_sets_and_clears_closed_at(client, closed):
    opp = _opp(client, f"Closing {closed}")
    app_id = _record_ok(client, opp)
    assert _msg(_stage(client, app_id, closed, 1)) == "s_done"
    assert _app(client, app_id).closed_at is not None
    assert (
        _msg(_stage(client, app_id, "interviewing", 2, note="Correction")) == "s_done"
    )
    row = _app(client, app_id)
    assert row.stage == "interviewing"
    assert row.closed_at is None


def test_draft_moved_to_submitted_gets_a_date(client):
    opp = _opp(client)
    app_id = _record_ok(client, opp, submitted_on="")
    assert _app(client, app_id).submitted_at is None
    assert _msg(_stage(client, app_id, "submitted", 1)) == "s_done"
    assert _app(client, app_id).submitted_at is not None


def test_dismissing_the_opportunity_leaves_the_application(client):
    opp = _opp(client)
    app_id = _record_ok(client, opp)
    response = client.post(
        f"/career/opportunities/{opp}/review",
        data={
            "csrf_token": _csrf(client, f"/career/opportunities/{opp}"),
            "action": "dismiss",
            "reason": "Synthetic reason",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    row = _app(client, app_id)
    assert (row.stage, row.revision, row.closed_at) == ("submitted", 1, None)


# --- timeline --------------------------------------------------------------------


def test_events_follow_up_and_validation(client):
    opp = _opp(client)
    app_id = _record_ok(client, opp)
    first = (TODAY - timedelta(days=2)).isoformat()
    second = TODAY.isoformat()
    assert (
        _msg(
            _event(
                client,
                app_id,
                kind="call",
                event_on=first,
                summary="Earlier synthetic call",
            )
        )
        == "event"
    )
    follow = (TODAY + timedelta(days=5)).isoformat()
    assert (
        _msg(
            _event(
                client,
                app_id,
                kind="interview",
                event_on=second,
                with_whom="Pat Example",
                summary="Synthetic interview went well",
                next_follow_up=follow,
            )
        )
        == "event"
    )
    html = _page(client, app_id)
    assert "Interview" in html
    assert "with Pat Example" in html
    assert "Synthetic interview went well" in html
    assert html.index("Synthetic interview went well") < html.index(
        "Earlier synthetic call"
    )
    assert _app(client, app_id).next_followup_at.date().isoformat() == follow

    assert (
        _msg(_event(client, app_id, kind="note", event_on=second, clear_follow_up="on"))
        == "event"
    )
    assert _app(client, app_id).next_followup_at is None

    count = len(_events(client, app_id))
    response = _event(client, app_id, kind="bogus", event_on=second)
    assert response.status_code == 200
    assert len(_events(client, app_id)) == count


# --- lists and dashboard ---------------------------------------------------------


def test_applications_list_orders_open_before_closed(client):
    opp_closed = _opp(client, "Zeta Closed Role")
    opp_open = _opp(client, "Alpha Open Role")
    closed_id = _record_ok(client, opp_closed)
    _record_ok(client, opp_open)
    _stage(client, closed_id, "rejected", 1)
    html = client.get("/career/applications").text
    assert html.index("Alpha Open Role") < html.index("Zeta Closed Role")


def test_applied_badge_only_after_submission(client):
    opp = _opp(client, "Badge Role")
    app_id = _record_ok(client, opp, submitted_on="")
    assert ">applied<" not in client.get("/career/opportunities").text
    _stage(client, app_id, "submitted", 1)
    assert ">applied<" in client.get("/career/opportunities").text


def test_opportunity_page_lists_its_applications(client):
    opp = _opp(client)
    rid = _resume(client, "Listed Label")
    app_id = _record_ok(client, opp, resume_id=rid)
    html = client.get(f"/career/opportunities/{opp}").text
    assert f"/career/applications/{app_id}" in html
    assert "Listed Label" in html


def test_dashboard_follow_ups(client):
    due = _record_ok(
        client, _opp(client, "Due Today Role"), follow_up_on=TODAY.isoformat()
    )
    assert due
    assert "Follow-ups due" in client.get("/career").text

    # Only a closed application is left due, and one due next month stays quiet.
    _stage(client, due, "rejected", 1)
    assert "Follow-ups due" not in client.get("/career").text
    _record_ok(
        client,
        _opp(client, "Due Later Role"),
        follow_up_on=(TODAY + timedelta(days=30)).isoformat(),
    )
    assert "Follow-ups due" not in client.get("/career").text


def test_dashboard_lists_overdue_open_application(client):
    _record_ok(
        client,
        _opp(client, "Overdue Role"),
        follow_up_on=(TODAY - timedelta(days=4)).isoformat(),
    )
    html = client.get("/career").text
    assert "Follow-ups due" in html
    assert "Overdue Role" in html


# --- isolation and security ------------------------------------------------------


def test_other_user_cannot_see_or_change_an_application(client):
    opp = _opp(client, "Isolated Role")
    app_id = _record_ok(
        client, opp, follow_up_on=TODAY.isoformat(), confirmation="PRIVATE-REF"
    )
    admin = _admin_id(client)
    before = _app(client, app_id)
    events_before = len(_events(client, app_id))

    other = create_user(client, roles={"career": True})
    login_as(client, other, roles={"career": True})
    token = _csrf(client)

    assert client.get(f"/career/applications/{app_id}", headers=JSON).status_code == 404
    assert (
        _stage(client, app_id, "rejected", 1, token=token, headers=JSON).status_code
        == 404
    )
    response = client.post(
        f"/career/applications/{app_id}/events",
        data={"csrf_token": token, "kind": "note", "event_on": TODAY.isoformat()},
        headers=JSON,
        follow_redirects=False,
    )
    assert response.status_code == 404

    after = _app(client, app_id)
    assert (after.stage, after.revision, after.closed_at) == (
        before.stage,
        before.revision,
        before.closed_at,
    )
    assert len(_events(client, app_id)) == events_before

    listing = client.get("/career/applications").text
    assert "Isolated Role" not in listing
    dashboard = client.get("/career").text
    assert "Follow-ups due" not in dashboard
    assert "Isolated Role" not in dashboard
    assert "PRIVATE-REF" not in listing

    assert (
        client.portal.call(application_service.get_application, other, app_id) is None
    )
    assert client.portal.call(application_service.for_opportunity, other, opp) == []
    assert admin != other


@pytest.mark.parametrize("target", ["new", "stage", "events"])
def test_posts_without_csrf_are_forbidden(client, target):
    opp = _opp(client)
    app_id = _record_ok(client, opp)
    urls = {
        "new": f"/career/applications/new?opportunity={opp}",
        "stage": f"/career/applications/{app_id}/stage",
        "events": f"/career/applications/{app_id}/events",
    }
    response = client.post(
        urls[target],
        data={
            "stage": "rejected",
            "revision": "1",
            "kind": "note",
            "event_on": TODAY.isoformat(),
            "channel": "direct",
        },
        headers=JSON,
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert _app(client, app_id).stage == "submitted"


def test_user_without_career_role_gets_404(client):
    opp = _opp(client)
    plain = create_user(client, roles={})
    login_as(client, plain, roles={})
    assert client.get("/career/applications", headers=JSON).status_code == 404
    response = client.get(f"/career/applications/new?opportunity={opp}", headers=JSON)
    assert response.status_code == 404
