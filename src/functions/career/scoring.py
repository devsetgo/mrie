# -*- coding: utf-8 -*-
"""
Deterministic scoring (spec section 11): candidate fit and coverage,
eligibility, and priority. The model rates evidence; these rules, with the
approved search policy, decide. Nothing here calls the model, and the same
inputs always give the same result.

Version FORMULA_VERSION is stored with each assessment so a result can be
reproduced after the rules change.

Not yet applied (they need parsing that doesn't exist yet): geography
against region tiers, and compensation against the floor. Until then those
can't block or lower a job.

Author:
    Mike Ryan
    MIT Licensed
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from .opportunity_service import normalize_company
from .policy_domain import FIT_DIMENSIONS, SearchPolicyV1
from .profile_domain import CareerProfileV1
from .qualification_schema import QualificationOutput

FORMULA_VERSION = "1"

Eligibility = Literal["eligible", "needs_review", "explicit_barrier"]
Priority = Literal["high", "high_investigate", "review", "low", "excluded"]


@dataclass(frozen=True)
class FitScore:
    fit: int | None  # 0-100, None when nothing could be rated
    coverage: int  # 0-100: the weight of the dimensions that were rated


def fit_score(output: QualificationOutput, policy: SearchPolicyV1) -> FitScore:
    """
    coverage = sum of weights of rated dimensions;
    fit = round_half_up(100 * sum(weight * match / 4) / coverage).
    Unrated dimensions are left out, never counted as 0 (spec 11.2).
    """
    weights = policy.fit_weights.model_dump()
    ratings = {d.dimension: d.match for d in output.dimensions}
    coverage = 0
    weighted = Decimal(0)
    for name in FIT_DIMENSIONS:
        match = ratings.get(name)
        if match is None:
            continue
        coverage += weights[name]
        weighted += Decimal(weights[name]) * Decimal(match) / Decimal(4)
    if coverage == 0:
        return FitScore(fit=None, coverage=0)
    fit = (Decimal(100) * weighted / Decimal(coverage)).quantize(
        Decimal(1), rounding=ROUND_HALF_UP
    )
    return FitScore(fit=int(fit), coverage=coverage)


# The policy rule that applies to each kind of degree requirement.
_DEGREE_RULE = {
    "any_degree": "general_bachelors",
    "business_or_technical": "general_bachelors",
    "equivalent_experience_accepted": "technical_or_equivalent",
    "technical_preferred": "technical_preferred",
    "technical_required_no_equivalence": "technical_required",
    "advanced_specialized_required": "advanced_specialized",
}


@dataclass(frozen=True)
class EligibilityResult:
    status: Eligibility
    reasons: tuple[str, ...]
    # The degree rule said "deprioritize": not a barrier, but caps priority.
    deprioritized: bool = False


# work-authorization requirement -> (profile field, value that is a barrier,
# barrier message, message when that field is unknown)
_AUTH_RULES = {
    "sponsorship_not_offered": (
        "sponsorship_required",
        "yes",
        "Sponsorship is needed and not offered.",
        "Sponsorship is not offered; check your eligibility.",
    ),
    "ordinary_authorization_required": (
        "authorized_to_work",
        "no",
        "Work authorization is required.",
        "Work authorization is required; check your eligibility.",
    ),
}


def _degree_findings(
    education, policy: SearchPolicyV1, barriers: list[str], review: list[str]
) -> bool:
    """Adds degree findings; returns whether the job is deprioritized."""
    rule_name = _DEGREE_RULE.get(education.classification)
    if not rule_name or education.candidate_meets == "met":
        if education.classification == "ambiguous":
            review.append("The degree requirement is unclear.")
        return False
    action = getattr(policy.degrees, rule_name)
    if action == "exclude":
        barriers.append("A degree requirement your policy excludes.")
    elif action == "deprioritize":
        review.append("A degree requirement your policy deprioritizes.")
        return True
    elif action == "review" or (
        action == "proceed_if_experience_matches"
        and education.candidate_meets == "not_met"
    ):
        review.append("Check the degree requirement.")
    return False


def _authorization_findings(
    work: str, facts, barriers: list[str], review: list[str]
) -> None:
    rule = _AUTH_RULES.get(work)
    if rule:
        field_name, barrier_value, barrier_msg, unknown_msg = rule
        answer = getattr(facts, field_name)
        if answer == barrier_value:
            barriers.append(barrier_msg)
        elif answer == "unknown":
            review.append(unknown_msg)
    elif work == "citizenship_required":
        # Citizenship is deliberately not stored (profile_import.py).
        review.append("Citizenship is required; check your eligibility.")
    elif work == "clearance_required":
        if not facts.security_clearance:
            review.append("A security clearance is required.")
    elif work == "ambiguous":
        review.append("The work authorization requirement is unclear.")


def eligibility(
    output: QualificationOutput,
    profile: CareerProfileV1,
    policy: SearchPolicyV1,
    *,
    company: str | None,
    remote_mode: str,
) -> EligibilityResult:
    """
    Only explicit, policy-defined rules make a barrier (spec 11.1): an
    excluded employer, a work mode the policy rules out, a degree rule set to
    "exclude", or sponsorship needed where it isn't offered. Unknowns and
    the model's own "not met" calls are a review, never a rejection.
    """
    barriers: list[str] = []
    review: list[str] = []

    if company:
        excluded = {normalize_company(name) for name in policy.roles.excluded_employers}
        if normalize_company(company) in excluded:
            barriers.append("Employer is on your excluded list.")

    if remote_mode in ("onsite", "hybrid", "remote") and (
        remote_mode not in policy.location.work_modes
    ):
        barriers.append(f"Work mode is {remote_mode}, which your policy rules out.")

    requirements = output.job_requirements
    deprioritized = _degree_findings(requirements.education, policy, barriers, review)
    _authorization_findings(
        requirements.work_authorization.requirement,
        profile.work_eligibility,
        barriers,
        review,
    )

    for item in requirements.mandatory_requirements:
        if item.match == "not_met":
            review.append(f"Requirement possibly not met: {item.requirement[:120]}")

    if barriers:
        return EligibilityResult(
            "explicit_barrier", tuple(barriers + review), deprioritized
        )
    if review:
        return EligibilityResult("needs_review", tuple(review), deprioritized)
    return EligibilityResult("eligible", (), deprioritized)


def priority(
    score: FitScore,
    result: EligibilityResult,
    policy: SearchPolicyV1,
    output: QualificationOutput,
    *,
    description_adequate: bool,
    description_truncated: bool,
) -> Priority:
    """
    excluded: an explicit barrier (the job is kept, with its reasons).
    high: fit and coverage at the policy's thresholds, a full description,
      nothing to review; "high_investigate" if there are open questions or
      the model's confidence is low.
    review: fit at the review threshold, or not enough evidence to judge.
    low: enough evidence of a weak fit.
    """
    t = policy.thresholds
    if result.status == "explicit_barrier":
        return "excluded"
    strong = (
        score.fit is not None
        and score.fit >= t.high_min_fit
        and score.coverage >= t.high_min_coverage
    )
    if strong and description_adequate and not description_truncated:
        if result.deprioritized:
            return "review"
        if (
            result.status == "needs_review"
            or output.questions
            or output.confidence == "low"
        ):
            return "high_investigate"
        return "high"
    if score.fit is None or score.coverage < t.high_min_coverage:
        return "review"  # not enough evidence to call it weak
    if score.fit >= t.review_min_fit or strong:
        return "review"
    return "low"
