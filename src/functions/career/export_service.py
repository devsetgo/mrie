# -*- coding: utf-8 -*-
"""
The user's career data as one decrypted JSON document (FR-16, AC-36).

Generic on purpose: every career table carries user_id (E0_ASSESSMENT.md
I1), so the export reads each one filtered on the user and decrypts every
`encrypted_*` column. A new career table is exported as soon as it's listed
in EXPORTED_TABLES; tests/test_career_export.py fails if a career table is
neither exported nor deliberately left out.

Left out on purpose: the work queue and the alert outbox (operational
state, no user data), career_accounts (the admin's pause flags and
notes about this user), and career_email_settings (delivery switches and a
code hash; the address is shown on the email page).

Built in memory and returned to the route; nothing is written to disk.
A field that fails to decrypt (wrong key) is marked, not fatal, so the rest
of the export still comes out.

Author:
    Mike Ryan
    MIT Licensed
"""

import base64
import json
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import Select

from ...db_init import async_db
from ...db_tables import (
    CareerAccounts,
    CareerApplications,
    CareerAssessments,
    CareerCompanies,
    CareerEmailSettings,
    CareerEvents,
    CareerGapGroupingRuns,
    CareerGapResumeOverrides,
    CareerGapThemes,
    CareerGapThemeTexts,
    CareerInboundMessages,
    CareerJobSnapshots,
    CareerLeads,
    CareerNotificationOutbox,
    CareerOpportunities,
    CareerOpportunitySources,
    CareerPolicies,
    CareerPolicyVersions,
    CareerProfiles,
    CareerProfileVersions,
    CareerResumes,
    CareerSearchRuns,
    CareerSearchSources,
    CareerUsageLedger,
    CareerWorkItems,
)
from ..encrypt import decrypt_bytes, decrypt_text

EXPORT_SCHEMA_VERSION = "1"

# export key -> table, in a readable order
EXPORTED_TABLES = {
    "profile_drafts": CareerProfiles,
    "profile_versions": CareerProfileVersions,
    "policy_drafts": CareerPolicies,
    "policy_versions": CareerPolicyVersions,
    "resumes": CareerResumes,
    "companies": CareerCompanies,
    "opportunities": CareerOpportunities,
    "opportunity_sources": CareerOpportunitySources,
    "job_snapshots": CareerJobSnapshots,
    "assessments": CareerAssessments,
    "applications": CareerApplications,
    "events": CareerEvents,
    "ai_usage": CareerUsageLedger,
    "search_sources": CareerSearchSources,
    "search_runs": CareerSearchRuns,
    "leads": CareerLeads,
    "inbound_messages": CareerInboundMessages,
    "gap_themes": CareerGapThemes,
    "gap_theme_texts": CareerGapThemeTexts,
    "gap_grouping_runs": CareerGapGroupingRuns,
    "gap_resume_overrides": CareerGapResumeOverrides,
}
NOT_EXPORTED = {
    CareerWorkItems,
    CareerNotificationOutbox,
    CareerAccounts,
    # Delivery settings: the address is the user's own and shown on the email
    # page; the rest is a code hash and switches, not career data.
    CareerEmailSettings,
}

# Encrypted columns whose plaintext is JSON (the rest are plain text).
_JSON_COLUMNS = {
    "encrypted_wizard_state",
    "encrypted_draft",
    "encrypted_profile_json",
    "encrypted_policy_json",
    "encrypted_result",
    "encrypted_eligibility_reasons",
    "encrypted_details",
    "encrypted_links",
}
_FILE_COLUMN = "encrypted_file_bytes"
DECRYPT_FAILED = {"error": "could not be decrypted with this server's key"}


def _plain(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _decrypted(name: str, value: Any, include_files: bool) -> dict[str, Any]:
    """The export key/value pairs for one encrypted_* column."""
    key = name.removeprefix("encrypted_")
    if value is None:
        return {key: None}
    if name == _FILE_COLUMN:
        return _decrypted_file(value, include_files)
    try:
        text = decrypt_text(value)
        return {key: json.loads(text) if name in _JSON_COLUMNS else text}
    except Exception:
        return {key: DECRYPT_FAILED}


def _decrypted_file(value: Any, include_files: bool) -> dict[str, Any]:
    if not include_files:
        return {"file_base64": None, "file_included": False}
    try:
        encoded = base64.b64encode(decrypt_bytes(value)).decode()
    except Exception:
        return {"file_base64": DECRYPT_FAILED, "file_included": False}
    return {"file_base64": encoded, "file_included": True}


def _row(row, include_files: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for column in row.__table__.columns:
        name, value = column.name, getattr(row, column.name)
        if name in ("user_id", "key_version"):
            continue  # the whole export is one user's; key_version is internal
        if name.startswith("encrypted_"):
            out.update(_decrypted(name, value, include_files))
        else:
            out[name] = _plain(value)
    return out


async def build_export(user_id: str, *, include_files: bool = False) -> dict[str, Any]:
    document: dict[str, Any] = {
        "export_schema_version": EXPORT_SCHEMA_VERSION,
        "exported_at": datetime.now(UTC).isoformat(),
        "resume_files_included": include_files,
        "notes": (
            "Your MRIE career data, decrypted. Keep it private: it holds your "
            "profile, search policy, résumés and application history."
        ),
    }
    async with async_db.get_db_session() as session:
        for key, table in EXPORTED_TABLES.items():
            rows = (
                (
                    await session.execute(
                        Select(table)
                        .where(table.user_id == user_id)
                        .order_by(table.date_created, table.pkid)
                    )
                )
                .scalars()
                .all()
            )
            document[key] = [_row(r, include_files) for r in rows]
    return document


def export_filename(now: datetime | None = None) -> str:
    return f"career-export-{(now or datetime.now(UTC)).strftime('%Y%m%d-%H%M%S')}.json"
