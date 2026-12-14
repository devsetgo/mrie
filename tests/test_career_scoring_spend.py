# -*- coding: utf-8 -*-
"""Tests for the career spend gate, deterministic scoring, the qualification
schema and the career settings."""

import asyncio
import copy
import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import Select, insert

from src.db_tables import CareerAccounts, CareerUsageLedger
from src.functions.career import scoring, spend
from src.functions.career.policy_domain import FIT_DIMENSIONS, SearchPolicyV1
from src.functions.career.profile_domain import CareerProfileV1
from src.functions.career.qualification_schema import (
    QualificationOutput,
    evidence_problems,
)
from src.functions.module_access import ModuleUser
from src.resources import db_ops
from src.settings import ModelPrice, Settings, settings
from tests.helpers import create_user

PRICE = ModelPrice(input_per_mtok=1.0, output_per_mtok=10.0)


# ---------------------------------------------------------------- helpers


@pytest.fixture
def ai_on(monkeypatch):
    monkeypatch.setattr(settings, "career_ai_enabled", True)
    monkeypatch.setattr(settings, "career_qualification_model", "test-model")
    monkeypatch.setattr(settings, "openai_model_prices", {"test-model": PRICE})
    monkeypatch.setattr(settings, "career_max_output_tokens", 1000)


def mu(user_id, admin=False):
    return ModuleUser(user_id=user_id, is_admin=admin, timezone=None)


def rows(client):
    return client.portal.call(db_ops.read_query, Select(CareerUsageLedger))


def reserve(client, user, chars=3000):
    return client.portal.call(spend.reserve, user, "qualification", chars)


def refusal(client, user, chars=3000):
    with pytest.raises(spend.SpendRefused) as exc:
        reserve(client, user, chars)
    return exc.value.reason


def set_account(client, user_id, **values):
    client.portal.call(
        db_ops.execute_one,
        insert(CareerAccounts).values(
            pkid=str(uuid.uuid4()),
            user_id=user_id,
            ai_paused=values.pop("ai_paused", False),
            search_paused=False,
            **values,
        ),
    )


def daily(monkeypatch, usd):
    monkeypatch.setattr(settings, "career_daily_ai_budget_usd", usd)


# ------------------------------------------------------------------ spend


def test_reserve_amount_and_row(client, ai_on):
    uid = create_user(client)
    res = reserve(client, mu(uid))
    assert res.reserved_micros == 11000
    (row,) = rows(client)
    assert row.status == "reserved"
    assert row.reserved_micros == 11000


def test_refused_ai_disabled(client, ai_on, monkeypatch):
    monkeypatch.setattr(settings, "career_ai_enabled", False)
    assert refusal(client, mu(create_user(client))) == spend.Refusal.AI_DISABLED
    assert rows(client) == []


def test_refused_no_model(client, ai_on, monkeypatch):
    monkeypatch.setattr(settings, "career_qualification_model", None)
    assert refusal(client, mu(create_user(client))) == spend.Refusal.NO_MODEL
    assert rows(client) == []


def test_refused_no_price(client, ai_on, monkeypatch):
    monkeypatch.setattr(settings, "openai_model_prices", {})
    assert refusal(client, mu(create_user(client))) == spend.Refusal.NO_PRICE
    assert rows(client) == []


def test_paused_user_refused_but_admin_not(client, ai_on):
    uid = create_user(client)
    set_account(client, uid, ai_paused=True)
    assert refusal(client, mu(uid)) == spend.Refusal.USER_PAUSED
    assert rows(client) == []
    reserve(client, mu(uid, admin=True))
    assert len(rows(client)) == 1


@pytest.mark.parametrize("admin", [False, True])
def test_site_daily_cap(client, ai_on, monkeypatch, admin):
    daily(monkeypatch, 0.05)
    user = mu(create_user(client), admin)
    for _ in range(4):
        reserve(client, user)
    assert refusal(client, user) == spend.Refusal.SITE_DAILY_BUDGET
    found = rows(client)
    assert len(found) == 4
    assert {r.status for r in found} == {"reserved"}


def test_site_monthly_cap(client, ai_on, monkeypatch):
    daily(monkeypatch, 100)
    monkeypatch.setattr(settings, "career_monthly_ai_budget_usd", 0.03)
    # Admin: a non-admin's default per-user cap equals the site cap and is
    # reported first (USER_BUDGET), so the site reason shows only for admins.
    user = mu(create_user(client), admin=True)
    reserve(client, user)
    reserve(client, user)
    assert refusal(client, user) == spend.Refusal.SITE_MONTHLY_BUDGET
    assert len(rows(client)) == 2


