# -*- coding: utf-8 -*-
"""
Career search policy (E1c): the stored contract, its form rules (weights
total 100, thresholds, compensation, work modes), the seed import, and the
routes it shares with the profile, with per-user isolation.

Synthetic data only: docs/career/SAMPLE_CAREER_PROFILE_SEED.yaml.
"""

import pathlib
import re

import pytest
from pydantic import ValidationError
from sqlalchemy import Select

from src.db_tables import (
    CareerPolicies,
    CareerPolicyVersions,
    CareerProfiles,
    CareerProfileVersions,
)
from src.functions.career.policy_domain import (
    FitWeights,
    content_hash,
    policy_from_form,
    policy_to_form,
)
from src.functions.career.policy_forms import (
    CompensationStep,
    LocationStep,
    PolicyForm,
    ScoringStep,
)
from src.functions.career.policy_import import PolicyImportError, import_policy
from src.resources import db_ops
from src.settings import settings
from tests.helpers import create_user, login_as

SEED = pathlib.Path("docs/career/SAMPLE_CAREER_PROFILE_SEED.yaml").read_text()
CSRF_RE = re.compile(r'name="csrf_token"[^>]*value="([^"]+)"')
HASH_RE = re.compile(r'name="draft_hash" value="([0-9a-f]{64})"')
JSON = {"Accept": "application/json"}


@pytest.fixture
def career_on(monkeypatch):
    monkeypatch.setattr(settings, "career_enabled", True)


# --- form rules and the stored contract ---------------------------------------


def test_default_weights_total_100():
    assert ScoringStep().leadership == 25
    assert sum(FitWeights().model_dump().values()) == 100


def test_weights_not_totalling_100_are_refused():
    with pytest.raises(ValidationError, match="add up to 100 \\(now 90\\)"):
        ScoringStep(leadership=15)
    with pytest.raises(ValidationError, match="total 100"):
        FitWeights(leadership=15)


def test_review_threshold_above_high_is_refused():
    with pytest.raises(ValidationError, match="review threshold"):
        ScoringStep(review_min_fit=90, high_min_fit=85)


def test_compensation_target_below_minimum_is_refused():
    with pytest.raises(ValidationError, match="below its minimum"):
        CompensationStep(minimum_base=150000, target_base=140000)
    # Unknown on either side is fine.
    CompensationStep(minimum_base=150000)


def test_at_least_one_work_mode():
    with pytest.raises(ValidationError):
        LocationStep(work_modes=[])
    # A step that isn't posted at all gets all three.
    assert PolicyForm().location.work_modes == ["onsite", "hybrid", "remote"]


def test_policy_round_trip_is_stable():
    policy = import_policy(SEED).policy
    again = policy_from_form(policy_to_form(policy))
    assert content_hash(again) == content_hash(policy)


def test_compensation_is_stored_in_minor_units():
    data = PolicyForm(
        compensation=CompensationStep(minimum_base=165000, target_base=200000)
    ).model_dump()
    policy = policy_from_form(data)
    assert policy.compensation.minimum_base_minor == 16_500_000
    assert policy_to_form(policy)["compensation"]["minimum_base"] == 165000


# --- import -----------------------------------------------------------------


def test_seed_policy_imports():
    result = import_policy(SEED)
    policy = result.policy
    tiers = {r.name: r.tier for r in policy.location.regions}
    assert tiers["Upper Midwest"] == "preferred"
    assert tiers["Mid-Atlantic"] == "selective"
    # Lower priority is not an exclusion unless the seed says so (AC-38).
    assert tiers["Southwest"] == "lower_priority"
    assert policy.location.travel_max_percent == 20
    assert policy.location.remote_anywhere is True
    assert policy.compensation.minimum_base_minor == 16_500_000
    assert policy.fit_weights.technology == 25
    assert policy.thresholds.high_min_fit == 82
    assert policy.degrees.technical_required == "review"
    assert policy.degrees.advanced_specialized == "deprioritize"
    assert policy.roles.excluded_employers == ("Example Excluded Employer (fictional)",)
    assert "profile" in result.ignored
    assert (
        "search_policy.proposed_defaults_not_approved.monthly_ai_budget_usd"
        in result.ignored
    )


