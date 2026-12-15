# -*- coding: utf-8 -*-
"""
E9c "I have this" (docs/career/E9_RESUME_GAPS.md): a fact written for a
have_it theme goes into the profile draft, and after approval the owner
picks which of the theme's jobs to re-assess. Synthetic data only.
"""

import pytest

from src.db_tables import CareerAssessments
from src.endpoints.career import _float_or_none
from src.functions.career import gap_facts, gap_service
from src.functions.career.profile_service import profile_store
from tests.helpers import create_user, login_as
from tests.test_career_gaps import GAPS, _act, _key, _page, _section
from tests.test_career_qualification import (
    HASH_RE,
    JSON,
    _admin_id,
    _csrf,
    _rows,
)
from tests.test_career_review import _job

pytest_plugins = ["tests.test_career_gaps"]  # its career/gap_rater fixtures

STATEMENT = "Ran three production EKS clusters for a fictional insurer"


def _have_it(client, rater, label="Kubernetes in production", titles=("T-K",)):
    rater.by_title = {t: {"reqs": [(label, "not_met")]} for t in titles}
    opp_ids = [_job(client, t)[0] for t in titles]
    key = _key(client, label)
    assert _act(client, key, "have_it").status_code == 303
    return key, opp_ids


def _fact(client, key, statement=STATEMENT, role="0", **extra):
    data = {"csrf_token": _csrf(client, GAPS), "role": role, "statement": statement}
    data.update(extra)
    return client.post(
        f"{GAPS}/{key}/fact", data=data, headers=JSON, follow_redirects=False
    )


def _reassess(client, key, jobs):
    return client.post(
        f"{GAPS}/{key}/reassess",
        data={"csrf_token": _csrf(client, GAPS), "job": jobs},
        headers=JSON,
        follow_redirects=False,
    )


def _approve_profile(client):
    token = _csrf(client, "/career/profile")
    draft_hash = HASH_RE.search(client.get("/career/profile").text).group(1)
    response = client.post(
        "/career/profile/approve",
        data={"csrf_token": token, "draft_hash": draft_hash},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text[:300]


def _state(client):
    return client.portal.call(profile_store.get_state, _admin_id(client))


def _gap_facts(profile, theme_ref):
    return [
        f
        for role in profile.employment
        for f in role.facts
        if f.source_ref == theme_ref
    ]


def test_fact_goes_into_the_draft_then_jobs_can_be_reassessed(career, gap_rater):
    key, (opp_id,) = _have_it(career, gap_rater)
    html = _page(career)
    assert f'action="/career/gaps/{key}/fact"' in html
    assert "Add to profile draft" in html

    response = _fact(career, key, metric_value="3", metric_unit="clusters")
    assert response.status_code == 303
    assert response.headers["location"] == f"{GAPS}?msg=fact_added"

    state = _state(career)
    report = career.portal.call(gap_service.gap_report, _admin_id(career))
    group = next(g for g in report.groups if g.key == key)
    ref = gap_facts.source_ref(group.theme_id)
    (fact,) = _gap_facts(state.draft, ref)
    assert fact.statement == STATEMENT
    assert fact.verification == "owner_confirmed"
    assert (fact.metric_value, fact.metric_unit) == (3.0, "clusters")
    assert _gap_facts(state.active, ref) == []

    mine = _section(_page(career), "Experience you have (1)")
    assert "In your profile draft, not approved yet" in mine
    assert STATEMENT in mine
    assert "Re-assess selected" not in mine  # not until it's approved

    _approve_profile(career)
    mine = _section(_page(career), "Experience you have (1)")
    assert "In your approved profile" in mine
    assert f'name="job" value="{opp_id}"' in mine
    assert "a job (1 ×" in mine  # the estimate from the first assessment

    before = len(_rows(career, CareerAssessments))
    response = _reassess(career, key, [opp_id])
    assert response.status_code == 303
    assert response.headers["location"] == f"{GAPS}?msg=reassess_1"
    assert len(_rows(career, CareerAssessments)) == before + 1
    html = _page(career)
    assert "Queued 1 job for assessment." in career.get(f"{GAPS}?msg=reassess_1").text
    assert "Every job here has been assessed with your current profile." in html


def test_reassess_only_queues_the_themes_own_jobs(career, gap_rater):
    key, (opp_id,) = _have_it(career, gap_rater)
    other_id, _ = _job(career, "T-Other")
    _fact(career, key)
    _approve_profile(career)
    before = len(_rows(career, CareerAssessments))
    response = _reassess(career, key, [other_id])
    assert response.headers["location"] == f"{GAPS}?msg=reassess_none"
    assert len(_rows(career, CareerAssessments)) == before
    response = _reassess(career, key, [opp_id, opp_id])
    assert response.headers["location"] == f"{GAPS}?msg=reassess_1"


@pytest.mark.parametrize(
    ("extra", "outcome"),
    [
        ({"statement": "   "}, "fact_empty"),
        ({"role": "99"}, "fact_bad_role"),
        ({"role": "x"}, "fact_bad_role"),
    ],
)
def test_bad_fact_input_is_refused(career, gap_rater, extra, outcome):
    key, _ = _have_it(career, gap_rater)
    response = _fact(career, key, **extra)
    assert response.headers["location"] == f"{GAPS}?msg={outcome}"
    assert _state(career).draft is None


def test_the_same_fact_twice_is_a_duplicate(career, gap_rater):
    key, _ = _have_it(career, gap_rater)
    assert _fact(career, key).headers["location"].endswith("fact_added")
    response = _fact(career, key, statement=STATEMENT.upper() + "  ")
    assert response.headers["location"] == f"{GAPS}?msg=fact_duplicate"


def test_an_open_profile_edit_is_not_overwritten(career, gap_rater):
    key, _ = _have_it(career, gap_rater)
    career.portal.call(
        profile_store.save_wizard_state, _admin_id(career), {"step": "basics"}
    )
    assert "Your profile is being edited." in _page(career)
    response = _fact(career, key)
    assert response.headers["location"] == f"{GAPS}?msg=fact_wizard_open"
    state = _state(career)
    assert state.draft is None
    assert state.wizard_state == {"step": "basics"}


def test_a_gap_not_marked_have_it_takes_no_fact(career, gap_rater):
    gap_rater.by_title = {"T-O": {"reqs": [("Open skill", "not_met")]}}
    _job(career, "T-O")
    key = _key(career, "Open skill")
    assert _fact(career, key).status_code == 404
    assert _act(career, key, "real_gap").status_code == 303
    assert _fact(career, key).status_code == 404
    assert _reassess(career, key, []).status_code == 404
    assert _fact(career, "not-a-key").status_code == 404
    assert _state(career).draft is None


def test_fact_needs_csrf(career, gap_rater):
    key, _ = _have_it(career, gap_rater)
    response = career.post(
        f"{GAPS}/{key}/fact",
        data={"csrf_token": "wrong", "role": "0", "statement": STATEMENT},
        headers=JSON,
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert _state(career).draft is None


def test_another_user_cannot_add_facts_or_reassess_my_gaps(career, gap_rater):
    key, (opp_id,) = _have_it(career, gap_rater)
    other = create_user(career, roles={"career": True})
    login_as(career, other, roles={"career": True})
    assert _fact(career, key).status_code == 404
    assert _reassess(career, key, [opp_id]).status_code == 404


def test_non_numeric_metric_is_dropped():
    assert _float_or_none("abc") is None
    assert _float_or_none("inf") is None
    assert _float_or_none("") is None
    assert _float_or_none("2.5") == 2.5
