# -*- coding: utf-8 -*-
"""
Career qualification queue: queueing, the spend gate, the mocked model call,
failures and retries, leases, per-user isolation and the wire request.

Synthetic data only (docs/career/SAMPLE_CAREER_PROFILE_SEED.yaml). The model
call is always replaced; nothing touches the network.
"""

import asyncio
import json
import pathlib
import re
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace

import pytest
from sqlalchemy import Select, update

from src.db_tables import (
    CareerAssessments,
    CareerUsageLedger,
    CareerWorkItems,
    Users,
)
from src.functions import openai_api
from src.functions.career import qualification, work_queue
from src.functions.career.policy_domain import FIT_DIMENSIONS
from src.functions.career.qualification_schema import QualificationOutput
from src.functions.career.work_queue import QueueResult, RunResult
from src.functions.module_access import ModuleUser
from src.resources import db_ops
from src.settings import ModelPrice, settings
from tests.helpers import create_user, login_as

CSRF_RE = re.compile(r'name="csrf_token"[^>]*value="([^"]+)"')
HASH_RE = re.compile(r'name="draft_hash" value="([0-9a-f]{64})"')
JSON = {"Accept": "application/json"}
NEW = "/career/opportunities/new"
SEED = pathlib.Path("docs/career/SAMPLE_CAREER_PROFILE_SEED.yaml").read_text()
SENTENCE = "Lead four engineering teams modernizing fictional claims platforms. "
LONG = SENTENCE * 8
RATINGS = [4, 4, 4, 3, None, None]
SUMMARY = "Synthetic qualification summary."
EXCLUDED = "Example Excluded Employer (fictional)"


# --- helpers --------------------------------------------------------------------


def _rows(client, table, user_id=None):
    query = Select(table)
    if user_id is not None:
        query = query.where(table.user_id == user_id)
    return client.portal.call(db_ops.read_query, query)


def _admin_id(client):
    users = client.portal.call(
        db_ops.read_query, Select(Users).where(Users.is_admin.is_(True))
    )
    return users[0].pkid


def _csrf(client, path=NEW):
    return CSRF_RE.search(client.get(path).text).group(1)


