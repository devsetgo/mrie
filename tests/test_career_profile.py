# -*- coding: utf-8 -*-
"""
Career profile (E1b): the stored contract and its form mapping, the seed
import, and the profile routes (wizard, import, approve, discard), with
per-user isolation and encryption at rest.

Synthetic data only: docs/career/SAMPLE_CAREER_PROFILE_SEED.yaml.
"""

import pathlib
import re

import pytest
from sqlalchemy import Select

from src.db_tables import CareerProfiles, CareerProfileVersions
from src.functions.career.profile_domain import (
    FACT_ID_RE,
    canonical_json,
    content_hash,
    profile_from_form,
    profile_to_form,
)
from src.functions.career.profile_import import (
    MAX_IMPORT_CHARS,
    ProfileImportError,
    import_profile,
)
from src.resources import db_ops
from src.settings import settings
from tests.helpers import create_user, login_as

SEED = pathlib.Path("docs/career/SAMPLE_CAREER_PROFILE_SEED.yaml").read_text()
SEED_EMPLOYER = "Alder Vale Insurance Systems (fictional)"
CSRF_RE = re.compile(r'name="csrf_token"[^>]*value="([^"]+)"')
HASH_RE = re.compile(r'name="draft_hash" value="([0-9a-f]{64})"')
JSON = {"Accept": "application/json"}


@pytest.fixture
def career_on(monkeypatch):
    monkeypatch.setattr(settings, "career_enabled", True)


def _form(**overrides) -> dict:
    """Minimal valid ProfileForm data (result.data shape)."""
    data = {
        "basics": {"authorized_to_work": "yes", "sponsorship_required": "no"},
        "employment": {
            "roles": [
                {
                    "employer": "Example Co (fictional)",
                    "title": "Engineering Manager",
                    "start": "2020-01",
                    "end": None,
                    "facts": [
                        {
                            "fact_id": None,
                            "statement": "Led a team of 9.",
                            "verification": "owner_confirmed",
                        },
                    ],
                }
            ]
        },
        "leadership": {"annual_budget": 1500000, "budget_currency": "USD"},
        "education": {"education": []},
        "skills": {
            "skill_groups": [
                {"category": "Languages", "skills": "Python, SQL, python, "}
            ]
        },
    }
    data.update(overrides)
    return data


# --- the stored contract ----------------------------------------------------


def test_new_facts_get_well_formed_ids():
    profile = profile_from_form(_form())
    (fact,) = profile.employment[0].facts
    assert FACT_ID_RE.match(fact.id)


def test_fact_ids_survive_an_edit_round_trip():
    profile = profile_from_form(_form())
    again = profile_from_form(profile_to_form(profile))
    assert again.fact_ids() == profile.fact_ids()
    assert content_hash(again) == content_hash(profile)


def test_forged_or_repeated_fact_ids_are_replaced():
    data = _form()
    data["employment"]["roles"][0]["facts"] = [
        {
            "fact_id": "f-0000000a",
            "statement": "First.",
            "verification": "owner_confirmed",
        },
        {
            "fact_id": "f-0000000a",
            "statement": "Second.",
            "verification": "owner_confirmed",
        },
        {
            "fact_id": '" onload="x',
            "statement": "Third.",
            "verification": "owner_confirmed",
        },
    ]
    ids = [f.id for f in profile_from_form(data).employment[0].facts]
    assert ids[0] == "f-0000000a"
    assert len(set(ids)) == 3
    assert all(FACT_ID_RE.match(i) for i in ids)


def test_tags_are_trimmed_and_deduplicated():
    profile = profile_from_form(_form())
    assert profile.skill_groups[0].skills == ("Python", "SQL")


def test_budget_is_stored_in_minor_units():
    profile = profile_from_form(_form())
    assert profile.leadership.annual_budget_minor == 150_000_000
    assert profile_to_form(profile)["leadership"]["annual_budget"] == 1_500_000


def test_canonical_json_is_stable():
    profile = profile_from_form(_form())
    assert canonical_json(profile) == canonical_json(profile.model_copy())


# --- import -----------------------------------------------------------------