def test_per_user_cap_and_other_user_unaffected(client, ai_on):
    capped = create_user(client)
    other = create_user(client)
    set_account(client, capped, monthly_ai_budget_micros=20000)
    reserve(client, mu(capped))
    assert refusal(client, mu(capped)) == spend.Refusal.USER_BUDGET
    reserve(client, mu(other))
    assert len(rows(client)) == 2


def test_admin_ignores_user_cap(client, ai_on):
    uid = create_user(client, is_admin=True)
    set_account(client, uid, monthly_ai_budget_micros=20000)
    admin = mu(uid, admin=True)
    reserve(client, admin)
    reserve(client, admin)
    assert len(rows(client)) == 2


def test_settle_sets_actual_and_frees_room(client, ai_on, monkeypatch):
    daily(monkeypatch, 0.05)
    user = mu(create_user(client))
    held = [reserve(client, user) for _ in range(4)]
    assert refusal(client, user) == spend.Refusal.SITE_DAILY_BUDGET
    actual = client.portal.call(spend.settle, held[0], 900, 200)
    assert actual == 2900
    row = next(r for r in rows(client) if r.pkid == held[0].pkid)
    assert row.status == "settled"
    assert row.actual_micros == 2900
    assert row.input_tokens == 900
    assert row.output_tokens == 200
    # 33000 + 2900 + 11000 = 46900 <= 50000: room freed by the settle.
    reserve(client, user)
    assert len(rows(client)) == 5


def test_release_stops_counting(client, ai_on, monkeypatch):
    daily(monkeypatch, 0.05)
    user = mu(create_user(client))
    held = [reserve(client, user) for _ in range(4)]
    client.portal.call(spend.release, held[1], "boom")
    row = next(r for r in rows(client) if r.pkid == held[1].pkid)
    assert row.status == "released"
    assert row.error_code == "boom"
    reserve(client, user)


def test_settle_release_touch_only_own_row(client, ai_on):
    a, b = create_user(client), create_user(client)
    ra, rb = reserve(client, mu(a)), reserve(client, mu(b))
    client.portal.call(spend.settle, ra, 100, 100)
    by_id = {r.pkid: r for r in rows(client)}
    assert by_id[ra.pkid].status == "settled"
    assert by_id[rb.pkid].status == "reserved"
    client.portal.call(spend.release, rb, "x")
    by_id = {r.pkid: r for r in rows(client)}
    assert by_id[ra.pkid].status == "settled"
    assert by_id[rb.pkid].status == "released"


def test_concurrent_reservations_respect_cap(client, ai_on, monkeypatch):
    daily(monkeypatch, 0.044)
    user = mu(create_user(client))

    async def burst():
        return await asyncio.gather(
            *[spend.reserve(user, "qualification", 3000) for _ in range(10)],
            return_exceptions=True,
        )

    results = client.portal.call(burst)
    ok = [r for r in results if isinstance(r, spend.Reservation)]
    refused = [r for r in results if isinstance(r, spend.SpendRefused)]
    assert len(ok) == 4
    assert len(refused) == 6
    assert len(rows(client)) == 4


def test_spend_math():
    assert spend.cost_micros(PRICE, 900, 200) == 2900
    assert (
        spend.cost_micros(ModelPrice(input_per_mtok=0.1, output_per_mtok=0), 1, 0) == 1
    )
    assert spend.usd_to_micros(0.05) == 50000
    assert spend.estimate_tokens(3001) == 1001
    assert spend.estimate_tokens(3000) == 1000
    assert spend.estimate_tokens(-5) == 0


# --------------------------------------------------------------- settings


def test_blank_model_is_none():
    assert Settings(career_qualification_model="  ").career_qualification_model is None


def test_model_prices_from_env(monkeypatch):
    monkeypatch.setenv(
        "CAREER_MODEL_PRICES",
        '{"m": {"input_per_mtok": 1.25, "output_per_mtok": 10}}',
    )
    prices = Settings().openai_model_prices
    assert prices["m"] == ModelPrice(input_per_mtok=1.25, output_per_mtok=10)


