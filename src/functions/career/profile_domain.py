# -*- coding: utf-8 -*-
"""
The stored, versioned career profile (CareerProfileV1) and its mapping to
and from the wizard's form data.

This is the contract approved versions are saved in and that later
assessments read, so it's deliberately separate from the form: a label or
widget change in profile_forms.py must never change what an old version
means. A breaking change here gets a new class and a new SCHEMA_VERSION.

Fact IDs (`f-` + 8 hex) are stable across versions, so an assessment that
cites "f-1a2b3c4d" still points at the same statement after later edits.
Removing a fact from the form retires it: older versions keep it.

canonical_json/content_hash live in documents.py (shared with the
search policy); they're re-exported here for callers that only know profiles.

Author:
    Mike Ryan
    MIT Licensed
"""

import re
import secrets
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .documents import (  # noqa: F401 (re-exported)
    canonical_json,
    content_hash,
    join_tags,
    split_tags,
)

SCHEMA_VERSION = "1"
FACT_ID_RE = re.compile(r"^f-[0-9a-f]{8}$")

YesNoUnknown = Literal["unknown", "yes", "no"]
Verification = Literal["owner_confirmed", "imported", "unverified"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CareerFact(_Strict):
    id: str = Field(pattern=FACT_ID_RE.pattern)
    statement: str
    metric_value: float | None = None
    metric_unit: str | None = None
    verification: Verification
    source_ref: str | None = None
    notes: str | None = None


class EmploymentRecord(_Strict):
    employer: str
    title: str
    start: str
    end: str | None = None
    responsibilities: str | None = None
    team_size: int | None = None
    direct_reports: int | None = None
    facts: tuple[CareerFact, ...] = ()


class WorkEligibility(_Strict):
    authorized_to_work: YesNoUnknown = "unknown"
    sponsorship_required: YesNoUnknown = "unknown"
    security_clearance: str | None = None
    note: str | None = None


class Leadership(_Strict):
    current_team_size: int | None = None
    peak_org_size: int | None = None
    current_direct_reports: int | None = None
    managers_reporting: int | None = None
    # Integer minor units (cents), never float (spec section 6.1).
    annual_budget_minor: int | None = None
    budget_currency: str = "USD"
    reporting_level: str | None = None
    investment_authority: str | None = None
    roadmap_ownership: str | None = None
    vendor_authority: str | None = None


class Education(_Strict):
    degree: str
    discipline: str | None = None
    institution: str | None = None
    status: Literal["completed", "in_progress", "not_completed"]
    expected_completion_year: int | None = None


class SkillGroup(_Strict):
    category: str
    skills: tuple[str, ...] = ()


class CareerProfileV1(_Strict):
    schema_version: Literal["1"] = SCHEMA_VERSION
    professional_summary: str | None = None
    work_eligibility: WorkEligibility = WorkEligibility()
    employment: tuple[EmploymentRecord, ...] = ()
    leadership: Leadership = Leadership()
    education: tuple[Education, ...] = ()
    skill_groups: tuple[SkillGroup, ...] = ()
    industries: tuple[str, ...] = ()
    competencies: tuple[str, ...] = ()
    projects: tuple[str, ...] = ()

    def fact_ids(self) -> set[str]:
        return {fact.id for role in self.employment for fact in role.facts}


# --- form data <-> profile ---------------------------------------------------


def _new_fact_id(taken: set[str]) -> str:
    while True:
        fact_id = f"f-{secrets.token_hex(4)}"
        if fact_id not in taken:
            return fact_id


def _fact_key(employer: str, statement: str) -> tuple[str, str]:
    """Same role, same words (ignoring case and spacing) = the same fact."""
    return (
        " ".join(employer.split()).casefold(),
        " ".join(statement.split()).casefold(),
    )


def known_fact_ids(*profiles: CareerProfileV1 | None) -> dict[tuple[str, str], str]:
    """Fact IDs already in use, by (employer, statement), for profile_from_form."""
    known: dict[tuple[str, str], str] = {}
    for profile in profiles:
        for role in profile.employment if profile else ():
            for fact in role.facts:
                known.setdefault(_fact_key(role.employer, fact.statement), fact.id)
    return known


def profile_from_form(
    data: dict[str, Any], known_ids: dict[tuple[str, str], str] | None = None
) -> CareerProfileV1:
    """
    Builds the stored profile from validated ProfileForm data (result.data).

    A fact keeps the ID it came in with when that ID is well formed and not
    already used earlier in this profile. Without one, it reuses the ID of
    the same statement under the same employer in known_ids (the current
    draft and approved version), so re-importing a file or re-adding a fact
    doesn't turn it into a new fact. Otherwise it gets a new ID. The ID
    arrives in a hidden input, so a forged or repeated one can't make two
    facts share an ID.
    """
    known_ids = known_ids or {}
    basics = data.get("basics") or {}
    skills = data.get("skills") or {}
    taken: set[str] = set()

    roles = [
        _role_from_form(role, taken, known_ids)
        for role in (data.get("employment") or {}).get("roles") or []
    ]
    return CareerProfileV1(
        professional_summary=basics.get("professional_summary"),
        work_eligibility=_eligibility_from_form(basics),
        employment=tuple(roles),
        leadership=_leadership_from_form(data.get("leadership") or {}),
        education=tuple(
            Education(**item)
            for item in (data.get("education") or {}).get("education") or []
        ),
        skill_groups=tuple(
            SkillGroup(category=g["category"], skills=split_tags(g.get("skills")))
            for g in skills.get("skill_groups") or []
        ),
        industries=split_tags(skills.get("industries")),
        competencies=split_tags(skills.get("competencies")),
        projects=split_tags(skills.get("projects")),
    )


def _fact_from_form(
    fact: dict[str, Any],
    employer: str,
    taken: set[str],
    known_ids: dict[tuple[str, str], str],
) -> CareerFact:
    fact_id = fact.get("fact_id")
    if not (isinstance(fact_id, str) and FACT_ID_RE.match(fact_id)) or (
        fact_id in taken
    ):
        fact_id = known_ids.get(_fact_key(employer, fact["statement"]))
    if fact_id is None or fact_id in taken:
        fact_id = _new_fact_id(taken)
    taken.add(fact_id)
    return CareerFact(
        id=fact_id,
        statement=fact["statement"],
        metric_value=fact.get("metric_value"),
        metric_unit=fact.get("metric_unit"),
        verification=fact.get("verification") or "unverified",
        source_ref=fact.get("source_ref"),
        notes=fact.get("notes"),
    )


def _role_from_form(
    role: dict[str, Any],
    taken: set[str],
    known_ids: dict[tuple[str, str], str],
) -> EmploymentRecord:
    facts = [
        _fact_from_form(fact, role["employer"], taken, known_ids)
        for fact in role.get("facts") or []
    ]
    return EmploymentRecord(
        employer=role["employer"],
        title=role["title"],
        start=role["start"],
        end=role.get("end"),
        responsibilities=role.get("responsibilities"),
        team_size=role.get("team_size"),
        direct_reports=role.get("direct_reports"),
        facts=tuple(facts),
    )


def _eligibility_from_form(basics: dict[str, Any]) -> WorkEligibility:
    return WorkEligibility(
        authorized_to_work=basics.get("authorized_to_work") or "unknown",
        sponsorship_required=basics.get("sponsorship_required") or "unknown",
        security_clearance=basics.get("security_clearance"),
        note=basics.get("work_authorization_note"),
    )


def _leadership_from_form(leadership: dict[str, Any]) -> Leadership:
    budget = leadership.get("annual_budget")
    return Leadership(
        current_team_size=leadership.get("current_team_size"),
        peak_org_size=leadership.get("peak_org_size"),
        current_direct_reports=leadership.get("current_direct_reports"),
        managers_reporting=leadership.get("managers_reporting"),
        annual_budget_minor=None if budget is None else int(budget) * 100,
        budget_currency=leadership.get("budget_currency") or "USD",
        reporting_level=leadership.get("reporting_level"),
        investment_authority=leadership.get("investment_authority"),
        roadmap_ownership=leadership.get("roadmap_ownership"),
        vendor_authority=leadership.get("vendor_authority"),
    )


def profile_to_form(profile: CareerProfileV1) -> dict[str, Any]:
    """The inverse of profile_from_form, to open the wizard on a profile."""
    lead = profile.leadership
    return {
        "basics": {
            "professional_summary": profile.professional_summary,
            "authorized_to_work": profile.work_eligibility.authorized_to_work,
            "sponsorship_required": profile.work_eligibility.sponsorship_required,
            "security_clearance": profile.work_eligibility.security_clearance,
            "work_authorization_note": profile.work_eligibility.note,
        },
        "employment": {
            "roles": [
                {
                    **role.model_dump(exclude={"facts"}),
                    "facts": [
                        {"fact_id": f.id, **f.model_dump(exclude={"id"})}
                        for f in role.facts
                    ],
                }
                for role in profile.employment
            ]
        },
        "leadership": {
            **lead.model_dump(exclude={"annual_budget_minor"}),
            "annual_budget": None
            if lead.annual_budget_minor is None
            else lead.annual_budget_minor // 100,
        },
        "education": {"education": [e.model_dump() for e in profile.education]},
        "skills": {
            "skill_groups": [
                {"category": g.category, "skills": join_tags(g.skills)}
                for g in profile.skill_groups
            ],
            "industries": join_tags(profile.industries),
            "competencies": join_tags(profile.competencies),
            "projects": join_tags(profile.projects),
        },
    }


def load_profile(raw_json: str) -> CareerProfileV1:
    """Reads a stored profile. Only schema version 1 exists so far."""
    return CareerProfileV1.model_validate_json(raw_json)
