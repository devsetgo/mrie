# -*- coding: utf-8 -*-
"""
Career export (FR-16, AC-36): the decrypted JSON download, what it leaves out,
per-user isolation, and a guard that every career table is either exported or
deliberately left out.

Synthetic data only. The model call is replaced with the qualification tests'
fake, so the export has an assessment to decrypt.
"""

import base64
import json
import re
import uuid
from base64 import b64encode
from datetime import datetime, timedelta

import itsdangerous
import pytest
import yaml
from sqlalchemy import insert

from src import db_tables
from src.db_tables import CareerApplications
from src.functions.career import export_service, work_queue
from src.resources import db_ops
from src.settings import ModelPrice, settings
from tests.helpers import create_user, login_as
from tests.test_career_qualification import (
    JSON,
    SEED,
    FakeModel,
    _add,
    _csrf,
    _import_and_approve,
    _rows,
)

URL = "/career/export"
CONFIRMATION = "REF-EXPORT-7421"
RESUME_BYTES = b"Synthetic resume body for the export test."
DISPOSITION = re.compile(r'attachment; filename="career-export-\d{8}-\d{6}\.json"')
POPULATED = [
    "profile_versions",
    "policy_versions",
    "resumes",
    "companies",
    "opportunities",
    "opportunity_sources",
    "job_snapshots",
    "assessments",
    "applications",
    "events",
    "ai_usage",
]


