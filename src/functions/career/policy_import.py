# -*- coding: utf-8 -*-
"""
Imports the `search_policy` section of a career seed file (seed_import.py)
into a search policy draft. Nothing is approved until the owner approves it.

The seed's `proposed_defaults_not_approved` thresholds are imported too;
the draft still needs approval, which is the point of the "not approved".
Budgets and polling intervals in that block are deployment settings, not
policy, so they're reported as ignored.

Author:
    Mike Ryan
    MIT Licensed
"""

import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from .policy_domain import FIT_DIMENSIONS, SearchPolicyV1, policy_from_form
from .policy_forms import PolicyForm
from .seed_import import (
    SeedImportError,
    describe_errors,
    int_or_none,
    load_seed,
    tags,
    text_or_none,
)

PolicyImportError = SeedImportError

_DEGREE_KEYS = {
    "general_bachelors": "general_bachelors",
    "technical_or_equivalent": "technical_or_equivalent",
    "technical_preferred": "technical_preferred",
    "technical_required_without_equivalence": "technical_required",
    "advanced_specialized_required": "advanced_specialized",
}
_DEGREE_VALUES = {
    "proceed": "proceed",
    "proceed_if_experience_matches": "proceed_if_experience_matches",
    "flag_for_review": "review",
    "review": "review",
    "usually_deprioritize_review": "deprioritize",
    "deprioritize": "deprioritize",
    "exclude": "exclude",
}
_THRESHOLD_KEYS = {
    "minimum_high_priority_fit": "high_min_fit",
    "minimum_evidence_coverage": "high_min_coverage",
}
_READ_KEYS = {
    "work_modes", "relocation_acceptable", "home_base", "relocation_model",
    "geography", "compensation", "travel_tolerance", "employer_exclusions",
    "role_discovery_aliases", "responsibility_keywords", "industry_preference",
    "degree_policy", "candidate_fit_weights", "proposed_defaults_not_approved",
}  # fmt: skip


@dataclass
class PolicyImportResult:
    policy: SearchPolicyV1
    ignored: list[str] = field(default_factory=list)


def _percent(value) -> int | None:
    """'Up to 20%' -> 20."""
    match = re.search(r"\d{1,3}", str(value)) if value is not None else None
    return int(match.group()) if match else None


def _form_data(policy: dict) -> dict[str, Any]:
    geography = policy.get("geography") or {}
    lower_is_hard = geography.get("lower_priority_is_hard_exclusion") is True
    regions = []
    for key, tier in (
        ("preferred", "preferred"),
        ("selective", "selective"),
        ("lower_priority", "excluded" if lower_is_hard else "lower_priority"),
    ):
        for name in geography.get(key) or []:
            if text_or_none(name):
                regions.append({"name": text_or_none(name), "tier": tier})

    comp = policy.get("compensation") or {}
    degrees = {
        _DEGREE_KEYS[k]: _DEGREE_VALUES.get(str(v), str(v))
        for k, v in (policy.get("degree_policy") or {}).items()
        if k in _DEGREE_KEYS
    }
    weights = policy.get("candidate_fit_weights") or {}
    proposed = policy.get("proposed_defaults_not_approved") or {}
    scoring = {k: int_or_none(weights[k]) for k in FIT_DIMENSIONS if k in weights}
    scoring |= {
        ours: int_or_none(proposed[theirs])
        for theirs, ours in _THRESHOLD_KEYS.items()
        if theirs in proposed
    }
    return {
        "location": {
            "home_base": text_or_none(policy.get("home_base")),
            "work_modes": [
                m for m in policy.get("work_modes") or [] if isinstance(m, str)
            ]
            or ["onsite", "hybrid", "remote"],
            "remote_anywhere": geography.get("remote_us_nationwide") is True,
            "relocation_acceptable": policy.get("relocation_acceptable") is True,
            "relocation_note": text_or_none(policy.get("relocation_model")),
            "travel_max_percent": _percent(policy.get("travel_tolerance")),
            "regions": regions,
        },
        "roles": {
            "role_aliases": tags(policy.get("role_discovery_aliases")),
            "responsibility_keywords": tags(policy.get("responsibility_keywords")),
            "industry_preference": text_or_none(policy.get("industry_preference")),
            "excluded_employers": tags(policy.get("employer_exclusions")),
        },
        "education": degrees,
        "compensation": {
            "currency": "USD",
            "minimum_base": int_or_none(comp.get("minimum_base_usd")),
            "target_base": int_or_none(comp.get("target_base_usd")),
            "minimum_total": int_or_none(comp.get("minimum_total_usd")),
            "target_total": int_or_none(comp.get("target_total_usd")),
        },
        "scoring": {k: v for k, v in scoring.items() if v is not None},
    }


def import_policy(text: str) -> PolicyImportResult:
    document, policy = load_seed(text, "search_policy")
    try:
        form = PolicyForm.model_validate(_form_data(policy))
    except ValidationError as error:
        raise PolicyImportError(describe_errors(error)) from None
    ignored = sorted(
        k for k in document if k not in {"schema_version", "search_policy"}
    )
    ignored += sorted(f"search_policy.{k}" for k in policy if k not in _READ_KEYS)
    ignored += sorted(
        f"search_policy.proposed_defaults_not_approved.{k}"
        for k in (policy.get("proposed_defaults_not_approved") or {})
        if k not in _THRESHOLD_KEYS
    )
    return PolicyImportResult(
        policy=policy_from_form(form.model_dump()), ignored=ignored
    )
