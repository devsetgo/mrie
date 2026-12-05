# -*- coding: utf-8 -*-
"""
Imports the `profile` section of a career seed file (seed_import.py) into a
profile draft. `objectives` and `search_policy` are ignored here; the
search policy imports its own section.

Imported facts are marked `imported` until the owner confirms them.
Citizenship is not stored: `us_citizen: true` only sets "authorized to
work" to yes, which is the one thing the module needs.

Author:
    Mike Ryan
    MIT Licensed
"""

from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from .profile_domain import CareerProfileV1, profile_from_form
from .profile_forms import ProfileForm
from .seed_import import (
    MAX_IMPORT_CHARS,  # noqa: F401 (re-exported for the route's form limit)
    SeedImportError,
    describe_errors,
    load_seed,
)
from .seed_import import int_or_none as _int
from .seed_import import tags as _tags
from .seed_import import text_or_none as _text

# The profile's import errors are the seed loader's.
ProfileImportError = SeedImportError
IMPORT_SOURCE = "Profile import"
_PROFILE_KEYS = {
    "work_authorization",
    "education",
    "experience_summary",
    "technical_and_business_domains",
    "open_source_projects",
    "leadership_baseline_to_confirm",
}


@dataclass
class ImportResult:
    profile: CareerProfileV1
    ignored: list[str] = field(default_factory=list)


def _yes_no(value) -> str:
    return {True: "yes", False: "no"}.get(value, "unknown")


def _form_data(profile: dict) -> dict[str, Any]:
    auth = profile.get("work_authorization") or {}
    clearance = auth.get("active_security_clearance")
    lead = profile.get("leadership_baseline_to_confirm") or {}
    roles = []
    for job in profile.get("experience_summary") or []:
        if not isinstance(job, dict):
            continue
        roles.append(
            {
                "employer": _text(job.get("employer")),
                "title": _text(job.get("title")),
                "start": _text(job.get("start")),
                "end": _text(job.get("end")),
                "facts": [
                    {
                        "statement": _text(statement),
                        "verification": "imported",
                        "source_ref": IMPORT_SOURCE,
                    }
                    for statement in job.get("facts") or []
                    if _text(statement)
                ],
            }
        )
    domains = _tags(profile.get("technical_and_business_domains"))
    return {
        "basics": {
            # Only "yes" is inferred: not being a citizen says nothing about
            # being authorized to work.
            "authorized_to_work": "yes"
            if auth.get("us_citizen") is True
            else "unknown",
            "sponsorship_required": _yes_no(
                auth.get("us_employment_sponsorship_required")
            ),
            "security_clearance": clearance if isinstance(clearance, str) else None,
        },
        "employment": {"roles": roles},
        "leadership": {
            "current_team_size": _int(lead.get("current_team_size")),
            "peak_org_size": _int(lead.get("peak_reported_engineering_organization")),
            "current_direct_reports": _int(lead.get("current_direct_reports")),
            "managers_reporting": _int(lead.get("managers_reporting_to_owner")),
            "annual_budget": _int(lead.get("annual_budget_usd")),
            "budget_currency": "USD",
            "reporting_level": _text(lead.get("reporting_level")),
            "investment_authority": _text(lead.get("investment_authority")),
            "roadmap_ownership": _text(lead.get("strategic_roadmap_ownership")),
            "vendor_authority": _text(lead.get("vendor_and_contract_authority")),
        },
        "education": {
            "education": [
                {
                    "degree": _text(e.get("degree")),
                    "discipline": _text(e.get("discipline")),
                    "institution": _text(e.get("institution")),
                    "status": _text(e.get("status")) or "completed",
                    "expected_completion_year": _int(e.get("expected_completion_year")),
                }
                for e in profile.get("education") or []
                if isinstance(e, dict)
            ]
        },
        "skills": {
            "skill_groups": [{"category": "Domains", "skills": domains}]
            if domains
            else [],
            "projects": _tags(profile.get("open_source_projects")),
        },
    }


def import_profile(
    text: str, known_ids: dict[tuple[str, str], str] | None = None
) -> ImportResult:
    document, profile = load_seed(text, "profile")

    try:
        form = ProfileForm.model_validate(_form_data(profile))
    except ValidationError as error:
        raise ProfileImportError(describe_errors(error)) from None

    ignored = sorted(k for k in document if k not in {"schema_version", "profile"})
    ignored += sorted(f"profile.{k}" for k in profile if k not in _PROFILE_KEYS)
    return ImportResult(
        profile=profile_from_form(form.model_dump(), known_ids), ignored=ignored
    )
