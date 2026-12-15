# -*- coding: utf-8 -*-
"""
E9a fit gaps (docs/career/E9_RESUME_GAPS.md): gaps read from each job's
newest assessment, grouped by normalized text, and the user's triage.
Synthetic data only.
"""

import re
from types import SimpleNamespace

import pytest

from src.db_tables import CareerGapThemes, CareerGapThemeTexts
from src.functions.career import gap_service, work_queue
from src.functions.career.qualification import ModelAnswer
from src.functions.career.qualification_schema import QualificationOutput
from src.settings import ModelPrice, settings
from tests.helpers import create_user, login_as
from tests.test_career_qualification import (
    JSON,
    LONG,
    _csrf,
    _import_and_approve,
    _rows,
    _valid_output,
)
from tests.test_career_review import _assess, _job, _new_profile, _review

GAPS = "/career/gaps"
ALL_FOUR = [4] * 6
KEY = re.compile(r'action="/career/gaps/([0-9a-f]{64})/')


class GapRater:
    """A stand-in model: each job title gets its own requirements/barriers."""

    def __init__(self):
        self.by_title: dict[str, dict] = {}

    async def __call__(self, model, envelope, max_output_tokens):
        spec = self.by_title.get(envelope.payload["job"]["title"], {})
        out = _valid_output(envelope, ratings=spec.get("ratings", ALL_FOUR))
        data = out.model_dump()
        pid = sorted(envelope.paragraph_ids)[0]
        data["job_requirements"]["mandatory_requirements"] = [
            {
                "requirement": text,
                "match": match,
                "job_evidence_ids": [pid],
                "profile_fact_ids": [],
                "rationale": "Synthetic",
            }
            for text, match in spec.get("reqs", [])
        ]
        data["barriers"] = [
            {
                "claim": claim,
                "severity": "review",
                "job_evidence_ids": [pid],
                "profile_fact_ids": [],
            }
            for claim in spec.get("barriers", [])
        ]
        return ModelAnswer(QualificationOutput.model_validate(data), 1200, 400)


@pytest.fixture
def gap_rater(monkeypatch):
    model = GapRater()
    monkeypatch.setattr(work_queue, "call_model", model)
    return model


@pytest.fixture
def career(logged_in_client, monkeypatch, gap_rater):
    monkeypatch.setattr(settings, "career_enabled", True)
    monkeypatch.setattr(settings, "career_ai_enabled", True)
    monkeypatch.setattr(settings, "career_qualification_model", "test-model")
    monkeypatch.setattr(
        settings,
        "openai_model_prices",
        {"test-model": ModelPrice(input_per_mtok=1.0, output_per_mtok=10.0)},
    )
    _import_and_approve(logged_in_client, "profile")
    _import_and_approve(logged_in_client, "policy")
    return logged_in_client


def _page(client):
    response = client.get(GAPS)
    assert response.status_code == 200
    return response.text.replace("&#39;", "'")


def _section(html, title):
    """The HTML of one card, from its header to the next card."""
    start = html.index(f'<div class="card-header">{title}')
    end = html.find('<div class="card mb-4">', start)
    return html[start : end if end != -1 else None]


def _key(client, label):
    """The form key of the gap labelled `label` on the page."""
    html = _page(client)
    at = html.index(f"<strong>{label}</strong>")
    return KEY.search(html, at).group(1)


def _act(client, key, status, note=None, token=None):
    data = {"csrf_token": token or _csrf(client, GAPS)}
    if note is not None:
        data["note"] = note
    return client.post(
        f"{GAPS}/{key}/{status}", data=data, headers=JSON, follow_redirects=False
    )


# --- extraction (pure) ------------------------------------------------------------


def _output(**over):
    envelope = SimpleNamespace(paragraph_ids=frozenset({"j1"}), fact_ids={"c1"})
    data = _valid_output(envelope, ratings=[4, 1, 0, None, 3, 2]).model_dump()
    for path, value in over.items():
        target = data
        *parents, last = path.split(".")
        for p in parents:
            target = target[p]
        target[last] = value
    return QualificationOutput.model_validate(data)


def _req(text, match):
    return {
        "requirement": text,
        "match": match,
        "job_evidence_ids": ["j1"],
        "profile_fact_ids": [],
        "rationale": "r",
    }


