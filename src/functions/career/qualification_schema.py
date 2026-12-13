# -*- coding: utf-8 -*-
"""
The qualification output contract (spec section 10.3) and the check that
every evidence ID it cites was actually supplied.

The model's answer is advisory structured data. It never sets eligibility,
priority or review state: scoring.py derives those deterministically from
this output plus the approved policy. An answer that cites an ID it wasn't
given is rejected, not repaired (spec: persist outputs only after
validation).

Deviation from the spec's example: `education.candidate_meets` says whether
the candidate meets the stated requirement, so the degree policy applies
only when they don't.

Author:
    Mike Ryan
    MIT Licensed
"""

from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

SCHEMA_VERSION = "1.0"
_IDS = Field(default_factory=list, max_length=20)


def _clipped(limit: int) -> BeforeValidator:
    """
    Cuts free text to `limit` characters, ending in "...". The API schema
    carries no maxLength (qualification.WIRE_SCHEMA), so the model doesn't
    know the limit: a long posting drew rationales just over it, and
    rejecting those failed every billed retry the same way. The prose is
    advisory; IDs, enums and ratings stay strictly validated.
    """

    def clip(value):
        if isinstance(value, str) and len(value) > limit:
            return value[: limit - 1].rstrip() + "\u2026"
        return value

    return BeforeValidator(clip)


ShortText = Annotated[str, _clipped(500), Field(max_length=500)]
SummaryText = Annotated[str, _clipped(600), Field(max_length=600)]

Confidence = Literal["high", "medium", "low"]
Dimension = Literal[
    "leadership",
    "technology",
    "transformation",
    "business_operations",
    "industry_regulation",
    "financial_commercial",
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EducationRequirement(_Strict):
    classification: Literal[
        "any_degree",
        "technical_required_no_equivalence",
        "equivalent_experience_accepted",
        "technical_preferred",
        "business_or_technical",
        "advanced_specialized_required",
        "not_stated",
        "ambiguous",
    ]
    required_discipline: ShortText | None
    candidate_meets: Literal["met", "not_met", "unknown"]
    evidence_ids: list[str] = _IDS


class WorkAuthorizationRequirement(_Strict):
    requirement: Literal[
        "not_stated",
        "ordinary_authorization_required",
        "sponsorship_available",
        "sponsorship_not_offered",
        "citizenship_required",
        "clearance_required",
        "ambiguous",
    ]
    evidence_ids: list[str] = _IDS


class MandatoryRequirement(_Strict):
    requirement: ShortText
    match: Literal["met", "partially_met", "not_met", "unknown"]
    job_evidence_ids: list[str] = _IDS
    profile_fact_ids: list[str] = _IDS
    rationale: ShortText


class JobRequirements(_Strict):
    education: EducationRequirement
    work_authorization: WorkAuthorizationRequirement
    mandatory_requirements: list[MandatoryRequirement] = Field(max_length=30)


class ScopeValue(_Strict):
    value: str | int | bool | None
    evidence_ids: list[str] = _IDS


class Scope(_Strict):
    team_size: ScopeValue
    manages_managers: ScopeValue
    reports_to: ScopeValue
    budget_authority: ScopeValue
    strategic_authority: ScopeValue
    business_breadth: ScopeValue
    relative_level: Literal["advancement", "comparable", "reduced", "uncertain"]
    relative_level_rationale: ShortText


class DimensionRating(_Strict):
    dimension: Dimension
    # 0 explicit mismatch .. 4 very strong; None = not enough evidence.
    match: int | None = Field(ge=0, le=4)
    confidence: Confidence
    job_evidence_ids: list[str] = _IDS
    profile_fact_ids: list[str] = _IDS
    rationale: ShortText


class Claim(_Strict):
    claim: ShortText
    job_evidence_ids: list[str] = _IDS
    profile_fact_ids: list[str] = _IDS


class Barrier(Claim):
    severity: Literal["blocker", "review", "minor"]


class QualificationOutput(_Strict):
    schema_version: Literal["1.0"]
    summary: SummaryText
    job_requirements: JobRequirements
    scope: Scope
    dimensions: list[DimensionRating] = Field(min_length=6, max_length=6)
    differentiators: list[Claim] = Field(max_length=10)
    barriers: list[Barrier] = Field(max_length=10)
    questions: list[ShortText] = Field(max_length=10)
    confidence: Confidence
    recommended_review: Literal["apply", "investigate", "deprioritize"]
    # An approved résumé's label, or None; never generated content.
    resume_variant_suggestion: str | None = Field(max_length=100)


def _cited(output: QualificationOutput) -> tuple[set[str], set[str]]:
    """(job paragraph IDs, profile fact IDs) the answer cites."""
    job: set[str] = set()
    facts: set[str] = set()
    req = output.job_requirements
    job |= set(req.education.evidence_ids) | set(req.work_authorization.evidence_ids)
    for item in req.mandatory_requirements:
        job |= set(item.job_evidence_ids)
        facts |= set(item.profile_fact_ids)
    for value in (
        output.scope.team_size,
        output.scope.manages_managers,
        output.scope.reports_to,
        output.scope.budget_authority,
        output.scope.strategic_authority,
        output.scope.business_breadth,
    ):
        job |= set(value.evidence_ids)
    for item in [*output.dimensions, *output.differentiators, *output.barriers]:
        job |= set(item.job_evidence_ids)
        facts |= set(item.profile_fact_ids)
    return job, facts


def evidence_problems(
    output: QualificationOutput,
    paragraph_ids: set[str],
    fact_ids: set[str],
    resume_labels: set[str],
) -> list[str]:
    """
    Every reason to reject the answer: an ID it wasn't given, a repeated or
    missing dimension, a rating with no evidence, or a résumé label that
    isn't an approved one. Empty means it passed.
    """
    problems = []
    job, facts = _cited(output)
    if unknown := sorted(job - paragraph_ids):
        problems.append(f"unknown job paragraph ids: {', '.join(unknown[:5])}")
    if unknown := sorted(facts - fact_ids):
        problems.append(f"unknown profile fact ids: {', '.join(unknown[:5])}")
    names = [d.dimension for d in output.dimensions]
    if len(set(names)) != 6:
        problems.append("each of the six dimensions must appear exactly once")
    for d in output.dimensions:
        # A rating needs support (spec 11.2: evidence must support each
        # non-null rating). A 0 (explicit mismatch) still cites the job text.
        if d.match is not None and not d.job_evidence_ids:
            problems.append(f"{d.dimension}: rated without job evidence")
    suggestion = output.resume_variant_suggestion
    if suggestion is not None and suggestion not in resume_labels:
        problems.append("resume suggestion is not an approved résumé")
    return problems