def test_hard_lower_priority_becomes_excluded():
    text = SEED.replace(
        "lower_priority_is_hard_exclusion: false",
        "lower_priority_is_hard_exclusion: true",
    )
    tiers = {r.name: r.tier for r in import_policy(text).policy.location.regions}
    assert tiers["Southwest"] == "excluded"


def test_seed_weights_must_total_100():
    text = SEED.replace(
        "leadership: 25\n    technology: 25", "leadership: 15\n    technology: 25"
    )
    with pytest.raises(PolicyImportError, match="add up to 100"):
        import_policy(text)


def test_file_without_a_policy_section():
    with pytest.raises(PolicyImportError, match="no search_policy section"):
        import_policy('schema_version: "draft-1.0"\nprofile: {}')


# --- routes -----------------------------------------------------------------


def _token(client, slug="policy") -> str:
    return CSRF_RE.search(client.get(f"/career/{slug}/import").text).group(1)


def _import(client, slug="policy", replace=False):
    data = {"csrf_token": _token(client, slug), "seed_text": SEED}
    if replace:
        data["replace_draft"] = "on"
    return client.post(f"/career/{slug}/import", data=data, follow_redirects=False)


def _approve(client, slug="policy", draft_hash=None):
    if draft_hash is None:
        draft_hash = HASH_RE.search(client.get(f"/career/{slug}").text).group(1)
    return client.post(
        f"/career/{slug}/approve",
        data={"csrf_token": _token(client, slug), "draft_hash": draft_hash},
        follow_redirects=False,
    )


def _rows(client, table, user_id):
    return client.portal.call(
        db_ops.read_query, Select(table).where(table.user_id == user_id)
    )


def _admin_id(client):
    from src.db_tables import Users

    users = client.portal.call(
        db_ops.read_query, Select(Users).where(Users.is_admin.is_(True))
    )
    return users[0].pkid


def test_policy_import_then_approve(logged_in_client, career_on):
    assert (
        "No approved search policy yet" in logged_in_client.get("/career/policy").text
    )
    assert (
        _import(logged_in_client).headers["location"] == "/career/policy?msg=imported"
    )
    page = logged_in_client.get("/career/policy").text
    assert "Upper Midwest" in page
    assert (
        _approve(logged_in_client).headers["location"] == "/career/policy?msg=approved"
    )
    page = logged_in_client.get("/career/policy").text
    assert "Approved search policy</strong>, version 1" in page


def test_policy_and_profile_are_versioned_separately(logged_in_client, career_on):
    _import(logged_in_client)
    _approve(logged_in_client)
    admin = _admin_id(logged_in_client)
    assert len(_rows(logged_in_client, CareerPolicyVersions, admin)) == 1
    assert _rows(logged_in_client, CareerProfileVersions, admin) == []
    page = logged_in_client.get("/career").text
    assert "Search policy" in page
    assert "Approved, version 1." in page


def test_policy_draft_is_encrypted_at_rest(logged_in_client, career_on):
    _import(logged_in_client)
    (row,) = _rows(logged_in_client, CareerPolicies, _admin_id(logged_in_client))
    assert b"Upper Midwest" not in row.encrypted_draft


def test_policy_wizard_rejects_weights_not_totalling_100(logged_in_client, career_on):
    html = logged_in_client.get("/career/policy/edit").text
    token = CSRF_RE.search(html).group(1)
    for number in range(4):
        logged_in_client.post(
            "/career/policy/edit",
            data={"csrf_token": token, "_sf_wizard_step": str(number)},
        )
    response = logged_in_client.post(
        "/career/policy/edit",
        data={
            "csrf_token": token,
            "_sf_wizard_step": "4",
            "scoring.leadership": "30",
            "scoring.technology": "20",
            "scoring.transformation": "20",
            "scoring.business_operations": "15",
            "scoring.industry_regulation": "10",
            "scoring.financial_commercial": "10",
            "scoring.high_min_fit": "85",
            "scoring.high_min_coverage": "70",
            "scoring.review_min_fit": "70",
        },
    )
    assert response.status_code == 200
    assert "must add up to 100 (now 105)" in response.text