def _import_and_approve(client, slug, seed=SEED):
    token = _csrf(client, f"/career/{slug}/import")
    client.post(
        f"/career/{slug}/import",
        data={"csrf_token": token, "seed_text": seed},
        follow_redirects=False,
    )
    draft_hash = HASH_RE.search(client.get(f"/career/{slug}").text).group(1)
    response = client.post(
        f"/career/{slug}/approve",
        data={"csrf_token": token, "draft_hash": draft_hash},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text[:300]


def _add(
    client, title="Director of Engineering", company="Example Co (fictional)", text=LONG
):
    response = client.post(
        NEW,
        data={
            "csrf_token": _csrf(client),
            "source_label": "Company site",
            "work_mode": "unknown",
            "title": title,
            "company": company,
            "description": text,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text[:300]
    match = re.fullmatch(
        r"/career/opportunities/([0-9a-f-]{36})\?msg=(added|existing)",
        response.headers["location"],
    )
    assert match, response.headers["location"]
    return match.group(1)


def _assess(client, opp_id, token=None, **kw):
    return client.post(
        f"/career/opportunities/{opp_id}/assess",
        data={"csrf_token": token or _csrf(client)},
        follow_redirects=False,
        **kw,
    )


def _page(client, opp_id):
    return client.get(f"/career/opportunities/{opp_id}").text


def _enqueue(client, user_id, opp_id):
    return client.portal.call(work_queue.enqueue_qualification, user_id, opp_id)


def _items(client, user_id=None):
    return _rows(client, CareerWorkItems, user_id)


def _set_item(client, item_id, **values):
    client.portal.call(
        db_ops.execute_one,
        update(CareerWorkItems).where(CareerWorkItems.pkid == item_id).values(**values),
    )


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _past():
    return _now() - timedelta(hours=1)


def _valid_output(envelope, ratings=RATINGS, cite_bad=False):
    job_id = sorted(envelope.paragraph_ids)[0]
    fact_id = sorted(envelope.fact_ids)[0]
    names = list(FIT_DIMENSIONS)

    def dim(name, match):
        return {
            "dimension": name,
            "match": match,
            "confidence": "high",
            "job_evidence_ids": ["j999"]
            if cite_bad and match is not None
            else [job_id],
            "profile_fact_ids": [fact_id],
            "rationale": "Synthetic rationale",
        }

    unknown = {"value": None, "evidence_ids": []}
    scope = dict.fromkeys(
        (
            "team_size",
            "manages_managers",
            "reports_to",
            "budget_authority",
            "strategic_authority",
            "business_breadth",
        ),
        unknown,
    )
    return QualificationOutput.model_validate(
        {
            "schema_version": "1.0",
            "summary": SUMMARY,
            "job_requirements": {
                "education": {
                    "classification": "not_stated",
                    "required_discipline": None,
                    "candidate_meets": "unknown",
                    "evidence_ids": [],
                },
                "work_authorization": {"requirement": "not_stated", "evidence_ids": []},
                "mandatory_requirements": [],
            },
            "scope": scope
            | {"relative_level": "comparable", "relative_level_rationale": "r"},
            "dimensions": [dim(n, m) for n, m in zip(names, ratings, strict=True)],
            "differentiators": [],
            "barriers": [],
            "questions": [],
            "confidence": "medium",
            "recommended_review": "apply",
            "resume_variant_suggestion": None,
        }
    )


class FakeAPIError(Exception):
    """Shaped like openai's APIStatusError: status_code and the JSON body."""

    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code
        self.body = {"message": message, "type": "invalid_request_error"}


class FakeModel:
    """Stands in for work_queue.call_model and records every envelope."""

    def __init__(self):
        self.mode = "ok"
        self.envelopes = []
        self.models = []
        self.input_tokens = 1200
        self.output_tokens = 400

    async def __call__(self, model, envelope, max_output_tokens):
        self.envelopes.append(envelope)
        self.models.append(model)
        if self.mode == "error":
            raise RuntimeError("boom")
        if self.mode == "rejected":
            raise FakeAPIError(400, "Unsupported parameter: 'max_output_tokens'")
        if self.mode == "invalid_output":
            raise qualification.InvalidModelOutput("bad", 100, 50)
        if self.mode == "output_limit":
            raise qualification.OutputLimitReached("cut", 100, max_output_tokens)
        output = _valid_output(envelope, cite_bad=self.mode == "bad_evidence")
        return qualification.ModelAnswer(output, self.input_tokens, self.output_tokens)


def _other_user_with_documents(client):
    """A second career user with their own approved profile and policy."""
    other = create_user(client, roles={"career": True})
    login_as(client, other, roles={"career": True})
    _import_and_approve(client, "profile")
    _import_and_approve(client, "policy")
    return other


# --- fixtures -------------------------------------------------------------------


@pytest.fixture
def career_on(monkeypatch):
    monkeypatch.setattr(settings, "career_enabled", True)


@pytest.fixture
def ai_on(monkeypatch):
    monkeypatch.setattr(settings, "career_ai_enabled", True)
    monkeypatch.setattr(settings, "career_qualification_model", "test-model")
    monkeypatch.setattr(
        settings,
        "openai_model_prices",
        {"test-model": ModelPrice(input_per_mtok=1.0, output_per_mtok=10.0)},
    )


@pytest.fixture
def fake(monkeypatch):
    model = FakeModel()
    monkeypatch.setattr(work_queue, "call_model", model)
    return model


@pytest.fixture
def client_(logged_in_client, career_on):
    return logged_in_client


@pytest.fixture
def approved(client_):
    _import_and_approve(client_, "profile")
    _import_and_approve(client_, "policy")
    return client_


@pytest.fixture
def user(approved):
    return ModuleUser(user_id=_admin_id(approved), is_admin=True, timezone="UTC")


# --- 1-2. queueing --------------------------------------------------------------


def test_no_profile(client_):
    opp = _add(client_)
    assert _enqueue(client_, _admin_id(client_), opp) == (QueueResult.NO_PROFILE, None)


def test_profile_but_no_policy(client_):
    _import_and_approve(client_, "profile")
    opp = _add(client_)
    assert _enqueue(client_, _admin_id(client_), opp) == (QueueResult.NO_POLICY, None)


def test_incomplete_opportunity(approved):
    opp = _add(approved, text="Too short.")
    result, item = _enqueue(approved, _admin_id(approved), opp)
    assert (result, item) == (QueueResult.INCOMPLETE, None)
    assert _items(approved) == []


def test_unknown_and_other_users_opportunity_not_found(approved):
    admin = _admin_id(approved)
    opp = _add(approved)
    assert _enqueue(approved, admin, "00000000-0000-0000-0000-000000000000") == (
        QueueResult.NOT_FOUND,
        None,
    )
    other = _other_user_with_documents(approved)
    assert _enqueue(approved, other, opp) == (QueueResult.NOT_FOUND, None)


def test_complete_import_queues_one_item_with_only_ids(approved):
    admin = _admin_id(approved)
    opp = _add(approved)
    items = _items(approved, admin)
    assert len(items) == 1
    item = items[0]
    assert item.kind == "qualify"
    # IDs only, plus the baseline flag (E4b: a feed's first run doesn't alert).
    assert set(item.payload_json) == {
        "opportunity_id",
        "snapshot_id",
        "profile_version_id",
        "policy_version_id",
        "alert",
    }
    assert item.payload_json["alert"] is True  # a manual import always alerts
    assert item.payload_json["opportunity_id"] == opp
    blob = json.dumps(item.payload_json)
    assert "engineering" not in blob.lower()
    assert "Example Co" not in blob


def test_queueing_again_is_idempotent(approved):
    admin = _admin_id(approved)
    opp = _add(approved)
    result, item_id = _enqueue(approved, admin, opp)
    assert result == QueueResult.ALREADY_QUEUED
    assert item_id == _items(approved, admin)[0].pkid
    assert len(_items(approved, admin)) == 1


def test_completed_item_is_already_assessed_and_new_profile_queues_again(
    approved, ai_on, fake
):
    admin = _admin_id(approved)
    opp = _add(approved)
    assert _items(approved, admin)[0].state == "completed"
    assert _enqueue(approved, admin, opp)[0] == QueueResult.ALREADY_ASSESSED
    assert len(_items(approved, admin)) == 1

    _import_and_approve(
        approved,
        "profile",
        SEED.replace(
            "Senior Director of Enterprise Engineering", "Director of Platforms"
        ),
    )
    result, item_id = _enqueue(approved, admin, opp)
    assert result == QueueResult.QUEUED
    assert len(_items(approved, admin)) == 2
    assert item_id in {i.pkid for i in _items(approved, admin)}


# --- 3. AI off ------------------------------------------------------------------


def test_ai_off_waits_then_assesses_once_on(approved, monkeypatch, fake):
    admin = _admin_id(approved)
    opp = _add(approved)
    item = _items(approved, admin)[0]
    assert item.state == "pending"
    assert item.last_error_code == "ai_disabled"
    assert item.attempt_count == 0
    assert item.available_at > _now()
    assert _rows(approved, CareerUsageLedger) == []
    assert fake.envelopes == []
    assert "switched off" in _page(approved, opp)

    response = _assess(approved, opp)
    assert response.status_code == 303
    assert response.headers["location"].endswith("?msg=q_queued")
    assert _rows(approved, CareerAssessments, admin) == []  # still off

    monkeypatch.setattr(settings, "career_ai_enabled", True)
    monkeypatch.setattr(settings, "career_qualification_model", "test-model")
    monkeypatch.setattr(
        settings,
        "openai_model_prices",
        {"test-model": ModelPrice(input_per_mtok=1.0, output_per_mtok=10.0)},
    )
    assert _assess(approved, opp).headers["location"].endswith("?msg=q_queued")
    assert len(_rows(approved, CareerAssessments, admin)) == 1


def test_assess_makes_a_waiting_item_due_now(approved):
    admin = _admin_id(approved)
    opp = _add(approved)
    assert _items(approved, admin)[0].available_at > _now()
    # The route also runs the item, which AI-off pushes back again, so check
    # the queueing step on its own.
    result, _ = approved.portal.call(
        partial(work_queue.enqueue_qualification, admin, opp, retry_failed=True)
    )
    assert result == QueueResult.QUEUED
    assert _items(approved, admin)[0].available_at <= _now()


# --- 4. success -----------------------------------------------------------------


def test_success_is_stored_and_shown(approved, ai_on, fake):
    admin = _admin_id(approved)
    opp = _add(approved)
    names = list(FIT_DIMENSIONS)
    # The seed policy's weights, in dimension order.
    weights = dict(zip(names, (25, 25, 15, 15, 10, 10), strict=True))
    rated = [(n, m) for n, m in zip(names, RATINGS, strict=True) if m is not None]
    coverage = sum(weights[n] for n, _ in rated)
    fit = round(sum(weights[n] * m / 4 for n, m in rated) * 100 / coverage)
    assert (fit, coverage) == (95, 80)

    page = _page(approved, opp)
    assert SUMMARY in page
    assert f"Fit <strong>{fit}</strong>" in page
    assert f"evidence coverage <strong>{coverage}%</strong>" in page
    assert "High priority" in page

    rows = _rows(approved, CareerAssessments, admin)
    assert len(rows) == 1
    row = rows[0]
    assert SUMMARY.encode() not in bytes(row.encrypted_result)
    assert row.prompt_version == "v1"
    assert row.prompt_hash == qualification.PROMPT_HASH
    assert row.model == "test-model"
    assert row.cost_micros == 1200 * 1 + 400 * 10
    assert (row.candidate_fit, row.fit_coverage) == (fit, coverage)

    ledger = _rows(approved, CareerUsageLedger, admin)
    assert [(r.status, r.actual_micros) for r in ledger] == [
        ("settled", row.cost_micros)
    ]
    assert _items(approved, admin)[0].state == "completed"
    assert fake.models == ["test-model"]


# --- 5. envelope ----------------------------------------------------------------


def test_envelope_has_citable_text_and_none_of_the_private_values(
    approved, ai_on, fake
):
    _add(approved)
    assert len(fake.envelopes) == 1
    envelope = fake.envelopes[0]
    assert envelope.paragraph_ids
    assert all(i.startswith("j") for i in envelope.paragraph_ids)
    assert any(i.startswith("f-") for i in envelope.fact_ids)
    assert any(re.fullmatch(r"c\d+", i) for i in envelope.fact_ids)
    blob = json.dumps(envelope.payload)
    for private in (
        "165000",
        "200000",
        "Example Excluded Employer",
        "citizen",
        "Madison, WI",
    ):
        assert private.lower() not in blob.lower(), private
    assert "http" not in blob


def test_posting_url_is_not_sent(approved, ai_on, fake, monkeypatch):
    # A pasted posting with a source URL must not leak that URL to the model.
    url = "https://jobs.example.test/posting/12345"
    approved.post(
        NEW,
        data={
            "csrf_token": _csrf(approved),
            "source_label": "Company site",
            "source_url": url,
            "work_mode": "unknown",
            "title": "Director of Engineering",
            "company": "Example Co (fictional)",
            "description": LONG,
        },
        follow_redirects=False,
    )
    for envelope in fake.envelopes:
        assert "jobs.example.test" not in json.dumps(envelope.payload)


# --- 6-8. priority, list, stale -------------------------------------------------


def test_excluded_employer(approved, ai_on, fake):
    opp = _add(approved, company=EXCLUDED)
    page = _page(approved, opp)
    assert "Ruled out by your policy" in page
    assert "excluded list" in page
    assert ">Excluded<" in page
    scores = approved.portal.call(work_queue.latest_scores, _admin_id(approved))
    assert scores[opp].priority == "excluded"


def test_list_shows_priority_and_fit_over_coverage(approved, ai_on, fake):
    _add(approved)
    page = approved.get("/career/opportunities").text
    assert "95 / 80%" in page
    assert "<td>High</td>" in page


def test_old_assessment_is_marked_after_new_profile(approved, ai_on, fake):
    opp = _add(approved)
    assert "Made before your latest profile" not in _page(approved, opp)
    _import_and_approve(
        approved,
        "profile",
        SEED.replace(
            "Senior Director of Enterprise Engineering", "Director of Platforms"
        ),
    )
    page = _page(approved, opp)
    assert "Made before your latest profile" in page
    assert SUMMARY in page


# --- 9-11. failures -------------------------------------------------------------


def test_invalid_evidence_is_billed_but_not_stored(approved, ai_on, fake):
    fake.mode = "bad_evidence"
    admin = _admin_id(approved)
    _add(approved)
    assert _rows(approved, CareerAssessments, admin) == []
    item = _items(approved, admin)[0]
    assert (item.state, item.last_error_code) == ("retry_wait", "invalid_evidence")
    ledger = _rows(approved, CareerUsageLedger, admin)
    assert [r.status for r in ledger] == ["settled"]


def test_invalid_model_output_is_settled_with_its_tokens(approved, ai_on, fake):
    fake.mode = "invalid_output"
    admin = _admin_id(approved)
    _add(approved)
    ledger = _rows(approved, CareerUsageLedger, admin)
    assert [(r.status, r.input_tokens, r.output_tokens) for r in ledger] == [
        ("settled", 100, 50)
    ]
    item = _items(approved, admin)[0]
    assert (item.state, item.last_error_code) == ("retry_wait", "invalid_output")
    assert _rows(approved, CareerAssessments, admin) == []


def test_invalid_output_page_names_the_cause(approved, ai_on, fake):
    fake.mode = "invalid_output"
    opp = _add(approved)
    assert "didn&#39;t match the expected format" in _page(approved, opp)


def test_rejected_request_is_not_retried(approved, ai_on, fake, user):
    # A 400 comes back the same way every time: no retry, no charge.
    fake.mode = "rejected"
    opp = _add(approved)
    assert len(fake.envelopes) == 1
    ledger = _rows(approved, CareerUsageLedger, user.user_id)
    assert [r.status for r in ledger] == ["released"]
    item = _items(approved, user.user_id)[0]
    assert (item.state, item.last_error_code) == ("dead_letter", "api_rejected")
    assert "rejected the request" in _page(approved, opp)


@pytest.mark.parametrize(
    ("status", "permanent"), [(400, True), (404, True), (429, False), (500, False)]
)
def test_permanent_api_errors(status, permanent):
    assert work_queue.is_permanent(FakeAPIError(status, "x")) is permanent
    assert work_queue.is_permanent(RuntimeError("boom")) is False


def test_api_error_detail_has_the_api_message():
    detail = work_queue.api_error_detail(FakeAPIError(400, "Unknown model 'x'"))
    assert detail == "FakeAPIError 400 Unknown model 'x'"


def _stub_output():
    stub = SimpleNamespace(paragraph_ids={"j1"}, fact_ids={"c1"})
    return _valid_output(stub).model_dump()


def test_validation_summary_names_fields_not_values():
    raw = _stub_output()
    raw["dimensions"][0]["dimension"] = "Confidential profile text"
    with pytest.raises(ValueError) as caught:
        QualificationOutput.model_validate(raw)
    summary = qualification.validation_summary(caught.value)
    assert summary == "dimensions.0.dimension: literal_error"
    assert "Confidential" not in summary


def test_over_long_text_is_clipped_not_rejected():
    # The model isn't sent maxLength, so a long posting drew rationales just
    # over it; rejecting them failed every (billed) retry the same way.
    raw = _stub_output()
    raw["dimensions"][0]["rationale"] = "x" * 900
    raw["summary"] = "y" * 900
    raw["questions"] = ["z" * 900]
    output = QualificationOutput.model_validate(raw)
    rationale = output.dimensions[0].rationale
    assert len(rationale) == 500
    assert rationale.endswith("\u2026")
    assert len(output.summary) == 600
    assert len(output.questions[0]) == 500
    short = _stub_output()
    assert QualificationOutput.model_validate(short).summary == short["summary"]


def test_output_limit_is_settled_and_not_retried(approved, ai_on, fake):
    # A cut-off answer fails the same way on every retry, and each is billed.
    fake.mode = "output_limit"
    admin = _admin_id(approved)
    opp = _add(approved)
    assert len(fake.envelopes) == 1
    ledger = _rows(approved, CareerUsageLedger, admin)
    assert [r.status for r in ledger] == ["settled"]
    item = _items(approved, admin)[0]
    assert (item.state, item.last_error_code) == ("dead_letter", "output_limit")
    assert _rows(approved, CareerAssessments, admin) == []
    page = approved.get(f"/career/opportunities/{opp}")
    assert "CAREER_MAX_OUTPUT_TOKENS" in page.text


def test_api_error_releases_then_dead_letters_after_three_attempts(
    approved, ai_on, fake, user
):
    fake.mode = "error"
    admin = user.user_id
    opp = _add(approved)
    ledger = _rows(approved, CareerUsageLedger, admin)
    assert [(r.status, r.error_code) for r in ledger] == [("released", "api_error")]
    item = _items(approved, admin)[0]
    assert (item.state, item.last_error_code, item.attempt_count) == (
        "retry_wait",
        "api_error",
        1,
    )

    for expected_attempt in (2, 3):
        _set_item(approved, item.pkid, available_at=_past())
        result = approved.portal.call(work_queue.run_item, user, item.pkid)
        assert result == RunResult.RETRYING
        current = _items(approved, admin)[0]
        assert current.attempt_count == expected_attempt
    assert current.state == "dead_letter"
    assert "failed after several tries" in _page(approved, opp)

    # A dead item is not claimable, but Assess re-opens it.
    _set_item(approved, item.pkid, available_at=_past())
    assert (
        approved.portal.call(work_queue.run_item, user, item.pkid)
        == RunResult.NOT_CLAIMED
    )
    fake.mode = "ok"
    _assess(approved, opp)
    assert _items(approved, admin)[0].state == "completed"


def test_assess_reopens_a_dead_item(approved, ai_on, fake, user):
    fake.mode = "error"
    opp = _add(approved)
    item = _items(approved, user.user_id)[0]
    _set_item(approved, item.pkid, state="dead_letter", attempt_count=3)
    fake.mode = "ok"
    response = _assess(approved, opp)
    assert response.headers["location"].endswith("?msg=q_queued")
    after = _items(approved, user.user_id)[0]
    assert after.state == "completed"
    assert len(_rows(approved, CareerAssessments, user.user_id)) == 1


def test_assess_reopens_to_pending_with_zero_attempts(approved, monkeypatch, user):
    # AI off, so the re-opened item is left for inspection instead of running.
    opp = _add(approved)
    item = _items(approved, user.user_id)[0]
    _set_item(approved, item.pkid, state="dead_letter", attempt_count=3)
    _assess(approved, opp)
    after = _items(approved, user.user_id)[0]
    assert (after.state, after.attempt_count) == ("pending", 0)


# --- 12. leases -----------------------------------------------------------------


def test_claim_lease_and_fencing(approved, user):
    opp = _add(approved)
    item = _items(approved, user.user_id)[0]
    _set_item(approved, item.pkid, available_at=_past(), last_error_code=None)

    claim = approved.portal.call(work_queue._claim, user.user_id, item.pkid)
    assert claim is not None
    token, payload = claim
    assert payload["opportunity_id"] == opp
    assert approved.portal.call(work_queue._claim, user.user_id, item.pkid) is None

    # A different user can't claim it, even once the lease is stale.
    _set_item(approved, item.pkid, lease_expires_at=_past())
    assert approved.portal.call(work_queue._claim, "someone-else", item.pkid) is None

    # An expired lease can be retaken, and the old token is then fenced out.
    retaken = approved.portal.call(work_queue._claim, user.user_id, item.pkid)
    assert retaken is not None
    assert retaken[0] != token
    assert (
        approved.portal.call(
            partial(
                work_queue._finish, user.user_id, item.pkid, token, state="completed"
            )
        )
        is False
    )
    assert _items(approved, user.user_id)[0].state == "leased"
    assert (
        approved.portal.call(
            partial(
                work_queue._finish,
                user.user_id,
                item.pkid,
                retaken[0],
                state="completed",
            )
        )
        is True
    )
    assert _items(approved, user.user_id)[0].state == "completed"


def test_finish_with_wrong_token_changes_nothing(approved, user):
    _add(approved)
    item = _items(approved, user.user_id)[0]
    _set_item(approved, item.pkid, available_at=_past())
    token, _ = approved.portal.call(work_queue._claim, user.user_id, item.pkid)
    assert (
        approved.portal.call(
            partial(
                work_queue._finish, user.user_id, item.pkid, "wrong", state="completed"
            )
        )
        is False
    )
    after = _items(approved, user.user_id)[0]
    assert (after.state, after.lease_token) == ("leased", token)


# --- 13-14. isolation and security ----------------------------------------------


def test_another_user_cannot_see_or_run_the_assessment(approved, ai_on, fake, user):
    opp = _add(approved)
    item = _items(approved, user.user_id)[0]
    other = _other_user_with_documents(approved)
    token = _csrf(approved)

    assert _assess(approved, opp, token, headers=JSON).status_code == 404
    assert approved.get(f"/career/opportunities/{opp}", headers=JSON).status_code == 404
    assert approved.portal.call(work_queue.latest_assessment, other, opp) is None
    assert approved.portal.call(work_queue.latest_scores, other) == {}
    other_user = ModuleUser(user_id=other, is_admin=False, timezone="UTC")
    assert (
        approved.portal.call(work_queue.run_item, other_user, item.pkid)
        == RunResult.NOT_CLAIMED
    )
    assert _items(approved, other) == []


def test_assess_needs_the_csrf_token(approved):
    opp = _add(approved)
    response = approved.post(
        f"/career/opportunities/{opp}/assess", headers=JSON, follow_redirects=False
    )
    assert response.status_code == 403


# --- 15. call_model -------------------------------------------------------------


def _walk(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def test_wire_schema_has_no_max_length_but_keeps_max_items():
    keys = set(_walk(qualification.WIRE_SCHEMA))
    assert "maxLength" not in keys
    assert "maxItems" in keys


def _id_items(schema):
    """{(definition, field): items} for every *_ids array in the schema."""
    return {
        (name, field): prop["items"]
        for name, definition in schema["$defs"].items()
        for field, prop in definition.get("properties", {}).items()
        if field.endswith("_ids")
    }


def test_wire_schema_limits_each_id_field_to_the_supplied_ids():
    # The model filed profile fact IDs under job evidence (education and
    # scope "evidence_ids"); the request schema now only offers the right set.
    schema = qualification.wire_schema(
        frozenset({"j10", "j2", "j1"}), frozenset({"c1", "f-1a2b3c4d"})
    )
    assert schema["$defs"]["JobParagraphId"]["enum"] == ["j1", "j2", "j10"]
    assert set(schema["$defs"]["ProfileFactId"]["enum"]) == {"c1", "f-1a2b3c4d"}
    items = _id_items(schema)
    for (name, field), item in items.items():
        expected = "ProfileFactId" if field == "profile_fact_ids" else "JobParagraphId"
        assert item == {"$ref": f"#/$defs/{expected}"}, (name, field)
    assert items[("EducationRequirement", "evidence_ids")]["$ref"].endswith(
        "JobParagraphId"
    )
    assert items[("ScopeValue", "evidence_ids")]["$ref"].endswith("JobParagraphId")
    # The shared constant is never modified.
    assert "JobParagraphId" not in qualification.WIRE_SCHEMA["$defs"]


@pytest.mark.parametrize(
    "paragraphs, facts",
    [
        (frozenset({"j1"}), frozenset()),
        (
            frozenset(f"j{i}" for i in range(1, qualification.MAX_ENUM_IDS + 1)),
            frozenset({"c1"}),
        ),
    ],
)
def test_wire_schema_falls_back_to_plain_strings(paragraphs, facts):
    schema = qualification.wire_schema(paragraphs, facts)
    assert "JobParagraphId" not in schema["$defs"]
    assert all(item == {"type": "string"} for item in _id_items(schema).values())


class _Usage:
    input_tokens = 321
    output_tokens = 123


class _Response:
    def __init__(self, text, status="completed", reason=None):
        self.output_text = text
        self.usage = _Usage()
        self.status = status
        self.incomplete_details = (
            type("Details", (), {"reason": reason})() if reason else None
        )


class _FakeClient:
    def __init__(self, text):
        self.calls = []
        self.text = text
        self.status = ("completed", None)
        outer = self

        class Responses:
            async def create(self, **kwargs):
                outer.calls.append(kwargs)
                return _Response(outer.text, *outer.status)

        self.responses = Responses()


def _envelope():
    return qualification.Envelope(
        payload={"job": {"paragraphs": [{"id": "j1", "text": "x"}]}},
        paragraph_ids=frozenset({"j1"}),
        fact_ids=frozenset({"c1"}),
        resume_labels=frozenset(),
    )


def test_call_model_request_shape(monkeypatch):
    envelope = _envelope()
    client = _FakeClient(_valid_output(envelope).model_dump_json())
    monkeypatch.setattr(openai_api, "require_client", lambda purpose: client)

    answer = asyncio.run(qualification.call_model("test-model", envelope, 999))

    (call,) = client.calls
    assert call["store"] is False
    assert call["instructions"] == qualification.PROMPT
    assert call["text"]["format"]["type"] == "json_schema"
    assert call["text"]["format"]["strict"] is True
    assert call["text"]["format"]["schema"] == envelope.schema
    assert call["text"]["format"]["schema"]["$defs"]["JobParagraphId"]["enum"] == ["j1"]
    assert "tools" not in call
    assert call["model"] == "test-model"
    assert call["max_output_tokens"] == 999
    assert (answer.input_tokens, answer.output_tokens) == (321, 123)
    assert answer.output.summary == SUMMARY


def test_call_model_invalid_answer_raises_with_usage(monkeypatch):
    envelope = _envelope()
    data = json.loads(_valid_output(envelope).model_dump_json())
    data["dimensions"][0]["dimension"] = "not-a-dimension"
    client = _FakeClient(json.dumps(data))
    monkeypatch.setattr(openai_api, "require_client", lambda purpose: client)

    with pytest.raises(qualification.InvalidModelOutput) as caught:
        asyncio.run(qualification.call_model("test-model", envelope, 999))
    assert (caught.value.input_tokens, caught.value.output_tokens) == (321, 123)
    assert str(caught.value) == "dimensions.0.dimension: literal_error"


def test_call_model_cut_off_answer_raises_output_limit(monkeypatch):
    envelope = _envelope()
    client = _FakeClient('{"summary": "trunc')
    client.status = ("incomplete", "max_output_tokens")
    monkeypatch.setattr(openai_api, "require_client", lambda purpose: client)

    with pytest.raises(qualification.OutputLimitReached) as caught:
        asyncio.run(qualification.call_model("test-model", envelope, 999))
    assert (caught.value.input_tokens, caught.value.output_tokens) == (321, 123)


def test_assess_on_another_users_job_is_404_even_without_a_profile(approved):
    # Ownership is checked before this user's own setup (I2): a user who
    # hasn't approved a profile yet still gets "not found", not "approve
    # your profile first", for someone else's opportunity.
    opp = _add(approved)
    other = create_user(approved, roles={"career": True})
    login_as(approved, other, roles={"career": True})
    token = _csrf(approved)
    assert _assess(approved, opp, token, headers=JSON).status_code == 404
    assert approved.portal.call(_enqueue_as(other), opp) == "not_found"


def _enqueue_as(user_id):
    async def run(opp_id):
        result, _ = await work_queue.enqueue_qualification(user_id, opp_id)
        return result.value

    return run
