# -*- coding: utf-8 -*-
"""
Career review features: review decisions and history, the review list (views,
filters, order, paging), in-app alerts and per-user isolation.

Synthetic data only. The model call is replaced with a fake that picks ratings
per job title, so each test chooses the priority it needs.
"""

import re

import pytest

from src.db_tables import CareerEvents, CareerNotificationOutbox, CareerOpportunities
from src.functions.career import opportunity_service, review_service, work_queue
from src.functions.career.opportunity_service import ListFilters
from src.functions.career.qualification import ModelAnswer
from src.settings import ModelPrice, settings
from tests.helpers import create_user, login_as
from tests.test_career_qualification import (
    EXCLUDED,
    JSON,
    LONG,
    NEW,
    SEED,
    _admin_id,
    _csrf,
    _import_and_approve,
    _rows,
    _valid_output,
)

HIGH = [4, 4, 4, 3, None, None]
LOW = [1, 1, 1, 1, 1, 1]
REVIEW = [None] * 6
ALL_FOUR = [4] * 6
ROW_LINK = re.compile(r'href="/career/opportunities/[0-9a-f-]{36}"')
TITLE = re.compile(r">((?:T-)[A-Za-z0-9-]+)</a>")


class Rater:
    """Stands in for work_queue.call_model; ratings come from the job title."""

    def __init__(self):
        self.default = HIGH
        self.by_title = {}
        self.calls = 0

    async def __call__(self, model, envelope, max_output_tokens, timeout_seconds=None):
        self.calls += 1
        title = envelope.payload["job"]["title"]
        ratings = self.by_title.get(title, self.default)
        return ModelAnswer(_valid_output(envelope, ratings=ratings), 1200, 400)


@pytest.fixture
def rater(monkeypatch):
    model = Rater()
    monkeypatch.setattr(work_queue, "call_model", model)
    return model


@pytest.fixture
def approved(logged_in_client, monkeypatch, rater):
    monkeypatch.setattr(settings, "career_enabled", True)
    monkeypatch.setattr(settings, "career_ai_enabled", True)
    monkeypatch.setattr(settings, "career_qualification_model", "test-model")
    monkeypatch.setattr(
        settings,
        "career_model_prices",
        {"test-model": ModelPrice(input_per_mtok=1.0, output_per_mtok=10.0)},
    )
    _import_and_approve(logged_in_client, "profile")
    _import_and_approve(logged_in_client, "policy")
    return logged_in_client


# --- helpers --------------------------------------------------------------------


