# -*- coding: utf-8 -*-
"""
The search policy wizard (pydantic-schemaforms): where and what to look
for, the hard rules, and how matches are weighted and ranked.

`policy_domain.py` maps the validated result to the stored, versioned
SearchPolicyV1. As with the profile, every step has a default so a step left
empty still passes.

No field describes the candidate's demographics: those are never ranking
inputs (spec section 6.3).

Author:
    Mike Ryan
    MIT Licensed
"""

from typing import Self

from pydantic import model_validator
from pydantic_schemaforms import Field, FormModel

from .policy_domain import FIT_DIMENSIONS, DegreeAction, RegionTier, WorkMode


class RegionForm(FormModel):
    name: str = Field(
        title="Region", min_length=1, max_length=100, examples=["Pacific Northwest"]
    )
    tier: RegionTier = Field(
        "preferred",
        title="Preference",
        ui_help_text="Only 'excluded' rules a job out. Lower priority still shows it.",
    )


class LocationStep(FormModel):
    home_base: str | None = Field(None, title="Home base", max_length=200)
    # No default here: a browser sends nothing for a checkbox group with no
    # box ticked, and a default would turn "none ticked" into "all three".
    # The step's default (PolicyForm.location) covers a step not posted at all.
    work_modes: list[WorkMode] = Field(
        title="Acceptable work modes",
        min_length=1,
        ui_element="checkbox_group",
    )
    remote_anywhere: bool = Field(
        False, title="Remote roles anywhere in the country are fine"
    )
    relocation_acceptable: bool = Field(False, title="Willing to relocate")
    relocation_note: str | None = Field(None, title="Relocation note", max_length=1000)
    travel_max_percent: int | None = Field(
        None, title="Most travel you'd accept (%)", ge=0, le=100
    )
    regions: list[RegionForm] = Field(
        default_factory=list,
        title="Regions",
        max_length=50,
        ui_add_button_label="Add a region",
        ui_item_title_template="{name}",
    )


class RolesStep(FormModel):
    role_aliases: str = Field(
        "",
        title="Role titles to look for",
        max_length=4000,
        ui_element="tags",
        ui_help_text="Titles vary between employers. Scope decides, not the title.",
    )
    responsibility_keywords: str = Field(
        "", title="Responsibilities to look for", max_length=4000, ui_element="tags"
    )
    industry_preference: str | None = Field(
        None, title="Industry preference", max_length=1000
    )
    excluded_employers: str = Field(
        "",
        title="Employers to exclude",
        max_length=4000,
        ui_element="tags",
        ui_help_text="Matched by name. Jobs there are kept but never alerted.",
    )


class EducationPolicyStep(FormModel):
    general_bachelors: DegreeAction = Field(
        "proceed", title="A bachelor's degree in any field is required"
    )
    technical_or_equivalent: DegreeAction = Field(
        "proceed_if_experience_matches",
        title="A technical degree or equivalent experience is required",
    )
    technical_preferred: DegreeAction = Field(
        "proceed", title="A technical degree is preferred"
    )
    technical_required: DegreeAction = Field(
        "review", title="A technical degree is required, no equivalence"
    )
    advanced_specialized: DegreeAction = Field(
        "deprioritize", title="An advanced or specialist credential is required"
    )


class CompensationStep(FormModel):
    currency: str = Field("USD", title="Currency", pattern=r"^[A-Z]{3}$")
    minimum_base: int | None = Field(None, title="Minimum base salary", ge=0)
    target_base: int | None = Field(None, title="Target base salary", ge=0)
    minimum_total: int | None = Field(None, title="Minimum total compensation", ge=0)
    target_total: int | None = Field(None, title="Target total compensation", ge=0)
    floor_is_hard: bool = Field(
        False,
        title="Treat the minimums as a hard rule",
        ui_help_text="Only a stated, comparable figure below it excludes a job. "
        "No salary stated is always a review, never a fail.",
    )

    @model_validator(mode="after")
    def targets_not_below_minimums(self) -> Self:
        for low, high in (
            (self.minimum_base, self.target_base),
            (self.minimum_total, self.target_total),
        ):
            if low is not None and high is not None and high < low:
                raise ValueError("A target is below its minimum.")
        return self


class ScoringStep(FormModel):
    leadership: int = Field(25, title=FIT_DIMENSIONS["leadership"][0], ge=0, le=100)
    technology: int = Field(20, title=FIT_DIMENSIONS["technology"][0], ge=0, le=100)
    transformation: int = Field(
        20, title=FIT_DIMENSIONS["transformation"][0], ge=0, le=100
    )
    business_operations: int = Field(
        15, title=FIT_DIMENSIONS["business_operations"][0], ge=0, le=100
    )
    industry_regulation: int = Field(
        10, title=FIT_DIMENSIONS["industry_regulation"][0], ge=0, le=100
    )
    financial_commercial: int = Field(
        10, title=FIT_DIMENSIONS["financial_commercial"][0], ge=0, le=100
    )
    high_min_fit: int = Field(85, title="High priority: minimum fit", ge=0, le=100)
    high_min_coverage: int = Field(
        70, title="High priority: minimum evidence coverage", ge=0, le=100
    )
    review_min_fit: int = Field(70, title="Review: minimum fit", ge=0, le=100)

    @model_validator(mode="after")
    def weights_total_100(self) -> Self:
        total = sum(getattr(self, name) for name in FIT_DIMENSIONS)
        if total != 100:
            raise ValueError(f"The six weights must add up to 100 (now {total}).")
        if self.review_min_fit > self.high_min_fit:
            raise ValueError("The review threshold is above the high-priority one.")
        return self


class PolicyForm(FormModel):
    location: LocationStep = Field(
        default_factory=lambda: LocationStep(work_modes=["onsite", "hybrid", "remote"]),
        title="Location",
        ui_step_title="Location",
    )
    roles: RolesStep = Field(
        default_factory=RolesStep, title="Roles", ui_step_title="Roles"
    )
    education: EducationPolicyStep = Field(
        default_factory=EducationPolicyStep,
        title="Degree requirements",
        ui_step_title="Degrees",
    )
    compensation: CompensationStep = Field(
        default_factory=CompensationStep,
        title="Compensation",
        ui_step_title="Compensation",
    )
    scoring: ScoringStep = Field(
        default_factory=ScoringStep,
        title="Weights and thresholds",
        ui_step_title="Scoring",
    )


WIZARD_OPTIONS = {
    "layout": "wizard",
    "wizard_options": {"save_steps": True, "review_step": True},
    "progress": True,
}