def test_policy_wizard_with_defaults_saves_a_draft(logged_in_client, career_on):
    html = logged_in_client.get("/career/policy/edit").text
    for number in range(5):
        response = logged_in_client.post(
            "/career/policy/edit",
            data={
                "csrf_token": CSRF_RE.search(html).group(1),
                "_sf_wizard_step": str(number),
            },
            follow_redirects=False,
        )
        assert response.status_code == 200, number
        html = response.text
    response = logged_in_client.post(
        "/career/policy/edit",
        data={"csrf_token": CSRF_RE.search(html).group(1), "_sf_wizard_step": "5"},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/career/policy?msg=saved"


def test_unticking_every_work_mode_is_an_error(logged_in_client, career_on):
    html = logged_in_client.get("/career/policy/edit").text
    response = logged_in_client.post(
        "/career/policy/edit",
        data={
            "csrf_token": CSRF_RE.search(html).group(1),
            "_sf_wizard_step": "0",
            # What a browser sends with every work-mode box unticked.
            "location.home_base": "",
            "location.relocation_note": "",
        },
    )
    assert response.status_code == 200
    assert "Field required" in response.text


# --- shared behaviour, both documents ------------------------------------------


@pytest.mark.parametrize("slug", ["profile", "policy"])
@pytest.mark.parametrize("action", ["import", "approve", "discard", "edit"])
def test_document_posts_need_the_csrf_token(logged_in_client, career_on, slug, action):
    logged_in_client.get(f"/career/{slug}")
    response = logged_in_client.post(
        f"/career/{slug}/{action}", data={"draft_hash": "x"}, headers=JSON
    )
    assert response.status_code == 403


@pytest.mark.parametrize("slug", ["profile", "policy"])
@pytest.mark.parametrize("suffix", ["", "/edit", "/import"])
def test_document_pages_are_404_without_career_access(client, career_on, slug, suffix):
    login_as(client, create_user(client))
    assert client.get(f"/career/{slug}{suffix}", headers=JSON).status_code == 404


@pytest.mark.parametrize("slug", ["profile", "policy"])
def test_another_user_sees_none_of_the_document(logged_in_client, career_on, slug):
    _import(logged_in_client, slug)
    _approve(logged_in_client, slug)
    _import(logged_in_client, slug, replace=True)
    admin = _admin_id(logged_in_client)

    other = create_user(logged_in_client, roles={"career": True})
    login_as(logged_in_client, other, roles={"career": True})
    page = logged_in_client.get(f"/career/{slug}").text
    assert "Approve this draft" not in page
    assert "</strong>, version" not in page
    assert "Upper Midwest" not in page
    assert "Alder Vale" not in page
    edit = logged_in_client.get(f"/career/{slug}/edit").text
    assert "Upper Midwest" not in edit
    assert "Alder Vale" not in edit

    assert (
        _approve(logged_in_client, slug, draft_hash="0" * 64).headers["location"]
        == f"/career/{slug}?msg=no_draft"
    )
    logged_in_client.post(
        f"/career/{slug}/discard", data={"csrf_token": _token(logged_in_client, slug)}
    )
    # The admin's draft and version are untouched.
    table = CareerPolicies if slug == "policy" else CareerProfiles
    (row,) = _rows(logged_in_client, table, admin)
    assert row.encrypted_draft is not None
    assert _rows(logged_in_client, CareerPolicyVersions, other) == []
    assert _rows(logged_in_client, CareerProfileVersions, other) == []