def _job(client, title, *, company="Example Co (fictional)", mode="unknown", text=LONG):
    response = client.post(
        NEW,
        data={
            "csrf_token": _csrf(client),
            "source_label": "Company site",
            "work_mode": mode,
            "title": title,
            "company": company,
            "description": text,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text[:300]
    path, _, msg = response.headers["location"].partition("?msg=")
    return path.rsplit("/", 1)[1], msg


def _review(client, opp_id, action, reason=None, token=None, **kw):
    data = {"csrf_token": token or _csrf(client), "action": action}
    if reason is not None:
        data["reason"] = reason
    return client.post(
        f"/career/opportunities/{opp_id}/review",
        data=data,
        follow_redirects=False,
        **kw,
    )


def _msg(response):
    assert response.status_code == 303, response.text[:300]
    return response.headers["location"].split("msg=")[1]


def _state(client, opp_id):
    rows = _rows(client, CareerOpportunities)
    return next(r.review_state for r in rows if r.pkid == opp_id)


def _events(client, opp_id):
    return [
        e
        for e in _rows(client, CareerEvents)
        if e.opportunity_id == opp_id and e.event_type == "review"
    ]


def _alerts(client, user_id=None):
    return _rows(client, CareerNotificationOutbox, user_id)


def _titles(html):
    return TITLE.findall(html)


def _list(client, query=""):
    response = client.get(f"/career/opportunities{query}")
    assert response.status_code == 200
    return response.text


def _new_profile(client):
    """Approves a changed profile so the next assessment is a new evaluation."""
    _import_and_approve(
        client,
        "profile",
        SEED.replace(
            "Senior Director of Enterprise Engineering", "Director of Platforms"
        ),
    )


def _assess(client, opp_id):
    response = client.post(
        f"/career/opportunities/{opp_id}/assess",
        data={"csrf_token": _csrf(client)},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text[:300]


# --- 1. review actions ----------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "reason", "state"),
    [
        ("shortlist", None, "shortlisted"),
        ("reviewed", None, "reviewed"),
        ("dismiss", "Scope too small", "dismissed"),
    ],
)
def test_review_action_sets_state_once(approved, action, reason, state):
    opp, _ = _job(approved, "T-One")
    assert _msg(_review(approved, opp, action, reason)) == "r_done"
    assert _state(approved, opp) == state
    assert _msg(_review(approved, opp, action, reason)) == "r_unchanged"
    assert len(_events(approved, opp)) == 1


def test_reopen_returns_to_new(approved):
    opp, _ = _job(approved, "T-One")
    assert _msg(_review(approved, opp, "reopen")) == "r_unchanged"
    _review(approved, opp, "shortlist")
    assert _msg(_review(approved, opp, "reopen")) == "r_done"
    assert _state(approved, opp) == "new"
    assert _msg(_review(approved, opp, "reopen")) == "r_unchanged"
    assert len(_events(approved, opp)) == 2


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_dismiss_needs_a_reason(approved, reason):
    opp, _ = _job(approved, "T-One")
    assert _msg(_review(approved, opp, "dismiss", reason)) == "r_reason_required"
    assert _state(approved, opp) == "new"
    assert _events(approved, opp) == []


def test_unknown_action_is_400(approved):
    opp, _ = _job(approved, "T-One")
    response = _review(approved, opp, "explode", headers=JSON)
    assert response.status_code == 400
    assert _state(approved, opp) == "new"


def test_long_reason_is_cut_to_500(approved):
    opp, _ = _job(approved, "T-One")
    _review(approved, opp, "dismiss", "x" * 600)
    history = approved.portal.call(
        review_service.review_history, _admin_id(approved), opp
    )
    assert history[0].reason == "x" * 500


def test_review_without_csrf_is_403(approved):
    opp, _ = _job(approved, "T-One")
    response = approved.post(
        f"/career/opportunities/{opp}/review",
        data={"action": "shortlist"},
        headers=JSON,
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert _state(approved, opp) == "new"


# --- 2. events and history ------------------------------------------------------


def test_each_change_is_one_encrypted_event(approved):
    admin = _admin_id(approved)
    opp, _ = _job(approved, "T-One")
    reason = "Zebra-unlikely-phrase scope too small"
    _review(approved, opp, "shortlist")
    _review(approved, opp, "dismiss", reason)
    events = _events(approved, opp)
    assert len(events) == 2
    for event in events:
        assert event.user_id == admin
        assert event.event_type == "review"
        assert reason not in str(event.encrypted_details)


def test_detail_page_shows_history_newest_first(approved):
    opp, _ = _job(approved, "T-One")
    _review(approved, opp, "shortlist")
    _review(approved, opp, "dismiss", "Scope too small")
    page = approved.get(f"/career/opportunities/{opp}").text
    newest = page.index("Shortlisted → Dismissed (Scope too small)")
    oldest = page.index("New → Shortlisted")
    assert newest < oldest
    assert "Dismissed" in page


# --- 3. AC-40: a dismissal sticks -----------------------------------------------


def test_dismissed_stays_dismissed_after_reimport(approved):
    opp, msg = _job(approved, "T-One")
    assert msg == "added"
    _review(approved, opp, "dismiss", "Scope too small")
    again, msg = _job(approved, "T-One")
    assert (again, msg) == (opp, "existing")
    assert _state(approved, opp) == "dismissed"
    assert len(_events(approved, opp)) == 1


def test_dismissed_stays_dismissed_after_reassessment_and_gets_no_alert(
    approved, rater
):
    rater.by_title["T-One"] = REVIEW
    opp, _ = _job(approved, "T-One")
    assert _alerts(approved) == []
    _review(approved, opp, "dismiss", "Scope too small")
    rater.by_title["T-One"] = HIGH
    _new_profile(approved)
    calls = rater.calls
    _assess(approved, opp)
    assert rater.calls == calls + 1  # a new evaluation really ran
    assert _state(approved, opp) == "dismissed"
    assert "New high-priority matches" not in approved.get("/career").text
    assert _alerts(approved) == []


# --- 4. paging ------------------------------------------------------------------


def test_list_pages_of_25(approved, monkeypatch):
    monkeypatch.setattr(settings, "career_ai_enabled", False)
    for i in range(27):
        _job(approved, f"T-Page-{i:02d}", text=LONG + f"Variant {i}.")
    first = _list(approved)
    assert len(ROW_LINK.findall(first)) == 25
    assert 'hx-get="/career/opportunities/fragment?page=2"' in first
    assert "27 in this view" in first
    second = _list(approved, "?page=2")
    assert len(ROW_LINK.findall(second)) == 2
    fragment = approved.get("/career/opportunities/fragment?page=2")
    assert fragment.status_code == 200
    assert "<html" not in fragment.text
    assert "sidebar" not in fragment.text.lower()
    assert len(ROW_LINK.findall(fragment.text)) == 2


def test_page_past_the_end_says_nothing_here(approved):
    _job(approved, "T-One")
    assert "Nothing here" in _list(approved, "?page=99")


# --- 5. order -------------------------------------------------------------------


def test_order_is_priority_then_most_recent(approved, rater, monkeypatch):
    rater.by_title |= {
        "T-Low": LOW,
        "T-Review": REVIEW,
        "T-High-Old": HIGH,
        "T-High-New": HIGH,
        "T-Excluded": HIGH,
    }
    _job(approved, "T-Low")
    _job(approved, "T-Excluded", company=EXCLUDED)
    _job(approved, "T-High-Old")
    monkeypatch.setattr(settings, "career_ai_enabled", False)
    _job(approved, "T-Unassessed")
    monkeypatch.setattr(settings, "career_ai_enabled", True)
    _job(approved, "T-Review")
    _job(approved, "T-High-New")
    assert _titles(_list(approved)) == [
        "T-High-New",
        "T-High-Old",
        "T-Review",
        "T-Unassessed",
        "T-Low",
        "T-Excluded",
    ]


# --- 6. views -------------------------------------------------------------------


@pytest.fixture
def mixed(approved, rater, monkeypatch):
    rater.by_title |= {"T-Low": LOW, "T-Review": REVIEW}
    ids = {}
    for title in ("T-High", "T-Review", "T-Low", "T-Shortlisted", "T-Dismissed"):
        ids[title], _ = _job(approved, title)
    ids["T-Dismissed-High"], _ = _job(approved, "T-Dismissed-High")
    rater.by_title["T-Dismissed-Review"] = REVIEW
    ids["T-Dismissed-Review"], _ = _job(approved, "T-Dismissed-Review")
    ids["T-Incomplete"], _ = _job(approved, "T-Incomplete", text="Too short.")
    ids["T-Incomplete-Dismissed"], _ = _job(
        approved, "T-Incomplete-Dismissed", text="Also too short."
    )
    _review(approved, ids["T-Shortlisted"], "shortlist")
    for title in ("T-Dismissed", "T-Dismissed-High", "T-Dismissed-Review"):
        _review(approved, ids[title], "dismiss", "No")
    _review(approved, ids["T-Incomplete-Dismissed"], "dismiss", "No")
    return approved


@pytest.mark.parametrize(
    ("view", "expected"),
    [
        (
            "",
            {
                "T-High",
                "T-Review",
                "T-Low",
                "T-Shortlisted",
                "T-Incomplete",
            },
        ),
        (
            "?view=dismissed",
            {
                "T-Dismissed",
                "T-Dismissed-High",
                "T-Dismissed-Review",
                "T-Incomplete-Dismissed",
            },
        ),
        ("?view=shortlisted", {"T-Shortlisted"}),
        (
            "?view=new",
            {"T-High", "T-Review", "T-Low", "T-Incomplete"},
        ),
        ("?view=high", {"T-High", "T-Shortlisted"}),
        ("?view=review", {"T-Review"}),
        ("?view=incomplete", {"T-Incomplete"}),
    ],
)
def test_views(mixed, view, expected):
    assert set(_titles(_list(mixed, view))) == expected


# --- 7. filters -----------------------------------------------------------------


def test_work_mode_filter(approved):
    _job(approved, "T-Remote", mode="remote")
    _job(approved, "T-Onsite", mode="onsite")
    assert _titles(_list(approved, "?mode=remote")) == ["T-Remote"]


def test_min_fit_hides_lower_and_unassessed(approved, rater, monkeypatch):
    rater.by_title |= {"T-Strong": ALL_FOUR, "T-Weak": LOW}
    _job(approved, "T-Strong")
    _job(approved, "T-Weak")
    monkeypatch.setattr(settings, "career_ai_enabled", False)
    _job(approved, "T-Unassessed")
    assert _titles(_list(approved, "?min_fit=90")) == ["T-Strong"]
    assert len(_titles(_list(approved))) == 3


def test_company_filter(approved):
    _job(approved, "T-A1", company="Alpha Co (fictional)")
    _job(approved, "T-A2", company="Alpha Co (fictional)")
    _job(approved, "T-B1", company="Beta Co (fictional)")
    companies = approved.portal.call(opportunity_service.companies, _admin_id(approved))
    alpha = next(pkid for pkid, name in companies if name.startswith("Alpha"))
    assert sorted(_titles(_list(approved, f"?company={alpha}"))) == ["T-A1", "T-A2"]


def test_junk_parameters_fall_back_to_defaults(approved):
    _job(approved, "T-One", mode="remote")
    junk = _list(approved, "?view=zzz&page=abc&min_fit=999&mode=x")
    assert _titles(junk) == ["T-One"]
    assert "1 in this view" in junk
    plain = approved.get("/career/opportunities/fragment").text
    messy = approved.get(
        "/career/opportunities/fragment?view=zzz&page=abc&min_fit=999&mode=x"
    )
    assert messy.status_code == 200
    assert messy.text == plain


# --- 8. ListFilters -------------------------------------------------------------


def test_query_leaves_out_defaults_and_keeps_min_fit_one():
    assert ListFilters.parse(view="active", page="1").query() == ""
    assert ListFilters.parse(min_fit="1").query() == "min_fit=1"
    assert ListFilters.parse(min_fit="0").query() == "min_fit=0"
    assert (
        ListFilters.parse(view="high", mode="remote", page="2").query()
        == "view=high&mode=remote&page=2"
    )
    assert ListFilters.parse(view="high", page="2").query(page=1) == "view=high"


# --- 9. alerts ------------------------------------------------------------------


def test_high_assessment_raises_one_alert(approved, rater):
    admin = _admin_id(approved)
    opp, _ = _job(approved, "T-Alert")
    rows = _alerts(approved, admin)
    assert len(rows) == 1
    assert (rows[0].channel, rows[0].state) == ("in_app", "pending")
    assert rows[0].opportunity_id == opp
    dashboard = approved.get("/career").text
    assert "New high-priority matches" in dashboard
    assert "T-Alert" in dashboard
    # The same posting text assessed again (a new evaluation) adds nothing.
    _new_profile(approved)
    calls = rater.calls
    _assess(approved, opp)
    assert rater.calls == calls + 1
    assert len(_alerts(approved, admin)) == 1


def test_low_assessment_raises_no_alert(approved, rater):
    rater.by_title["T-Low"] = LOW
    _job(approved, "T-Low")
    assert _alerts(approved) == []
    assert "New high-priority matches" not in approved.get("/career").text


# --- 10. reading alerts ---------------------------------------------------------


def test_alerts_read_one_then_all(approved):
    _job(approved, "T-First")
    _job(approved, "T-Second")
    first, second = _alerts(approved)
    token = _csrf(approved)
    response = approved.post(
        "/career/alerts/read",
        data={"csrf_token": token, "alert_id": first.pkid},
        follow_redirects=False,
    )
    assert response.status_code == 303
    states = {a.pkid: a.state for a in _alerts(approved)}
    assert states == {first.pkid: "delivered", second.pkid: "pending"}
    approved.post(
        "/career/alerts/read", data={"csrf_token": token}, follow_redirects=False
    )
    assert {a.state for a in _alerts(approved)} == {"delivered"}
    assert "New high-priority matches" not in approved.get("/career").text


def test_alerts_read_without_csrf_is_403(approved):
    _job(approved, "T-First")
    response = approved.post(
        "/career/alerts/read", data={}, headers=JSON, follow_redirects=False
    )
    assert response.status_code == 403
    assert {a.state for a in _alerts(approved)} == {"pending"}


# --- 11. isolation --------------------------------------------------------------


def test_other_user_sees_and_changes_nothing(approved):
    admin = _admin_id(approved)
    opp, _ = _job(approved, "T-Secret", company="Secret Co (fictional)")
    company = approved.portal.call(opportunity_service.companies, admin)[0][0]
    (alert,) = _alerts(approved, admin)

    other = create_user(approved, roles={"career": True})
    login_as(approved, other, roles={"career": True})
    token = _csrf(approved)

    response = _review(approved, opp, "dismiss", "No", token=token, headers=JSON)
    assert response.status_code == 404
    assert _state(approved, opp) == "new"
    assert _events(approved, opp) == []

    assert "T-Secret" not in _list(approved)
    assert "T-Secret" not in _list(approved, "?view=dismissed")
    assert "T-Secret" not in _list(approved, f"?company={company}")
    assert "Nothing here" in _list(approved, f"?company={company}")
    fragment = approved.get(f"/career/opportunities/fragment?company={company}")
    assert fragment.status_code == 200
    assert "T-Secret" not in fragment.text
    assert "Nothing here" in fragment.text

    dashboard = approved.get("/career").text
    assert "T-Secret" not in dashboard
    assert "New high-priority matches" not in dashboard

    approved.post(
        "/career/alerts/read",
        data={"csrf_token": token, "alert_id": alert.pkid},
        follow_redirects=False,
    )
    assert _alerts(approved, admin)[0].state == "pending"
    assert approved.portal.call(review_service.review_history, other, opp) == []