def test_seed_imports_completely():
    result = import_profile(SEED)
    profile = result.profile
    assert len(profile.employment) == 6
    assert profile.employment[0].employer == SEED_EMPLOYER
    assert all(
        f.verification == "imported" for r in profile.employment for f in r.facts
    )
    assert profile.leadership.peak_org_size == 44
    assert profile.work_eligibility.authorized_to_work == "yes"
    assert profile.work_eligibility.sponsorship_required == "no"
    assert "search_policy" in result.ignored


def test_import_stores_no_citizenship():
    text = SEED.replace("us_citizen: true", "us_citizen: false")
    profile = import_profile(text).profile
    # Not a citizen says nothing about authorization.
    assert profile.work_eligibility.authorized_to_work == "unknown"
    assert "citizen" not in canonical_json(profile).lower()


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("schema_version: [unclosed", "valid YAML"),
        ("- a list", "mapping"),
        ('schema_version: "other"\nprofile: {}', "schema_version"),
        ('schema_version: "draft-1.0"', "no profile section"),
        ("x" * (MAX_IMPORT_CHARS + 1), "too large"),
        (
            'schema_version: "draft-1.0"\nprofile:\n  experience_summary:\n'
            '    - {employer: E, title: T, start: "2021-13"}',
            "don't fit",
        ),
        # yaml.safe_load refuses Python object tags.
        (
            'schema_version: "draft-1.0"\nprofile: !!python/object:os.system {}',
            "valid YAML",
        ),
    ],
)
def test_bad_imports_are_refused_with_a_message(text, message):
    with pytest.raises(ProfileImportError, match=message):
        import_profile(text)


# --- routes -----------------------------------------------------------------


def _csrf(client, path="/career/profile") -> str:
    return CSRF_RE.search(client.get(path).text).group(1)


def _import_seed(client, replace=False):
    data = {"csrf_token": _csrf(client, "/career/profile/import"), "seed_text": SEED}
    if replace:
        data["replace_draft"] = "on"
    return client.post("/career/profile/import", data=data, follow_redirects=False)


def _approve(client, draft_hash=None):
    if draft_hash is None:
        draft_hash = HASH_RE.search(client.get("/career/profile").text).group(1)
    return client.post(
        "/career/profile/approve",
        data={"csrf_token": _token(client), "draft_hash": draft_hash},
        follow_redirects=False,
    )


def _token(client) -> str:
    # The import form always carries the token; the profile page only does
    # when there's a draft to approve or discard.
    return _csrf(client, "/career/profile/import")


def _rows(client, table, user_id):
    return client.portal.call(
        db_ops.read_query, Select(table).where(table.user_id == user_id)
    )


def _admin_id(client):
    from src.db_tables import Users

    users = client.portal.call(
        db_ops.read_query, Select(Users).where(Users.is_admin.is_(True))
    )
    return users[0].pkid


def test_empty_profile_page(logged_in_client, career_on):
    response = logged_in_client.get("/career/profile")
    assert response.status_code == 200
    assert "No approved profile yet" in response.text


def test_import_then_approve(logged_in_client, career_on):
    response = _import_seed(logged_in_client)
    assert response.status_code == 303
    assert response.headers["location"] == "/career/profile?msg=imported"

    page = logged_in_client.get("/career/profile").text
    assert SEED_EMPLOYER in page
    assert "Approve this draft" in page

    response = _approve(logged_in_client)
    assert response.headers["location"] == "/career/profile?msg=approved"
    page = logged_in_client.get("/career/profile?msg=approved").text
    assert "Approved profile</strong>, version 1" in page
    assert "Approve this draft" not in page
    assert SEED_EMPLOYER in page


def test_approving_an_unchanged_profile_makes_no_new_version(
    logged_in_client, career_on
):
    _import_seed(logged_in_client)
    _approve(logged_in_client)
    _import_seed(logged_in_client)
    response = _approve(logged_in_client)
    assert response.headers["location"] == "/career/profile?msg=unchanged"
    rows = _rows(logged_in_client, CareerProfileVersions, _admin_id(logged_in_client))
    assert len(rows) == 1


def test_approve_refuses_a_draft_that_changed(logged_in_client, career_on):
    _import_seed(logged_in_client)
    response = _approve(logged_in_client, draft_hash="0" * 64)
    assert response.headers["location"] == "/career/profile?msg=stale"
    assert (
        _rows(logged_in_client, CareerProfileVersions, _admin_id(logged_in_client))
        == []
    )


