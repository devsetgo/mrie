# -*- coding: utf-8 -*-
"""
The career dashboard as the daily starting page: everything new, priority
first, with quick decisions that come back to it; shortlisted jobs not yet
applied to; sources that need attention; setup that blocks assessments.

Synthetic data only.
"""

from datetime import datetime

import pytest

from src.endpoints import career
from src.functions.career import source_service
from src.functions.career.source_service import SourceRow
from src.settings import settings
from tests import test_career_review as review
from tests.test_career_qualification import _csrf
from tests.test_career_review import LOW, _job

# The review tests' fixtures, bound here so pytest finds them in this module.
approved = review.approved
rater = review.rater


def _decide(client, opp_id, action, return_to):
    return client.post(
        f"/career/opportunities/{opp_id}/review",
        data={"csrf_token": _csrf(client), "action": action, "return_to": return_to},
        follow_redirects=False,
    )


def _sections(html):
    """(new section, shortlisted section, rest) of the dashboard."""
    new = html.split('id="new"', 1)[1]
    new, apply = new.split('id="apply"', 1)
    apply, rest = apply.split('id="sources"', 1)
    return new, apply, rest


def test_new_items_are_listed_priority_first_with_where_found(approved, rater):
    rater.by_title["T-Low"] = LOW
    _job(approved, "T-Low")
    _job(approved, "T-High")

    new, _, _ = _sections(approved.get("/career").text)
    assert new.index("T-High") < new.index("T-Low")
    assert "Company site" in new  # the source label
    assert ">today</span>" in new
    assert "New from your sources (2)" in new


def test_shortlist_from_dashboard_returns_and_moves_it(approved):
    opp, _ = _job(approved, "T-Pick")
    response = _decide(approved, opp, "shortlist", "dashboard")
    assert response.status_code == 303
    assert response.headers["location"] == "/career?msg=r_done#new"

    page = approved.get(response.headers["location"]).text
    assert "Decision saved." in page
    new, apply, _ = _sections(page)
    assert "T-Pick" not in new
    assert "T-Pick" in apply
    assert f"/career/applications/new?opportunity={opp}" in apply


def test_reviewed_leaves_the_new_list(approved):
    opp, _ = _job(approved, "T-Seen")
    _decide(approved, opp, "reviewed", "dashboard")
    new, apply, _ = _sections(approved.get("/career").text)
    assert "T-Seen" not in new
    assert "T-Seen" not in apply
    assert "Nothing new to triage" in new


def test_return_to_is_a_fixed_value_not_a_url(approved):
    opp, _ = _job(approved, "T-Redirect")
    response = _decide(approved, opp, "shortlist", "https://example.invalid/")
    assert response.headers["location"].startswith(f"/career/opportunities/{opp}?")


def test_long_new_list_is_capped_with_a_link(approved, monkeypatch):
    monkeypatch.setattr(career, "DASHBOARD_NEW_LIMIT", 2)
    for n in range(3):
        _job(approved, f"T-Cap{n}")
    new, _, _ = _sections(approved.get("/career").text)
    assert "New from your sources (3)" in new
    assert "Showing the top 2 of 3" in new


def test_failing_source_is_flagged(approved, monkeypatch):
    def row(name, status, enabled=True):
        now = datetime(2026, 1, 1)
        return SourceRow(
            name, "greenhouse", "key", name, enabled, 60, status, None, now, None,
            None, {},
        )  # fmt: skip

    async def fake(user_id):
        return [row("Fine Co", "ok"), row("Broken Co", "invalid", enabled=False)]

    monkeypatch.setattr(source_service, "list_sources", fake)
    _, _, rest = _sections(approved.get("/career").text)
    assert "Broken Co" in rest
    assert "Board not found: check the key (disabled)" in rest
    assert "Fine Co" not in rest


def test_no_sources_says_how_to_add_one(approved):
    _, _, rest = _sections(approved.get("/career").text)
    assert "No sources yet" in rest


def test_unapproved_setup_is_warned(logged_in_client, monkeypatch):
    monkeypatch.setattr(settings, "career_enabled", True)
    html = logged_in_client.get("/career").text
    assert "Assessments need an approved" in html


def test_approved_setup_has_no_warning(approved):
    assert "Assessments need an approved" not in approved.get("/career").text


@pytest.fixture(autouse=True)
def _career_on(monkeypatch):
    monkeypatch.setattr(settings, "career_enabled", True)
