# -*- coding: utf-8 -*-
"""
E9d (docs/career/E9_RESUME_GAPS.md): gap-review facts checked against the
default résumé's text, the owner's override, the résumé worklist and the
learning list. Synthetic data only.
"""

import re

from src.db_tables import CareerGapResumeOverrides
from src.functions.career import gap_resume
from tests.helpers import create_user, login_as
from tests.test_career_gap_facts import _approve_profile, _fact, _have_it
from tests.test_career_gaps import GAPS, _act, _key
from tests.test_career_qualification import JSON, _csrf, _rows
from tests.test_career_resumes import _act as _resume_act
from tests.test_career_resumes import _add_txt
from tests.test_career_review import _job

pytest_plugins = ["tests.test_career_gaps"]  # its career/gap_rater fixtures

WORKLIST = f"{GAPS}/resume"
LEARNING = f"{GAPS}/learning"
STATEMENT = "Ran three production EKS clusters for a fictional insurer"
FACT_ID = re.compile(r'action="/career/gaps/resume/(f-[0-9a-f]{8})/(?:on|off)"')


# --- the term rule (pure) ---------------------------------------------------------


def test_terms_drop_stop_words_prefixes_and_plurals():
    assert gap_resume.terms("Experience with Kubernetes in production") == {
        "kubernete": "kubernetes",
        "production": "production",
    }
    assert list(gap_resume.terms("Weak fit: Technology and architecture")) == [
        "technology",
        "architecture",
    ]
    assert list(gap_resume.terms("Strong C++ and C# skills")) == ["c++", "c#"]
    assert gap_resume.terms("Experience required") == {}


def test_missing_terms_match_whole_words_only():
    resume = gap_resume.words(
        "Led JavaScript teams; Kubernetes clusters in production."
    )
    assert gap_resume.missing_terms("Kubernetes in production", resume) == []
    assert gap_resume.missing_terms("Java", resume) == ["java"]
    assert gap_resume.missing_terms("Skills required", resume) is None


# --- the worklist -----------------------------------------------------------------


def _page(client, path=WORKLIST):
    response = client.get(path)
    assert response.status_code == 200
    return response.text.replace("&#39;", "'")


def _with_fact(client, rater):
    key, opp_ids = _have_it(client, rater)
    assert _fact(client, key).headers["location"].endswith("fact_added")
    _approve_profile(client)
    return key, opp_ids


def _default_resume(client, text, label):
    pkid = _add_txt(client, text, label=label)
    assert _resume_act(client, pkid, "approve").status_code == 303
    assert _resume_act(client, pkid, "default").status_code == 303
    return pkid


def _override(client, fact_id, action):
    return client.post(
        f"{WORKLIST}/{fact_id}/{action}",
        data={"csrf_token": _csrf(client, WORKLIST)},
        headers=JSON,
        follow_redirects=False,
    )


def test_no_default_resume_says_so(career, gap_rater):
    _with_fact(career, gap_rater)
    assert "You have no default résumé yet." in _page(career)


def test_a_fact_the_resume_lacks_is_on_the_worklist(career, gap_rater):
    _with_fact(career, gap_rater)
    _default_resume(career, "Synthetic leader of fictional web teams.", "CV one")
    html = _page(career)
    assert "Checked against: <strong>CV one</strong>" in html
    todo = html[html.index("Not on your résumé yet (1)") :]
    assert STATEMENT in todo
    assert "For: Kubernetes in production · 1 job" in todo
    assert "not found: kubernetes, production" in todo


def test_a_fact_the_resume_shows_is_done(career, gap_rater):
    _with_fact(career, gap_rater)
    _default_resume(career, "Ran Kubernetes in production (fictional).", "CV two")
    html = _page(career)
    assert "Not on your résumé yet (0)" in html
    assert "Everything is on your résumé." in html
    assert "On your résumé (1)" in html and "found in the text" in html


def test_override_holds_for_that_resume_only(career, gap_rater):
    _with_fact(career, gap_rater)
    first = _default_resume(career, "Synthetic web teams.", "CV one")
    fact_id = FACT_ID.search(_page(career)).group(1)

    response = _override(career, fact_id, "on")
    assert response.status_code == 303
    assert response.headers["location"] == f"{WORKLIST}?msg=on"
    html = _page(career)
    assert "On your résumé (1)" in html and "you marked it" in html
    (row,) = _rows(career, CareerGapResumeOverrides)
    assert (row.fact_id, row.resume_id) == (fact_id, first)

    # A new default résumé is checked again from scratch.
    _default_resume(career, "Synthetic data teams.", "CV three")
    assert "Not on your résumé yet (1)" in _page(career)

    _resume_act(career, first, "default")
    assert _override(career, fact_id, "off").status_code == 303
    assert "Not on your résumé yet (1)" in _page(career)
    assert _rows(career, CareerGapResumeOverrides) == []


def test_a_fact_only_in_the_draft_is_not_checked(career, gap_rater):
    key, _ = _have_it(career, gap_rater)
    _fact(career, key)
    _default_resume(career, "Synthetic web teams.", "CV one")
    assert "No facts from gap review yet." in _page(career)


def test_override_refuses_unknown_facts_and_bad_input(career, gap_rater):
    _with_fact(career, gap_rater)
    _default_resume(career, "Synthetic web teams.", "CV one")
    fact_id = FACT_ID.search(_page(career)).group(1)
    assert _override(career, "f-00000000", "on").status_code == 404
    assert _override(career, "nope", "on").status_code == 404
    assert _override(career, fact_id, "maybe").status_code == 404
    response = career.post(
        f"{WORKLIST}/{fact_id}/on",
        data={"csrf_token": "wrong"},
        headers=JSON,
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert _rows(career, CareerGapResumeOverrides) == []


def test_another_user_sees_nothing_and_cannot_override(career, gap_rater):
    _with_fact(career, gap_rater)
    _default_resume(career, "Synthetic web teams.", "CV one")
    fact_id = FACT_ID.search(_page(career)).group(1)
    other = create_user(career, roles={"career": True})
    login_as(career, other, roles={"career": True})
    assert STATEMENT not in _page(career)
    assert _override(career, fact_id, "on").status_code == 404


# --- the learning list ------------------------------------------------------------


def test_learning_list_ranks_real_gaps_by_jobs(career, gap_rater):
    gap_rater.by_title = {
        "T-A": {"reqs": [("Rust systems programming", "not_met")]},
        "T-B": {
            "reqs": [
                ("Rust systems programming", "not_met"),
                ("Mainframe COBOL", "unknown"),
            ]
        },
    }
    _job(career, "T-A")
    _job(career, "T-B")
    for label in ("Rust systems programming", "Mainframe COBOL"):
        note = "Course booked (fictional)" if label.startswith("Rust") else None
        assert (
            _act(career, _key(career, label), "real_gap", note=note).status_code == 303
        )
    html = _page(career, LEARNING)
    assert "Real gaps (2)" in html
    assert html.index("Rust systems programming") < html.index("Mainframe COBOL")
    assert "2 jobs" in html and "Note: Course booked (fictional)" in html
    assert html.count(">T-B</a>") == 2  # listed once under each gap


def test_learning_list_empty_and_linked(career):
    assert "Nothing yet." in _page(career, LEARNING)
    gaps = _page(career, GAPS)
    assert 'href="/career/gaps/resume"' in gaps
    assert 'href="/career/gaps/learning"' in gaps