def test_approve_without_a_draft(logged_in_client, career_on):
    response = _approve(logged_in_client, draft_hash="0" * 64)
    assert response.headers["location"] == "/career/profile?msg=no_draft"


def test_import_does_not_overwrite_a_draft_unless_asked(logged_in_client, career_on):
    _import_seed(logged_in_client)
    response = _import_seed(logged_in_client)
    assert response.status_code == 200
    assert "Replace my current draft" in response.text
    assert "already have a draft" in response.text
    assert _import_seed(logged_in_client, replace=True).status_code == 303


def test_discard_draft(logged_in_client, career_on):
    _import_seed(logged_in_client)
    page = logged_in_client.get("/career/profile").text
    response = logged_in_client.post(
        "/career/profile/discard",
        data={"csrf_token": CSRF_RE.search(page).group(1)},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/career/profile?msg=discarded"
    assert "Approve this draft" not in logged_in_client.get("/career/profile").text


def test_unknown_message_key_shows_nothing(logged_in_client, career_on):
    page = logged_in_client.get("/career/profile?msg=<b>x</b>").text
    assert "<b>x</b>" not in page
    assert 'role="status"' not in page


@pytest.mark.parametrize(
    "path",
    [
        "/career/profile/import",
        "/career/profile/approve",
        "/career/profile/discard",
        "/career/profile/edit",
    ],
)
def test_profile_posts_need_the_csrf_token(logged_in_client, career_on, path):
    logged_in_client.get("/career/profile")
    response = logged_in_client.post(path, data={"draft_hash": "x"}, headers=JSON)
    assert response.status_code == 403


def test_draft_and_versions_are_encrypted_at_rest(logged_in_client, career_on):
    _import_seed(logged_in_client)
    admin = _admin_id(logged_in_client)
    (row,) = _rows(logged_in_client, CareerProfiles, admin)
    assert b"Alder Vale" not in row.encrypted_draft
    _approve(logged_in_client)
    (version,) = _rows(logged_in_client, CareerProfileVersions, admin)
    assert b"Alder Vale" not in version.encrypted_profile_json
    assert version.user_id == admin
    assert version.key_version == 1


def test_wizard_walkthrough_saves_a_draft(logged_in_client, career_on):
    client = logged_in_client
    page = client.get("/career/profile/edit")
    assert page.status_code == 200
    assert "<!--" not in page.text
    steps = [
        {"basics.authorized_to_work": "yes", "basics.sponsorship_required": "no"},
        {
            "employment.roles[0].employer": "Example Co (fictional)",
            "employment.roles[0].title": "Engineering Manager",
            "employment.roles[0].start": "2020-01",
            "employment.roles[0].facts[0].statement": "Led a team of nine engineers.",
            "employment.roles[0].facts[0].verification": "owner_confirmed",
        },
        {"leadership.budget_currency": "USD"},
        {},
        {"skills.industries": "Logistics"},
    ]
    html = page.text
    for number, fields in enumerate(steps):
        response = client.post(
            "/career/profile/edit",
            data={
                "csrf_token": CSRF_RE.search(html).group(1),
                "_sf_wizard_step": str(number),
                **fields,
            },
            follow_redirects=False,
        )
        assert response.status_code == 200, (number, response.text[:500])
        html = response.text
    # The review step: Submit is the final submit.
    response = client.post(
        "/career/profile/edit",
        data={
            "csrf_token": CSRF_RE.search(html).group(1),
            "_sf_wizard_step": str(len(steps)),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/career/profile?msg=saved"
    page = client.get("/career/profile").text
    assert "Example Co (fictional)" in page
    assert "Led a team of nine engineers." in page


def test_wizard_step_errors_are_shown(logged_in_client, career_on):
    html = logged_in_client.get("/career/profile/edit").text
    logged_in_client.post(
        "/career/profile/edit",
        data={"csrf_token": CSRF_RE.search(html).group(1), "_sf_wizard_step": "0"},
    )
    response = logged_in_client.post(
        "/career/profile/edit",
        data={
            "csrf_token": CSRF_RE.search(html).group(1),
            "_sf_wizard_step": "1",
            "employment.roles[0].employer": "E",
            "employment.roles[0].title": "T",
            "employment.roles[0].start": "2021-08",
            "employment.roles[0].end": "2020-01",
        },
    )
    assert response.status_code == 200
    assert "End month is before the start month." in response.text


# --- isolation ----------------------------------------------------------------


def test_another_user_sees_none_of_the_profile(logged_in_client, career_on):
    _import_seed(logged_in_client)
    _approve(logged_in_client)
    _import_seed(logged_in_client, replace=True)
    admin_hash = HASH_RE.search(logged_in_client.get("/career/profile").text)

    other = create_user(logged_in_client, roles={"career": True})
    login_as(logged_in_client, other, roles={"career": True})
    page = logged_in_client.get("/career/profile").text
    assert SEED_EMPLOYER not in page
    assert "No approved profile yet" in page
    assert "Approve this draft" not in page
    assert SEED_EMPLOYER not in logged_in_client.get("/career/profile/edit").text
    assert "Approved, version" not in logged_in_client.get("/career").text

    # The admin's draft hash is no use to them: they have no draft.
    response = _approve(
        logged_in_client, draft_hash=admin_hash.group(1) if admin_hash else "0" * 64
    )
    assert response.headers["location"] == "/career/profile?msg=no_draft"
    assert _rows(logged_in_client, CareerProfileVersions, other) == []


def test_another_users_discard_leaves_the_admin_draft(logged_in_client, career_on):
    _import_seed(logged_in_client)
    admin = _admin_id(logged_in_client)
    other = create_user(logged_in_client, roles={"career": True})
    login_as(logged_in_client, other, roles={"career": True})
    logged_in_client.post(
        "/career/profile/discard", data={"csrf_token": _token(logged_in_client)}
    )
    (row,) = _rows(logged_in_client, CareerProfiles, admin)
    assert row.encrypted_draft is not None


@pytest.mark.parametrize(
    "path", ["/career/profile", "/career/profile/edit", "/career/profile/import"]
)
def test_profile_pages_are_404_without_career_access(client, career_on, path):
    user = create_user(client)
    login_as(client, user)
    assert client.get(path, headers=JSON).status_code == 404


def test_reimport_reuses_fact_ids():
    first = import_profile(SEED).profile
    from src.functions.career.profile_domain import known_fact_ids

    again = import_profile(SEED, known_fact_ids(first)).profile
    assert again.fact_ids() == first.fact_ids()
    assert content_hash(again) == content_hash(first)


def test_a_known_id_is_not_reused_twice():
    from src.functions.career.profile_domain import known_fact_ids

    data = _form()
    data["employment"]["roles"][0]["facts"] = [
        {
            "fact_id": None,
            "statement": "Led a team of 9.",
            "verification": "owner_confirmed",
        },
        {
            "fact_id": None,
            "statement": "led  a team of 9.",
            "verification": "owner_confirmed",
        },
    ]
    known = known_fact_ids(profile_from_form(_form()))
    ids = [f.id for f in profile_from_form(data, known).employment[0].facts]
    assert ids[0] == next(iter(known.values()))
    assert len(set(ids)) == 2


def test_every_wizard_step_can_be_left_empty(logged_in_client, career_on):
    # A step with nothing filled in posts no fields; it must still pass
    # (someone with no degree must get past Education).
    html = logged_in_client.get("/career/profile/edit").text
    for number in range(5):
        response = logged_in_client.post(
            "/career/profile/edit",
            data={
                "csrf_token": CSRF_RE.search(html).group(1),
                "_sf_wizard_step": str(number),
            },
            follow_redirects=False,
        )
        assert response.status_code == 200, number
        assert "Field required" not in response.text, number
        html = response.text
    response = logged_in_client.post(
        "/career/profile/edit",
        data={"csrf_token": CSRF_RE.search(html).group(1), "_sf_wizard_step": "5"},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/career/profile?msg=saved"


def test_unusable_wizard_state_is_dropped_not_an_error(logged_in_client, career_on):
    from src.functions.career.profile_service import profile_store

    admin = _admin_id(logged_in_client)
    logged_in_client.portal.call(
        profile_store.save_wizard_state, admin, {"version": 99, "junk": True}
    )
    assert logged_in_client.get("/career/profile/edit").status_code == 200
    (row,) = _rows(logged_in_client, CareerProfiles, admin)
    assert row.encrypted_wizard_state is None