def test_extract_picks_unmet_requirements_barriers_and_weak_dimensions():
    output = _output(
        **{
            "job_requirements.mandatory_requirements": [
                _req("Met one", "met"),
                _req("Not met one", "not_met"),
                _req("Partly one", "partially_met"),
                _req("Unknown one", "unknown"),
            ],
            "job_requirements.education.candidate_meets": "not_met",
            "job_requirements.education.required_discipline": "Computer science",
            "barriers": [
                {
                    "claim": "Needs on-site work",
                    "severity": "blocker",
                    "job_evidence_ids": ["j1"],
                    "profile_fact_ids": [],
                }
            ],
        }
    )
    gaps = [
        (kind, text, detail) for kind, text, detail, _ in gap_service.extract(output)
    ]
    assert ("requirement", "Not met one", "not met") in gaps
    assert ("requirement", "Partly one", "partly met") in gaps
    assert ("requirement", "Unknown one", "no evidence") in gaps
    assert not any(text == "Met one" for _, text, _ in gaps)
    assert ("education", "Education: Computer science", "not met") in gaps
    assert ("barrier", "Needs on-site work", "barrier (blocker)") in gaps
    # ratings [4, 1, 0, None, 3, 2]: 1, 0 and None are gaps; 4, 3, 2 aren't.
    dims = [g for g in gaps if g[0] == "dimension"]
    assert len(dims) == 3
    assert (
        "dimension",
        "Weak fit: Technology and architecture",
        "rated 1 of 4",
    ) in dims
    assert (
        "dimension",
        "Not enough evidence: Business and operations",
        "no rating",
    ) in dims


def test_normalize_ignores_case_spacing_and_end_punctuation():
    assert gap_service.normalize("  Kubernetes   in Production. ") == (
        "kubernetes in production"
    )
    assert gap_service.text_hash("u1", "A b.") == gap_service.text_hash("u1", "a  B")
    assert gap_service.text_hash("u1", "a") != gap_service.text_hash("u2", "a")


# --- the page ---------------------------------------------------------------------


def test_same_requirement_in_two_jobs_is_one_gap(career, gap_rater):
    gap_rater.by_title = {
        "T-One": {"reqs": [("Kubernetes in production", "not_met")]},
        "T-Two": {"reqs": [("kubernetes in  production.", "partially_met")]},
    }
    _job(career, "T-One")
    _job(career, "T-Two")
    html = _page(career)
    assert "across 2 assessed jobs" in html
    assert html.count("<strong>Kubernetes in production</strong>") == 1
    open_card = _section(html, "Open (1)")
    assert "2 jobs" in open_card
    assert "T-One" in open_card and "T-Two" in open_card
    assert "partly met" in open_card
    assert LONG[:30] in open_card  # the cited job paragraph


def test_weak_dimensions_and_barriers_are_listed(career, gap_rater):
    gap_rater.by_title = {
        "T-Dim": {"ratings": [4, 4, 4, 4, 1, None], "barriers": ["Relocation needed"]}
    }
    _job(career, "T-Dim")
    html = _page(career)
    assert "<strong>Weak fit: Industry and regulatory experience</strong>" in html
    assert (
        "<strong>Not enough evidence: Financial and commercial management</strong>"
        in html
    )
    assert "<strong>Relocation needed</strong>" in html


def test_no_assessments_says_so(career):
    assert "No assessed jobs yet." in _page(career)


def test_dismissed_jobs_are_left_out(career, gap_rater):
    gap_rater.by_title = {"T-Gone": {"reqs": [("Mainframe COBOL", "not_met")]}}
    opp_id, _ = _job(career, "T-Gone")
    assert "Mainframe COBOL" in _page(career)
    assert _review(career, opp_id, "dismiss", "Not for me").status_code == 303
    assert "Mainframe COBOL" not in _page(career)


def test_only_the_newest_assessment_counts(career, gap_rater):
    gap_rater.by_title = {"T-Re": {"reqs": [("Old requirement", "not_met")]}}
    opp_id, _ = _job(career, "T-Re")
    assert "Old requirement" in _page(career)
    gap_rater.by_title = {"T-Re": {"reqs": [("New requirement", "not_met")]}}
    _new_profile(career)
    _assess(career, opp_id)
    html = _page(career)
    assert "New requirement" in html
    assert "Old requirement" not in html


# --- triage -----------------------------------------------------------------------