def test_negative_price_rejected():
    with pytest.raises(ValidationError):
        ModelPrice(input_per_mtok=-1, output_per_mtok=1)
    with pytest.raises(ValidationError):
        Settings(
            career_model_prices={"m": {"input_per_mtok": 1, "output_per_mtok": -2}}
        )


def test_career_defaults(monkeypatch):
    for name in (
        "CAREER_MONTHLY_AI_BUDGET_USD",
        "CAREER_DAILY_AI_BUDGET_USD",
        "CAREER_QUALIFICATION_MODEL",
        "CAREER_EXTRACTION_MODEL",
        "CAREER_TRIAGE_MODEL",
        "CAREER_DISCOVERY_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    s = Settings(_env_file=None, phrase="p", salt="s")
    assert s.career_monthly_ai_budget_usd == 30.0
    assert s.career_daily_ai_budget_usd == 3.0
    assert s.career_qualification_model is None
    assert s.career_extraction_model is None
    assert s.career_triage_model is None
    assert s.career_discovery_model is None


# ----------------------------------------------------- qualification data


def scope_value():
    return {"value": None, "evidence_ids": []}


def valid_dict(**over):
    data = {
        "schema_version": "1.0",
        "summary": "A short summary.",
        "job_requirements": {
            "education": {
                "classification": "any_degree",
                "required_discipline": None,
                "candidate_meets": "met",
                "evidence_ids": [],
            },
            "work_authorization": {"requirement": "not_stated", "evidence_ids": []},
            "mandatory_requirements": [],
        },
        "scope": {
            "team_size": scope_value(),
            "manages_managers": scope_value(),
            "reports_to": scope_value(),
            "budget_authority": scope_value(),
            "strategic_authority": scope_value(),
            "business_breadth": scope_value(),
            "relative_level": "comparable",
            "relative_level_rationale": "Similar level.",
        },
        "dimensions": [
            {
                "dimension": name,
                "match": 3,
                "confidence": "medium",
                "job_evidence_ids": ["j1"],
                "profile_fact_ids": [],
                "rationale": "Because.",
            }
            for name in FIT_DIMENSIONS
        ],
        "differentiators": [],
        "barriers": [],
        "questions": [],
        "confidence": "medium",
        "recommended_review": "apply",
        "resume_variant_suggestion": None,
    }
    data.update(over)
    return data


def make(**over):
    return QualificationOutput.model_validate(valid_dict(**over))


def with_req(**req):
    """Output whose job_requirements parts are replaced."""
    data = valid_dict()
    for key, value in req.items():
        if key == "mandatory_requirements":
            data["job_requirements"][key] = value
        else:
            data["job_requirements"][key].update(value)
    return QualificationOutput.model_validate(data)


def ratings(values):
    data = valid_dict()
    for d, v in zip(data["dimensions"], values, strict=True):
        d["match"] = v
    return QualificationOutput.model_validate(data)


def test_valid_output_parses():
    assert make().schema_version == "1.0"


def test_extra_keys_rejected_everywhere():
    top = valid_dict()
    top["extra"] = 1
    nested_variants = []
    for path in (
        ("job_requirements",),
        ("job_requirements", "education"),
        ("job_requirements", "work_authorization"),
        ("scope",),
        ("scope", "team_size"),
        ("dimensions", 0),
    ):
        data = copy.deepcopy(valid_dict())
        target = data
        for part in path:
            target = target[part]
        target["extra"] = 1
        nested_variants.append(data)
    for data in [top, *nested_variants]:
        with pytest.raises(ValidationError):
            QualificationOutput.model_validate(data)


@pytest.mark.parametrize("bad", [5, -1])
def test_dimension_match_range(bad):
    data = valid_dict()
    data["dimensions"][0]["match"] = bad
    with pytest.raises(ValidationError):
        QualificationOutput.model_validate(data)


def test_too_few_dimensions_and_long_summary():
    data = valid_dict()
    data["dimensions"] = data["dimensions"][:5]
    with pytest.raises(ValidationError):
        QualificationOutput.model_validate(data)
    # Over-long prose is clipped, not rejected (qualification_schema._clipped).
    clipped = QualificationOutput.model_validate(valid_dict(summary="x" * 601))
    assert len(clipped.summary) == 600
    assert clipped.summary.endswith("\u2026")
    assert make(summary="x" * 600).summary == "x" * 600


IDS = {
    "paragraph_ids": {"j1", "j2"},
    "fact_ids": {"f-0000000a"},
    "resume_labels": {"General"},
}


def test_evidence_clean():
    assert evidence_problems(make(), **IDS) == []


def test_evidence_unknown_paragraph_everywhere():
    cases = []
    data = valid_dict()
    data["dimensions"][0]["job_evidence_ids"] = ["zz"]
    cases.append(data)
    data = valid_dict()
    data["job_requirements"]["mandatory_requirements"] = [
        {
            "requirement": "r",
            "match": "met",
            "job_evidence_ids": ["zz"],
            "profile_fact_ids": [],
            "rationale": "r",
        }
    ]
    cases.append(data)
    data = valid_dict()
    data["scope"]["team_size"] = {"value": 5, "evidence_ids": ["zz"]}
    cases.append(data)
    data = valid_dict()
    data["barriers"] = [
        {
            "claim": "c",
            "job_evidence_ids": ["zz"],
            "profile_fact_ids": [],
            "severity": "minor",
        }
    ]
    cases.append(data)
    for data in cases:
        problems = evidence_problems(QualificationOutput.model_validate(data), **IDS)
        assert any("unknown job paragraph ids" in p and "zz" in p for p in problems)


def test_evidence_unknown_fact():
    data = valid_dict()
    data["dimensions"][1]["profile_fact_ids"] = ["f-bad"]
    problems = evidence_problems(QualificationOutput.model_validate(data), **IDS)
    assert any("unknown profile fact ids" in p for p in problems)
    data["dimensions"][1]["profile_fact_ids"] = ["f-0000000a"]
    assert evidence_problems(QualificationOutput.model_validate(data), **IDS) == []


def test_evidence_repeated_dimension():
    data = valid_dict()
    data["dimensions"][5]["dimension"] = data["dimensions"][0]["dimension"]
    problems = evidence_problems(QualificationOutput.model_validate(data), **IDS)
    assert any("six dimensions" in p for p in problems)


def test_evidence_rating_without_evidence():
    data = valid_dict()
    data["dimensions"][0]["job_evidence_ids"] = []
    problems = evidence_problems(QualificationOutput.model_validate(data), **IDS)
    assert any("rated without job evidence" in p for p in problems)
    data["dimensions"][0]["match"] = None
    assert evidence_problems(QualificationOutput.model_validate(data), **IDS) == []


def test_evidence_resume_suggestion():
    problems = evidence_problems(make(resume_variant_suggestion="Other"), **IDS)
    assert any("resume suggestion" in p for p in problems)
    assert evidence_problems(make(resume_variant_suggestion="General"), **IDS) == []


# ---------------------------------------------------------------- scoring


def test_fit_spec_example():
    score = scoring.fit_score(ratings([4, 4, 4, 3, None, None]), SearchPolicyV1())
    assert (score.fit, score.coverage) == (95, 80)


def test_fit_all_none_zero_and_four():
    policy = SearchPolicyV1()
    assert scoring.fit_score(ratings([None] * 6), policy) == scoring.FitScore(None, 0)
    assert scoring.fit_score(ratings([0] * 6), policy) == scoring.FitScore(0, 100)
    assert scoring.fit_score(ratings([4] * 6), policy) == scoring.FitScore(100, 100)


def test_fit_half_up_rounding():
    policy = SearchPolicyV1.model_validate(
        {
            "fit_weights": {
                "leadership": 50,
                "technology": 50,
                "transformation": 0,
                "business_operations": 0,
                "industry_regulation": 0,
                "financial_commercial": 0,
            }
        }
    )
    score = scoring.fit_score(ratings([1, 0, None, None, None, None]), policy)
    assert score.fit == 13
    assert score.coverage == 100


def elig(output=None, profile=None, policy=None, company=None, remote_mode="unknown"):
    return scoring.eligibility(
        output or make(),
        profile or CareerProfileV1(),
        policy or SearchPolicyV1(),
        company=company,
        remote_mode=remote_mode,
    )


def policy_with(**parts):
    base = SearchPolicyV1()
    update = {}
    for key, value in parts.items():
        update[key] = getattr(base, key).model_copy(update=value)
    return base.model_copy(update=update)


def profile_with(**facts):
    base = CareerProfileV1()
    return base.model_copy(
        update={"work_eligibility": base.work_eligibility.model_copy(update=facts)}
    )


def test_eligible_when_nothing_notable():
    result = elig()
    assert result.status == "eligible"
    assert result.reasons == ()
    assert result.deprioritized is False


def test_excluded_employer_normalized():
    policy = policy_with(
        roles={"excluded_employers": ("Example Excluded Employer (fictional)",)}
    )
    result = elig(policy=policy, company="Example Excluded Employer (Fictional), Inc.")
    assert result.status == "explicit_barrier"
    assert elig(policy=policy, company="Some Other Co").status == "eligible"


def test_work_mode():
    policy = policy_with(location={"work_modes": ("remote",)})
    assert elig(policy=policy, remote_mode="onsite").status == "explicit_barrier"
    assert elig(policy=policy, remote_mode="remote").status == "eligible"
    assert elig(policy=policy, remote_mode="unknown").status == "eligible"


@pytest.mark.parametrize(
    ("action", "meets", "status", "deprio"),
    [
        ("exclude", "not_met", "explicit_barrier", False),
        ("review", "not_met", "needs_review", False),
        ("exclude", "met", "eligible", False),
        ("deprioritize", "not_met", "needs_review", True),
    ],
)
def test_degree_rules(action, meets, status, deprio):
    output = with_req(
        education={
            "classification": "technical_required_no_equivalence",
            "candidate_meets": meets,
        }
    )
    result = elig(output, policy=policy_with(degrees={"technical_required": action}))
    assert result.status == status
    assert result.deprioritized is deprio


def test_degree_ambiguous():
    output = with_req(education={"classification": "ambiguous"})
    assert elig(output).status == "needs_review"


@pytest.mark.parametrize(
    ("sponsorship", "status"),
    [("yes", "explicit_barrier"), ("unknown", "needs_review"), ("no", "eligible")],
)
def test_sponsorship_not_offered(sponsorship, status):
    output = with_req(work_authorization={"requirement": "sponsorship_not_offered"})
    result = elig(output, profile=profile_with(sponsorship_required=sponsorship))
    assert result.status == status


def test_citizenship_and_clearance_never_barriers():
    output = with_req(work_authorization={"requirement": "citizenship_required"})
    assert elig(output).status == "needs_review"
    output = with_req(work_authorization={"requirement": "clearance_required"})
    assert elig(output).status == "needs_review"
    assert (
        elig(output, profile=profile_with(security_clearance="Secret")).status
        == "eligible"
    )


def test_mandatory_not_met_is_review_only():
    output = with_req(
        mandatory_requirements=[
            {
                "requirement": "Ten years of X",
                "match": "not_met",
                "job_evidence_ids": [],
                "profile_fact_ids": [],
                "rationale": "r",
            }
        ]
    )
    result = elig(output)
    assert result.status == "needs_review"
    assert any("Ten years of X" in r for r in result.reasons)


# --------------------------------------------------------------- priority


def prio(
    fit=90,
    coverage=80,
    status="eligible",
    deprioritized=False,
    output=None,
    policy=None,
    adequate=True,
    truncated=False,
):
    return scoring.priority(
        scoring.FitScore(fit, coverage),
        scoring.EligibilityResult(status, (), deprioritized),
        policy or SearchPolicyV1(),
        output or make(),
        description_adequate=adequate,
        description_truncated=truncated,
    )


def test_priority_excluded_even_with_perfect_fit():
    assert prio(fit=100, coverage=100, status="explicit_barrier") == "excluded"


def test_priority_high_and_investigate():
    assert prio() == "high"
    assert prio(output=make(questions=["Why?"])) == "high_investigate"
    assert prio(output=make(confidence="low")) == "high_investigate"
    assert prio(status="needs_review") == "high_investigate"


def test_priority_caps_to_review():
    assert prio(deprioritized=True) == "review"
    assert prio(truncated=True) == "review"
    assert prio(adequate=False) == "review"


def test_priority_weak_or_thin_evidence():
    assert prio(fit=None, coverage=0) == "review"
    assert prio(fit=20, coverage=50) == "review"
    assert prio(fit=75) == "review"
    assert prio(fit=40) == "low"


def test_priority_custom_thresholds():
    policy = SearchPolicyV1.model_validate({"thresholds": {"high_min_fit": 95}})
    assert prio(fit=90, policy=policy) == "review"
    assert prio(fit=96, policy=policy) == "high"
