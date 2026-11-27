# -*- coding: utf-8 -*-
"""
Imports a profile file in the seed format (`schema_version: "draft-1.0"`,
see docs/career/SAMPLE_CAREER_PROFILE_SEED.yaml) into a profile draft.

Only the `profile` section is read; `objectives` and `search_policy` belong
to the search policy (E1c). Imported facts are marked `imported` until the
owner confirms them. Citizenship is not stored: `us_citizen: true` only sets
"authorized to work" to yes, which is the one thing the module needs.

The text is user input: yaml.safe_load (no Python objects), a size cap, and
the result goes through ProfileForm's own validation, which bounds every
list and string before anything is stored.

Author:
    Mike Ryan
    MIT Licensed
"""

from dataclasses import dataclass, field
from typing import Any

import yaml
from pydantic import ValidationError

from .profile_domain import CareerProfileV1, profile_from_form
from .profile_forms import ProfileForm

MAX_IMPORT_CHARS = 256 * 1024
SUPPORTED_SCHEMA = "draft-1.0"
IMPORT_SOURCE = "Profile import"
_PROFILE_KEYS = {
    "work_authorization",
    "education",
    "experience_summary",
    "technical_and_business_domains",
    "open_source_projects",
    "leadership_baseline_to_confirm",
}


class ProfileImportError(ValueError):
    """A message safe to show the user."""


@dataclass
class ImportResult:
    profile: CareerProfileV1
    ignored: list[str] = field(default_factory=list)


def _text(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip().replace(",", "")
    return int(text) if text.isdigit() else None


def _yes_no(value) -> str:
    return {True: "yes", False: "no"}.get(value, "unknown")


def _tags(values) -> str:
    if not isinstance(values, list):
        return ""
    return ", ".join(str(v).strip() for v in values if _text(v))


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
            "authorized_to_work": "yes" if auth.get("us_citizen") is True else "unknown",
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


def _describe(error: ValidationError) -> str:
    parts = []
    for item in error.errors()[:5]:
        where = ".".join(str(p) for p in item["loc"])
        parts.append(f"{where}: {item['msg']}")
    more = len(error.errors()) - 5
    if more > 0:
        parts.append(f"and {more} more")
    return "; ".join(parts)


def import_profile(
    text: str, known_ids: dict[tuple[str, str], str] | None = None
) -> ImportResult:
    if len(text) > MAX_IMPORT_CHARS:
        raise ProfileImportError("The file is too large (256 KB at most).")
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ProfileImportError("That isn't valid YAML or JSON.") from None
    if not isinstance(document, dict):
        raise ProfileImportError("Expected a YAML mapping at the top level.")
    if document.get("schema_version") != SUPPORTED_SCHEMA:
        raise ProfileImportError(f'Expected schema_version "{SUPPORTED_SCHEMA}".')
    profile = document.get("profile")
    if not isinstance(profile, dict):
        raise ProfileImportError("The file has no profile section.")

    try:
        form = ProfileForm.model_validate(_form_data(profile))
    except ValidationError as error:
        raise ProfileImportError(f"Some values don't fit: {_describe(error)}") from None

    ignored = sorted(k for k in document if k not in {"schema_version", "profile"})
    ignored += sorted(f"profile.{k}" for k in profile if k not in _PROFILE_KEYS)
    return ImportResult(
        profile=profile_from_form(form.model_dump(), known_ids), ignored=ignored
    )