@pytest.fixture
def filled(logged_in_client, monkeypatch):
    """The admin with every career area filled in (the smoke script's setup)."""
    client = logged_in_client
    monkeypatch.setattr(settings, "career_enabled", True)
    monkeypatch.setattr(settings, "career_ai_enabled", True)
    monkeypatch.setattr(settings, "career_qualification_model", "test-model")
    monkeypatch.setattr(
        settings,
        "career_model_prices",
        {"test-model": ModelPrice(input_per_mtok=1.0, output_per_mtok=10.0)},
    )
    monkeypatch.setattr(work_queue, "call_model", FakeModel())
    _import_and_approve(client, "profile")
    _import_and_approve(client, "policy")
    opp_id = _add(client)
    token = _csrf(client)
    response = client.post(
        "/career/resumes",
        data={"csrf_token": token, "version_label": "General"},
        files={"resume_file": ("r.txt", RESUME_BYTES, "text/plain")},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text[:300]
    resume_id = response.headers["location"].split("/")[-1].split("?")[0]
    response = client.post(
        f"/career/resumes/{resume_id}/approve",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text[:300]
    response = client.post(
        f"/career/applications/new?opportunity={opp_id}",
        data={
            "csrf_token": token,
            "resume_id": resume_id,
            "submitted_on": "2026-11-26",
            "channel": "direct",
            "confirmation": CONFIRMATION,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text[:300]
    return client, opp_id


def _seed_employer():
    return yaml.safe_load(SEED)["profile"]["experience_summary"][0]["employer"]


def _export(client, **extra):
    data = {"csrf_token": _csrf(client, URL), "confirm": "on", **extra}
    return client.post(URL, data=data)


# --- 1-2. page and download ------------------------------------------------------


def test_page_and_unconfirmed_post_are_html(filled):
    client, _ = filled
    assert client.get(URL).status_code == 200
    response = client.post(URL, data={"csrf_token": _csrf(client, URL)})
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Tick this to export." in response.text
    assert "content-disposition" not in response.headers


def test_download_headers(filled):
    client, _ = filled
    response = _export(client)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert DISPOSITION.fullmatch(response.headers["content-disposition"])
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


# --- 3-4. document shape and decryption ------------------------------------------


def test_document_has_every_table_and_data(filled):
    client, _ = filled
    document = _export(client).json()
    assert document["export_schema_version"] == "1"
    datetime.fromisoformat(document["exported_at"])
    for key in export_service.EXPORTED_TABLES:
        assert key in document
        assert isinstance(document[key], list)
    for key in POPULATED:
        assert document[key], f"{key} is empty"


def test_fields_come_out_decrypted(filled):
    client, _ = filled
    document = _export(client).json()
    employer = _seed_employer()
    profile = document["profile_versions"][0]["profile_json"]
    assert isinstance(profile, dict)
    assert profile["employment"][0]["employer"] == employer
    assert document["applications"][0]["confirmation"] == CONFIRMATION
    result = document["assessments"][0]["result"]
    assert result["summary"]
    assert isinstance(document["assessments"][0]["eligibility_reasons"], list)
    assert document["resumes"][0]["extracted_text"] == RESUME_BYTES.decode()


# --- 5. nothing internal or secret -----------------------------------------------


def test_nothing_internal_or_secret(filled):
    client, _ = filled
    text = _export(client, include_resume_files="on").text
    for forbidden in (
        '"encrypted_',
        '"user_id"',
        '"key_version"',
        "gAAAAA",
        '"idempotency_key"',
        '"dedupe_key"',
        '"paused_reason"',
    ):
        assert forbidden not in text, forbidden
    for secret in (settings.session_secret_key, settings.phrase, settings.salt):
        assert secret.get_secret_value() not in text


# --- 6. résumé files -------------------------------------------------------------


def test_resume_file_is_opt_in(filled):
    client, _ = filled
    resume = _export(client).json()["resumes"][0]
    assert resume["file_included"] is False
    assert resume["file_base64"] is None

    document = _export(client, include_resume_files="on").json()
    resume = document["resumes"][0]
    assert resume["file_included"] is True
    assert base64.b64decode(resume["file_base64"]) == RESUME_BYTES


# --- 7-8. isolation and access ---------------------------------------------------


def test_another_user_gets_only_their_own_rows(filled):
    client, _ = filled
    employer = _seed_employer()
    other = create_user(client, roles={"career": True})
    login_as(client, other, roles={"career": True})
    response = _export(client)
    assert response.status_code == 200
    document = response.json()
    for key in export_service.EXPORTED_TABLES:
        assert document[key] == [], key
    assert employer not in response.text
    assert CONFIRMATION not in response.text
    assert "Example Co (fictional)" not in response.text


def test_post_without_csrf_is_403(filled):
    client, _ = filled
    response = client.post(URL, data={"confirm": "on"}, headers=JSON)
    assert response.status_code == 403


def test_user_without_the_career_role_gets_404(filled):
    client, _ = filled
    plain = create_user(client)
    login_as(client, plain)
    assert client.get(URL, headers=JSON).status_code == 404
    # The CSRF check runs before the role check, so the POST needs a session
    # that already carries a token; login_as builds one without it.
    session = {
        "user_identifier": plain,
        "roles": {},
        "is_admin": False,
        "timezone": "UTC",
        "exp": (datetime.now() + timedelta(seconds=settings.max_age)).timestamp(),
        "csrf_token": "test-csrf-token",
    }
    signer = itsdangerous.TimestampSigner(
        str(settings.session_secret_key.get_secret_value())
    )
    client.cookies.clear()
    client.cookies.set(
        "session",
        signer.sign(b64encode(json.dumps(session).encode("utf-8"))).decode("utf-8"),
    )
    response = client.post(
        URL, data={"csrf_token": "test-csrf-token", "confirm": "on"}, headers=JSON
    )
    assert response.status_code == 404


# --- 9. completeness guard -------------------------------------------------------


def test_every_career_table_is_exported_or_left_out_on_purpose():
    career = {
        table.name
        for table in db_tables.async_db.Base.metadata.tables.values()
        if table.name.startswith("career_")
    }
    exported = {t.__tablename__ for t in export_service.EXPORTED_TABLES.values()}
    left_out = {t.__tablename__ for t in export_service.NOT_EXPORTED}
    assert career, "no career tables found"
    assert not exported & left_out
    missing = career - exported - left_out
    assert not missing, f"career tables neither exported nor left out: {missing}"


# --- 10. wrong key ---------------------------------------------------------------


def test_undecryptable_field_is_marked_and_export_still_works(filled):
    client, opp_id = filled
    admin = _rows(client, db_tables.Users)[0].pkid
    row_id = str(uuid.uuid4())
    client.portal.call(
        db_ops.execute_one,
        insert(CareerApplications).values(
            pkid=row_id,
            user_id=admin,
            opportunity_id=opp_id,
            attempt_no=2,
            stage="applied",
            channel="direct",
            encrypted_confirmation=b"not-a-fernet-token",
        ),
    )
    response = _export(client)
    assert response.status_code == 200
    rows = [a for a in response.json()["applications"] if a["pkid"] == row_id]
    assert len(rows) == 1
    assert rows[0]["confirmation"] == export_service.DECRYPT_FAILED
    # the readable rows next to it are unaffected
    assert any(
        a["confirmation"] == CONFIRMATION for a in response.json()["applications"]
    )
