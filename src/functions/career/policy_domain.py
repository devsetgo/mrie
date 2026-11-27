# -*- coding: utf-8 -*-
"""
The stored, versioned search policy (SearchPolicyV1) and its mapping to and
from the wizard's form data.

Separate from the form for the same reason as the profile: an approved
version must keep its meaning after the form changes. New fields get
defaults, so older versions still load; a change in meaning gets a new
class and SCHEMA_VERSION.

The scoring rules that read this (eligibility, fit, priority) arrive with
qualification in E2b.

Author:
    Mike Ryan
    MIT Licensed
"""

from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .documents import (  # noqa: F401 (re-exported)
    canonical_json,
    content_hash,
    join_tags,
    split_tags,
)

SCHEMA_VERSION = "1"

RegionTier = Literal["preferred", "selective", "lower_priority", "excluded"]
WorkMode = Literal["onsite", "hybrid", "remote"]
DegreeAction = Literal[
    "proceed", "proceed_if_experience_matches", "review", "deprioritize", "exclude"
]

# The six candidate-fit dimensions and default weights (spec section 11.2).
FIT_DIMENSIONS = {
    "leadership": ("Leadership and management", 25),
    "technology": ("Technology and architecture", 20),
    "transformation": ("Strategy and transformation", 20),
    "business_operations": ("Business and operations", 15),
    "industry_regulation": ("Industry and regulatory experience", 10),
    "financial_commercial": ("Financial and commercial management", 10),
}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Region(_Strict):
    name: str
    tier: RegionTier


class Location(_Strict):
    home_base: str | None = None
    work_modes: tuple[WorkMode, ...] = ("onsite", "hybrid", "remote")
    remote_anywhere: bool = False
    relocation_acceptable: bool = False
    relocation_note: str | None = None
    travel_max_percent: int | None = None
    regions: tuple[Region, ...] = ()


class Roles(_Strict):
    role_aliases: tuple[str, ...] = ()
    responsibility_keywords: tuple[str, ...] = ()
    industry_preference: str | None = None
    excluded_employers: tuple[str, ...] = ()


class DegreePolicy(_Strict):
    general_bachelors: DegreeAction = "proceed"
    technical_or_equivalent: DegreeAction = "proceed_if_experience_matches"
    technical_preferred: DegreeAction = "proceed"
    technical_required: DegreeAction = "review"
    advanced_specialized: DegreeAction = "deprioritize"


class Compensation(_Strict):
    currency: str = "USD"
    # Integer minor units (cents); None = no floor or target set.
    minimum_base_minor: int | None = None
    target_base_minor: int | None = None
    minimum_total_minor: int | None = None
    target_total_minor: int | None = None
    floor_is_hard: bool = False


class FitWeights(_Strict):
    leadership: int = 25
    technology: int = 20
    transformation: int = 20
    business_operations: int = 15
    industry_regulation: int = 10
    financial_commercial: int = 10

    @model_validator(mode="after")
    def total_100(self) -> Self:
        if sum(getattr(self, name) for name in FIT_DIMENSIONS) != 100:
            raise ValueError("fit weights must total 100")
        return self


class Thresholds(_Strict):
    high_min_fit: int = Field(85, ge=0, le=100)
    high_min_coverage: int = Field(70, ge=0, le=100)
    review_min_fit: int = Field(70, ge=0, le=100)


class SearchPolicyV1(_Strict):
    schema_version: Literal["1"] = SCHEMA_VERSION
    location: Location = Location()
    roles: Roles = Roles()
    degrees: DegreePolicy = DegreePolicy()
    compensation: Compensation = Compensation()
    fit_weights: FitWeights = FitWeights()
    thresholds: Thresholds = Thresholds()


def _minor(value: int | None) -> int | None:
    return None if value is None else int(value) * 100


def _whole(value: int | None) -> int | None:
    return None if value is None else value // 100


def policy_from_form(data: dict[str, Any]) -> SearchPolicyV1:
    """Builds the stored policy from validated PolicyForm data (result.data)."""
    location = data.get("location") or {}
    roles = data.get("roles") or {}
    comp = data.get("compensation") or {}
    scoring = data.get("scoring") or {}
    return SearchPolicyV1(
        location=Location(
            home_base=location.get("home_base"),
            # Keep the form's order but drop repeats.
            work_modes=tuple(dict.fromkeys(location.get("work_modes") or ())),
            remote_anywhere=bool(location.get("remote_anywhere")),
            relocation_acceptable=bool(location.get("relocation_acceptable")),
            relocation_note=location.get("relocation_note"),
            travel_max_percent=location.get("travel_max_percent"),
            regions=tuple(Region(**r) for r in location.get("regions") or []),
        ),
        roles=Roles(
            role_aliases=split_tags(roles.get("role_aliases")),
            responsibility_keywords=split_tags(roles.get("responsibility_keywords")),
            industry_preference=roles.get("industry_preference"),
            excluded_employers=split_tags(roles.get("excluded_employers")),
        ),
        degrees=DegreePolicy(**(data.get("education") or {})),
        compensation=Compensation(
            currency=comp.get("currency") or "USD",
            minimum_base_minor=_minor(comp.get("minimum_base")),
            target_base_minor=_minor(comp.get("target_base")),
            minimum_total_minor=_minor(comp.get("minimum_total")),
            target_total_minor=_minor(comp.get("target_total")),
            floor_is_hard=bool(comp.get("floor_is_hard")),
        ),
        fit_weights=FitWeights(
            **{k: scoring[k] for k in FIT_DIMENSIONS if k in scoring}
        ),
        thresholds=Thresholds(
            **{
                k: scoring[k]
                for k in ("high_min_fit", "high_min_coverage", "review_min_fit")
                if k in scoring
            }
        ),
    )


def policy_to_form(policy: SearchPolicyV1) -> dict[str, Any]:
    """The inverse of policy_from_form, to open the wizard on a policy."""
    comp = policy.compensation
    return {
        "location": {
            **policy.location.model_dump(exclude={"regions", "work_modes"}),
            "work_modes": list(policy.location.work_modes),
            "regions": [r.model_dump() for r in policy.location.regions],
        },
        "roles": {
            "role_aliases": join_tags(policy.roles.role_aliases),
            "responsibility_keywords": join_tags(policy.roles.responsibility_keywords),
            "industry_preference": policy.roles.industry_preference,
            "excluded_employers": join_tags(policy.roles.excluded_employers),
        },
        "education": policy.degrees.model_dump(),
        "compensation": {
            "currency": comp.currency,
            "minimum_base": _whole(comp.minimum_base_minor),
            "target_base": _whole(comp.target_base_minor),
            "minimum_total": _whole(comp.minimum_total_minor),
            "target_total": _whole(comp.target_total_minor),
            "floor_is_hard": comp.floor_is_hard,
        },
        "scoring": {
            **policy.fit_weights.model_dump(),
            **policy.thresholds.model_dump(),
        },
    }


def load_policy(raw_json: str) -> SearchPolicyV1:
    """Reads a stored policy. Only schema version 1 exists so far."""
    return SearchPolicyV1.model_validate_json(raw_json)