def test_have_it_with_a_note_moves_it_and_stores_it_encrypted(career, gap_rater):
    gap_rater.by_title = {"T-K": {"reqs": [("Kubernetes in production", "not_met")]}}
    _job(career, "T-K")
    key = _key(career, "Kubernetes in production")
    response = _act(career, key, "have_it", note="Ran EKS at a fictional insurer")
    assert response.status_code == 303
    assert response.headers["location"] == f"{GAPS}?msg=have_it"
    html = _page(career)
    assert "Open (0)" in html
    mine = _section(html, "Experience you have (1)")
    assert "Kubernetes in production" in mine
    assert "Note: Ran EKS at a fictional insurer" in mine
    (theme,) = _rows(career, CareerGapThemes)
    assert theme.status == "have_it"
    assert b"Kubernetes" not in theme.encrypted_label
    assert b"EKS" not in theme.encrypted_note
    (text,) = _rows(career, CareerGapThemeTexts)
    assert text.text_hash == key


def test_real_gap_goes_to_the_learning_list_and_can_reopen(career, gap_rater):
    gap_rater.by_title = {"T-L": {"reqs": [("Rust systems programming", "not_met")]}}
    _job(career, "T-L")
    key = _key(career, "Rust systems programming")
    assert _act(career, key, "real_gap").status_code == 303
    assert "Rust systems programming" in _section(_page(career), "Learning list (1)")
    assert _act(career, key, "open").status_code == 303
    assert "Rust systems programming" in _section(_page(career), "Open (1)")
    assert len(_rows(career, CareerGapThemes)) == 1  # updated, not duplicated


def test_not_relevant_comes_back_after_a_newer_assessment(career, gap_rater):
    gap_rater.by_title = {"T-N": {"reqs": [("Travel 50%", "unknown")]}}
    opp_id, _ = _job(career, "T-N")
    key = _key(career, "Travel 50%")
    assert _act(career, key, "not_relevant").status_code == 303
    assert "Travel 50%" in _section(_page(career), "Not relevant (1)")
    _new_profile(career)
    _assess(career, opp_id)
    open_card = _section(_page(career), "Open (1)")
    assert "Travel 50%" in open_card
    assert "a newer assessment still finds it" in open_card


def test_a_decided_gap_stays_listed_when_no_job_asks_any_more(career, gap_rater):
    gap_rater.by_title = {"T-S": {"reqs": [("SAP S/4HANA", "not_met")]}}
    opp_id, _ = _job(career, "T-S")
    key = _key(career, "SAP S/4HANA")
    assert _act(career, key, "real_gap").status_code == 303
    assert _review(career, opp_id, "dismiss", "Not for me").status_code == 303
    learning = _section(_page(career), "Learning list (1)")
    assert "SAP S/4HANA" in learning
    assert "0 jobs" in learning


def test_bad_keys_and_statuses_are_404(career, gap_rater):
    gap_rater.by_title = {"T-B": {"reqs": [("Some skill", "not_met")]}}
    _job(career, "T-B")
    key = _key(career, "Some skill")
    assert _act(career, "not-a-key", "have_it").status_code == 404
    assert _act(career, key, "promote").status_code == 404
    assert _act(career, "a" * 64, "have_it").status_code == 404
    assert _rows(career, CareerGapThemes) == []


def test_triage_needs_csrf(career, gap_rater):
    gap_rater.by_title = {"T-C": {"reqs": [("Some skill", "not_met")]}}
    _job(career, "T-C")
    key = _key(career, "Some skill")
    response = career.post(
        f"{GAPS}/{key}/have_it",
        data={"csrf_token": "wrong"},
        headers=JSON,
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert _rows(career, CareerGapThemes) == []


def test_another_user_cannot_see_or_triage_my_gaps(career, gap_rater):
    gap_rater.by_title = {"T-P": {"reqs": [("Private requirement", "not_met")]}}
    _job(career, "T-P")
    key = _key(career, "Private requirement")
    other = create_user(career, roles={"career": True})
    login_as(career, other, roles={"career": True})
    assert "Private requirement" not in _page(career)
    assert _act(career, key, "have_it").status_code == 404
    assert _rows(career, CareerGapThemes) == []


def test_gaps_page_is_404_with_the_module_off(career, monkeypatch):
    monkeypatch.setattr(settings, "career_enabled", False)
    assert career.get(GAPS, headers=JSON).status_code == 404


def test_nav_links_to_fit_gaps(career):
    assert 'href="/career/gaps"' in career.get("/career").text
