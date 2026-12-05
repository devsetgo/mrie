# -*- coding: utf-8 -*-
"""
One qualification call: the input envelope (spec 10.2), the model request
and strict parsing of the answer (spec 10.3).

What the model sees: the job's fields and numbered paragraphs, the approved
profile as citable facts, what the candidate is looking for (role titles,
responsibilities, industries), and the approved résumé labels. What it never
sees: contact details, compensation figures, excluded employers, work
eligibility beyond the stated facts, or anything from Notes. Compensation and
exclusions are applied locally by scoring.py.

Profile items that aren't employment facts (education, leadership numbers,
skills) are given IDs c1, c2, ... so they can be cited too. Employment facts
keep their stable f-... IDs. No tools are enabled, and store=False.

Author:
    Mike Ryan
    MIT Licensed
"""

import copy
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openai.lib._pydantic import to_strict_json_schema
from pydantic import ValidationError

from ..ai import require_client
from .policy_domain import SearchPolicyV1
from .profile_domain import CareerProfileV1
from .qualification_schema import SCHEMA_VERSION, QualificationOutput

PROMPT_VERSION = "v1"
PROMPT = (Path(__file__).parent / "prompts" / "qualification_v1.txt").read_text(
    encoding="utf-8"
)
PROMPT_HASH = hashlib.sha256(PROMPT.encode("utf-8")).hexdigest()
PROVIDER = "openai"


def _without_string_lengths(schema: Any) -> Any:
    """
    The schema sent to the API, minus maxLength (not every model accepts it
    in strict mode). The answer is still validated against the full model,
    limits included, before anything is stored.
    """
    if isinstance(schema, dict):
        return {
            k: _without_string_lengths(v) for k, v in schema.items() if k != "maxLength"
        }
    if isinstance(schema, list):
        return [_without_string_lengths(v) for v in schema]
    return schema


WIRE_SCHEMA = _without_string_lengths(
    copy.deepcopy(to_strict_json_schema(QualificationOutput))
)

# Which ID list each array field takes. "evidence_ids" (education, work
# authorization, scope) is job text only, though its name doesn't say so.
_JOB_ID_FIELDS = frozenset({"evidence_ids", "job_evidence_ids"})
_FACT_ID_FIELDS = frozenset({"profile_fact_ids"})
# OpenAI's strict mode allows about 1,000 enum values per schema; the
# output contract's own Literals use a few dozen of those.
MAX_ENUM_IDS = 900


def wire_schema(paragraph_ids: frozenset[str], fact_ids: frozenset[str]) -> dict:
    """
    WIRE_SCHEMA with every ID array limited to the IDs this request supplied.
    Without it the model filed real profile fact IDs (c18, f-...) under job
    evidence, and every billed retry was rejected the same way. The lists are
    $defs, so each appears once. If a set is empty or too large to list, its
    fields stay plain strings and evidence_problems() still catches a bad ID.
    """
    schema = copy.deepcopy(WIRE_SCHEMA)
    refs = {}
    if (
        paragraph_ids
        and fact_ids
        and len(paragraph_ids) + len(fact_ids) <= MAX_ENUM_IDS
    ):
        schema["$defs"]["JobParagraphId"] = {
            "type": "string",
            "enum": sorted(paragraph_ids, key=_natural),
            "description": "A job paragraph id (job.paragraphs[].id).",
        }
        schema["$defs"]["ProfileFactId"] = {
            "type": "string",
            "enum": sorted(fact_ids, key=_natural),
            "description": "A candidate fact id (candidate.facts[].id).",
        }
        refs = {
            **dict.fromkeys(_JOB_ID_FIELDS, "#/$defs/JobParagraphId"),
            **dict.fromkeys(_FACT_ID_FIELDS, "#/$defs/ProfileFactId"),
        }
    for definition in schema["$defs"].values():
        for name, prop in definition.get("properties", {}).items():
            if name in refs:
                prop["items"] = {"$ref": refs[name]}
    return schema


def _natural(item_id: str) -> tuple[str, int, str]:
    """j2 before j10, so the list reads in posting order."""
    prefix = item_id.rstrip("0123456789")
    digits = item_id[len(prefix) :]
    return (prefix, int(digits) if digits else -1, item_id)


