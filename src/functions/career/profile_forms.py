# -*- coding: utf-8 -*-
"""
The career profile wizard (pydantic-schemaforms).

Five steps, one nested FormModel each: basics, employment, leadership and
finance, education, skills. `profile_domain.py` maps the validated result to
the stored, versioned CareerProfileV1. Keep this file about the form (labels,
widgets, limits) and that one about the stored contract.

Limits are Field() constraints, so the server enforces them; ui_options only
affect the browser. Unknown is None, never 0 (spec section 6.1).

Author:
    Mike Ryan
    MIT Licensed
"""

from typing import Literal, Self

from pydantic import model_validator
from pydantic_schemaforms import Field, FormModel

MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"
FACT_ID_PATTERN = r"^f-[0-9a-f]{8}$"
YesNoUnknown = Literal["unknown", "yes", "no"]
Verification = Literal["owner_confirmed", "imported", "unverified"]

MAX_FACTS_PER_ROLE = 40
MAX_ROLES = 30


class FactForm(FormModel):
    """One material statement about a role, with where it came from."""

    # Kept across edits so assessments can cite a fact by ID. Hidden, so a
    # browser can send anything: profile_domain.assign_fact_ids() replaces a
    # malformed or duplicate one.
    fact_id: str | None = Field(None, ui_hidden=True, max_length=10)
    statement: str = Field(
        title="Statement", min_length=3, max_length=1000, ui_element="textarea"
    )
    metric_value: float | None = Field(None, title="Metric (optional)")
    metric_unit: str | None = Field(
        None, title="Metric unit", max_length=40, examples=["people", "%", "USD"]
    )
    verification: Verification = Field(
        "owner_confirmed",
        title="Verification",
        ui_help_text="Imported facts stay marked until you confirm them.",
    )
    source_ref: str | None = Field(
        None, title="Source (optional)", max_length=200, examples=["Résumé 2026"]
    )
    notes: str | None = Field(None, title="Notes (optional)", max_length=1000)


class EmploymentForm(FormModel):
    employer: str = Field(title="Employer", min_length=1, max_length=200)
    title: str = Field(
        title="Actual title",
        min_length=1,
        max_length=200,
        ui_help_text="The title you held, not the level you think it maps to.",
    )
    start: str = Field(
        title="Start", pattern=MONTH_PATTERN, ui_element="month", examples=["2021-08"]
    )
    end: str | None = Field(
        None,
        title="End",
        pattern=MONTH_PATTERN,
        ui_element="month",
        ui_help_text="Leave empty for your current role.",
    )
    responsibilities: str | None = Field(
        None, title="Responsibilities", max_length=4000, ui_element="textarea"
    )
    team_size: int | None = Field(None, title="Team size", ge=0, le=1_000_000)
    direct_reports: int | None = Field(None, title="Direct reports", ge=0, le=10_000)
    facts: list[FactForm] = Field(
        default_factory=list,
        title="Accomplishments and facts",
        max_length=MAX_FACTS_PER_ROLE,
        ui_add_button_label="Add a fact",
    )

    @model_validator(mode="after")
    def end_not_before_start(self) -> Self:
        # YYYY-MM compares correctly as text.
        if self.end is not None and self.end < self.start:
            raise ValueError("End month is before the start month.")
        return self


class BasicsStep(FormModel):
    professional_summary: str | None = Field(
        None,
        title="Professional summary",
        max_length=4000,
        ui_element="textarea",
        ui_help_text="In your own words. Used as context, never rewritten.",
    )
    authorized_to_work: YesNoUnknown = Field(
        "unknown", title="Authorized to work where you're searching"
    )
    sponsorship_required: YesNoUnknown = Field(
        "unknown", title="Needs employer sponsorship"
    )
    security_clearance: str | None = Field(
        None,
        title="Active security clearance (optional)",
        max_length=200,
        ui_help_text="Only if a role might require it. No document numbers.",
    )
    work_authorization_note: str | None = Field(
        None, title="Work eligibility note (optional)", max_length=1000
    )


