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
    deprioritized = False

    if company:
        excluded = {normalize_company(name) for name in policy.roles.excluded_employers}
        if normalize_company(company) in excluded:
            barriers.append("Employer is on your excluded list.")

    if remote_mode in ("onsite", "hybrid", "remote") and (
        remote_mode not in policy.location.work_modes
    ):
        barriers.append(f"Work mode is {remote_mode}, which your policy rules out.")

    education = output.job_requirements.education
    rule_name = _DEGREE_RULE.get(education.classification)
    if rule_name and education.candidate_meets != "met":
        action = getattr(policy.degrees, rule_name)
        if action == "exclude":
            barriers.append("A degree requirement your policy excludes.")
        elif action == "deprioritize":
            deprioritized = True
            review.append("A degree requirement your policy deprioritizes.")
        elif action == "review" or (
            action == "proceed_if_experience_matches"
            and education.candidate_meets == "not_met"
        ):
            review.append("Check the degree requirement.")
    elif education.classification == "ambiguous":
        review.append("The degree requirement is unclear.")

    work = output.job_requirements.work_authorization.requirement
    eligibility_facts = profile.work_eligibility
    if work == "sponsorship_not_offered":
        if eligibility_facts.sponsorship_required == "yes":
            barriers.append("Sponsorship is needed and not offered.")
        elif eligibility_facts.sponsorship_required == "unknown":
            review.append("Sponsorship is not offered; check your eligibility.")
    elif work == "ordinary_authorization_required":
        if eligibility_facts.authorized_to_work == "no":
            barriers.append("Work authorization is required.")
        elif eligibility_facts.authorized_to_work == "unknown":
            review.append("Work authorization is required; check your eligibility.")
    elif work == "citizenship_required":
        # Citizenship is deliberately not stored (profile_import.py).
        review.append("Citizenship is required; check your eligibility.")
    elif work == "clearance_required":
        if not eligibility_facts.security_clearance:
            review.append("A security clearance is required.")
    elif work == "ambiguous":
        review.append("The work authorization requirement is unclear.")

    for item in output.job_requirements.mandatory_requirements:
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