@dataclass(frozen=True)
class Envelope:
    payload: dict
    paragraph_ids: frozenset[str]
    fact_ids: frozenset[str]
    resume_labels: frozenset[str]

    @property
    def schema(self) -> dict:
        return wire_schema(self.paragraph_ids, self.fact_ids)

    @property
    def text(self) -> str:
        return json.dumps(self.payload, ensure_ascii=False, separators=(",", ":"))

    @property
    def input_hash(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def _add_fact(facts: list[dict], context: str, statement: str) -> None:
    """An owner-confirmed fact; the id is the next free "cN"."""
    facts.append(
        {
            "id": f"c{len(facts) + 1}",
            "context": context,
            "statement": statement,
            "verification": "owner_confirmed",
        }
    )


def _employment_facts(profile: CareerProfileV1, facts: list[dict]) -> None:
    for role in profile.employment:
        context = (
            f"{role.title}, {role.employer} ({role.start} to {role.end or 'present'})"
        )
        if role.responsibilities:
            _add_fact(facts, context, f"Responsibilities: {role.responsibilities}")
        for fact in role.facts:
            facts.append(
                {
                    "id": fact.id,
                    "context": context,
                    "statement": fact.statement,
                    "verification": fact.verification,
                }
            )


def _leadership_facts(profile: CareerProfileV1, facts: list[dict]) -> None:
    lead = profile.leadership
    for label, value in (
        ("Current organization size", lead.current_team_size),
        ("Largest organization led", lead.peak_org_size),
        ("Direct reports", lead.current_direct_reports),
        ("Managers reporting", lead.managers_reporting),
        ("Reports to", lead.reporting_level),
        ("Investment authority", lead.investment_authority),
        ("Roadmap ownership", lead.roadmap_ownership),
        ("Vendor and contract authority", lead.vendor_authority),
    ):
        if value is not None:
            _add_fact(facts, "Leadership", f"{label}: {value}")
    if lead.annual_budget_minor is not None:
        _add_fact(
            facts,
            "Leadership",
            f"Annual budget owned: {lead.annual_budget_minor // 100:,} {lead.budget_currency}",
        )


def _background_facts(profile: CareerProfileV1, facts: list[dict]) -> None:
    for e in profile.education:
        parts = [e.degree, e.discipline, e.institution, e.status.replace("_", " ")]
        _add_fact(facts, "Education", ", ".join(p for p in parts if p))
    for group in profile.skill_groups:
        if group.skills:
            _add_fact(facts, f"Skills: {group.category}", ", ".join(group.skills))
    for label, values in (
        ("Industries", profile.industries),
        ("Transferable competencies", profile.competencies),
        ("Projects", profile.projects),
    ):
        if values:
            _add_fact(facts, label, ", ".join(values))


def _profile_facts(profile: CareerProfileV1) -> list[dict]:
    facts: list[dict] = []
    _employment_facts(profile, facts)
    if profile.professional_summary:
        _add_fact(facts, "Professional summary", profile.professional_summary)
    _leadership_facts(profile, facts)
    _background_facts(profile, facts)
    if profile.work_eligibility.security_clearance:
        _add_fact(
            facts, "Security clearance", profile.work_eligibility.security_clearance
        )
    return facts


def build_envelope(
    *,
    job: dict,
    paragraphs: list[dict],
    profile: CareerProfileV1,
    policy: SearchPolicyV1,
    resume_labels: list[str],
) -> Envelope:
    """job: title, company, location, work_mode, requisition_id (no URLs)."""
    facts = _profile_facts(profile)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "rubric_version": PROMPT_VERSION,
        "job": {**job, "paragraphs": paragraphs},
        "candidate": {"facts": facts},
        "search_focus": {
            "role_titles": list(policy.roles.role_aliases),
            "responsibilities": list(policy.roles.responsibility_keywords),
            "industry_preference": policy.roles.industry_preference,
        },
        "approved_resumes": resume_labels or None,
    }
    return Envelope(
        payload=payload,
        paragraph_ids=frozenset(p["id"] for p in paragraphs),
        fact_ids=frozenset(f["id"] for f in facts),
        resume_labels=frozenset(resume_labels),
    )


class InvalidModelOutput(ValueError):
    """
    The answer wasn't valid against the output schema. The call was still
    made and billed, so it carries the usage for spend.settle().
    """

    def __init__(self, message: str, input_tokens: int, output_tokens: int):
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


class OutputLimitReached(InvalidModelOutput):
    """
    The answer stopped at max_output_tokens (on a reasoning model, the hidden
    reasoning counts toward it too), so the JSON is cut off. A retry with the
    same limit fails the same way: only raising CAREER_MAX_OUTPUT_TOKENS helps.
    """


@dataclass(frozen=True)
class ModelAnswer:
    output: QualificationOutput
    input_tokens: int
    output_tokens: int


async def call_model(
    model: str,
    envelope: Envelope,
    max_output_tokens: int,
    timeout_seconds: float = 120,
) -> ModelAnswer:
    """
    One Responses API call with a strict JSON schema, no tools, store=False.
    Raises openai errors as they come (the caller retries) and
    InvalidModelOutput for an answer that doesn't parse.
    """
    client = require_client("career qualification")
    response = await client.responses.create(
        model=model,
        instructions=PROMPT,
        input=envelope.text,
        text={
            "format": {
                "type": "json_schema",
                "name": "qualification",
                "schema": envelope.schema,
                "strict": True,
            }
        },
        max_output_tokens=max_output_tokens,
        store=False,
        timeout=timeout_seconds,
    )
    usage = getattr(response, "usage", None)
    input_tokens = getattr(usage, "input_tokens", 0) or 0
    output_tokens = getattr(usage, "output_tokens", 0) or 0
    details = getattr(response, "incomplete_details", None)
    if (
        getattr(response, "status", None) == "incomplete"
        and getattr(details, "reason", None) == "max_output_tokens"
    ):
        raise OutputLimitReached(
            f"stopped at max_output_tokens={max_output_tokens}",
            input_tokens,
            output_tokens,
        )
    try:
        output = QualificationOutput.model_validate_json(response.output_text)
    except ValidationError as exc:
        raise InvalidModelOutput(
            validation_summary(exc), input_tokens, output_tokens
        ) from exc
    return ModelAnswer(output, input_tokens, output_tokens)


def validation_summary(exc: ValidationError, limit: int = 5) -> str:
    """
    Where and why the answer failed (e.g. "dimensions.2.rationale:
    string_too_long"), for the log. Never the values: they hold job and
    profile text.
    """
    errors = exc.errors(include_input=False, include_url=False)
    parts = [
        f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['type']}"
        for e in errors[:limit]
    ]
    if len(errors) > limit:
        parts.append(f"+{len(errors) - limit} more")
    return "; ".join(parts)