class EmploymentStep(FormModel):
    roles: list[EmploymentForm] = Field(
        default_factory=list,
        title="Employment history",
        max_length=MAX_ROLES,
        ui_add_button_label="Add a role",
        ui_item_title_template="{title}, {employer}",
    )


class LeadershipStep(FormModel):
    current_team_size: int | None = Field(None, title="Current organization size", ge=0)
    peak_org_size: int | None = Field(None, title="Largest organization led", ge=0)
    current_direct_reports: int | None = Field(None, title="Direct reports", ge=0)
    managers_reporting: int | None = Field(
        None, title="Managers reporting to you", ge=0
    )
    annual_budget: int | None = Field(
        None,
        title="Annual budget you own",
        ge=0,
        le=10**13,
        ui_help_text="Whole currency units. Leave empty if unknown.",
    )
    budget_currency: str = Field(
        "USD", title="Budget currency", pattern=r"^[A-Z]{3}$", max_length=3
    )
    reporting_level: str | None = Field(None, title="Who you report to", max_length=300)
    investment_authority: str | None = Field(
        None, title="Investment authority", max_length=1000, ui_element="textarea"
    )
    roadmap_ownership: str | None = Field(
        None, title="Roadmap ownership", max_length=1000, ui_element="textarea"
    )
    vendor_authority: str | None = Field(
        None, title="Vendor and contract authority", max_length=1000
    )


class EducationForm(FormModel):
    degree: str = Field(title="Degree", min_length=1, max_length=200)
    discipline: str | None = Field(None, title="Discipline", max_length=200)
    institution: str | None = Field(None, title="Institution", max_length=200)
    status: Literal["completed", "in_progress", "not_completed"] = Field(
        "completed", title="Status"
    )
    expected_completion_year: int | None = Field(
        None, title="Expected completion year", ge=1950, le=2100
    )

    @model_validator(mode="after")
    def year_only_when_in_progress(self) -> Self:
        if self.status != "in_progress" and self.expected_completion_year is not None:
            raise ValueError("An expected completion year only applies in progress.")
        return self


class EducationStep(FormModel):
    education: list[EducationForm] = Field(
        default_factory=list,
        title="Education",
        max_length=20,
        ui_add_button_label="Add education",
        ui_item_title_template="{degree}",
    )


class SkillGroupForm(FormModel):
    category: str = Field(title="Category", min_length=1, max_length=100)
    skills: str = Field(
        "",
        title="Skills",
        max_length=2000,
        ui_element="tags",
        ui_options={"placeholder": "Add a skill and press Enter"},
    )


class SkillsStep(FormModel):
    skill_groups: list[SkillGroupForm] = Field(
        default_factory=list,
        title="Skills by category",
        max_length=30,
        ui_add_button_label="Add a category",
        ui_item_title_template="{category}",
    )
    industries: str = Field("", title="Industries", max_length=2000, ui_element="tags")
    competencies: str = Field(
        "", title="Transferable competencies", max_length=2000, ui_element="tags"
    )
    projects: str = Field(
        "",
        title="Projects (open source, side work)",
        max_length=2000,
        ui_element="tags",
    )


class ProfileForm(FormModel):
    # Every step has a default: a step with nothing filled in (no education,
    # unknown leadership numbers) posts no fields at all, and without one the
    # step fails with "Field required".
    basics: BasicsStep = Field(
        default_factory=BasicsStep, title="Basics", ui_step_title="Basics"
    )
    employment: EmploymentStep = Field(
        default_factory=EmploymentStep, title="Employment", ui_step_title="Employment"
    )
    leadership: LeadershipStep = Field(
        default_factory=LeadershipStep,
        title="Leadership and finance",
        ui_step_title="Leadership",
    )
    education: EducationStep = Field(
        default_factory=EducationStep, title="Education", ui_step_title="Education"
    )
    skills: SkillsStep = Field(
        default_factory=SkillsStep,
        title="Skills and industries",
        ui_step_title="Skills",
    )


WIZARD_OPTIONS = {
    "layout": "wizard",
    "wizard_options": {"save_steps": True, "review_step": True},
    "progress": True,
}
