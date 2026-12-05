# -*- coding: utf-8 -*-
"""
Career module E1a: feature flag, per-user module access, CSRF, the
SchemaForms adapter under the CSP, and the app-shell changes (sidebar link,
no Plausible on /career, the htmx nonce config).

Synthetic data only.
"""

import re
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from pydantic_schemaforms import Field, FormModel, render_form_html_async
from starlette.middleware.sessions import SessionMiddleware

from src.functions.career.forms import form_options
from src.functions.csrf import (
    CSRF_SESSION_KEY,
    csrf_token_is_valid,
    issue_csrf_token,
    require_csrf,
)
from src.functions.module_access import require_module, user_has_module
from src.functions.security_headers import SecurityHeadersMiddleware
from src.resources import templates
from src.settings import settings
from tests.helpers import create_user, login_as

JSON = {"Accept": "application/json"}
SCRIPT_TAG = re.compile(r"<script\b[^>]*>", re.I)
STYLE_TAG = re.compile(r"<style\b[^>]*>", re.I)
NONCE_IN_POLICY = re.compile(r"'nonce-([^']+)'")


def _nonce(response) -> str:
    policy = response.headers.get(
        "content-security-policy-report-only"
    ) or response.headers.get("content-security-policy")
    return NONCE_IN_POLICY.search(policy).group(1)


def _assert_tags_carry_nonce(html: str, nonce: str, pattern=SCRIPT_TAG):
    tags = pattern.findall(html)
    assert tags, "expected tags to check"
    for tag in tags:
        assert f'nonce="{nonce}"' in tag, tag


@pytest.fixture
def career_on(monkeypatch):
    monkeypatch.setattr(settings, "career_enabled", True)


# --- flag and access --------------------------------------------------------


def test_career_is_404_while_disabled(logged_in_client):
    response = logged_in_client.get("/career", headers=JSON)
    assert response.status_code == 404


def test_career_is_404_while_disabled_even_logged_out(client):
    # The flag is checked before the login, so a logged-out visitor can't
    # tell from a login redirect that the module exists.
    response = client.get("/career", headers=JSON)
    assert response.status_code == 404


def test_logged_out_visitor_is_sent_to_login(client, career_on):
    response = client.get("/career", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/users/login"


def test_admin_sees_the_dashboard(logged_in_client, career_on):
    response = logged_in_client.get("/career")
    assert response.status_code == 200
    assert "Nothing here yet" in response.text
    assert "<!--" not in response.text
    _assert_tags_carry_nonce(response.text, _nonce(response))


def test_user_without_the_career_role_gets_404(client, career_on):
    user_id = create_user(client)
    login_as(client, user_id)
    assert client.get("/career", headers=JSON).status_code == 404


def test_user_with_the_career_role_sees_the_dashboard(client, career_on):
    user_id = create_user(client, roles={"career": True})
    login_as(client, user_id, roles={"career": True})
    assert client.get("/career").status_code == 200


def test_access_is_read_from_the_database_not_the_session(client, career_on):
    # A session still claiming the role (granted, then revoked) gets nothing.
    user_id = create_user(client, roles={})
    login_as(client, user_id, roles={"career": True})
    assert client.get("/career", headers=JSON).status_code == 404


def test_session_claiming_admin_is_not_trusted(client, career_on):
    user_id = create_user(client)
    login_as(client, user_id, is_admin=True)
    assert client.get("/career", headers=JSON).status_code == 404


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        (None, False),
        (
            SimpleNamespace(is_active=True, is_locked=False, is_admin=True, roles={}),
            True,
        ),
        (
            SimpleNamespace(
                is_active=True, is_locked=False, is_admin=False, roles={"career": True}
            ),
            True,
        ),
        # Truthy isn't enough: a role must be exactly True.
        (
            SimpleNamespace(
                is_active=True, is_locked=False, is_admin=False, roles={"career": "yes"}
            ),
            False,
        ),
        (
            SimpleNamespace(
                is_active=True, is_locked=False, is_admin=False, roles={"notes": True}
            ),
            False,
        ),
        (
            SimpleNamespace(
                is_active=True, is_locked=False, is_admin=False, roles=None
            ),
            False,
        ),
        (
            SimpleNamespace(is_active=False, is_locked=False, is_admin=True, roles={}),
            False,
        ),
        (
            SimpleNamespace(is_active=True, is_locked=True, is_admin=True, roles={}),
            False,
        ),
    ],
)
def test_user_has_module(user, expected):
    assert user_has_module(user, "career") is expected


def test_unknown_module_is_rejected():
    with pytest.raises(ValueError):
        require_module("nope")


# --- app shell --------------------------------------------------------------


def test_sidebar_shows_career_only_when_enabled(logged_in_client, monkeypatch):
    assert 'href="/career"' not in logged_in_client.get("/notes").text
    monkeypatch.setattr(settings, "career_enabled", True)
    assert 'href="/career"' in logged_in_client.get("/notes").text


def test_plausible_is_skipped_on_career_pages(logged_in_client, career_on, monkeypatch):
    src = "https://plausible.example.test/js/script.js"
    monkeypatch.setitem(templates.env.globals, "plausible_script_src", src)
    monkeypatch.setitem(templates.env.globals, "plausible_domain", "example.test")
    assert src in logged_in_client.get("/notes").text
    assert src not in logged_in_client.get("/career").text


def test_htmx_is_not_given_the_page_nonce(logged_in_client, career_on):
    # With htmx.config.inlineScriptNonce set, htmx puts the page's nonce on
    # every <script> in every swapped fragment, so the CSP no longer stops a
    # script that slipped into one. Forms render as full pages instead.
    for path in ("/career", "/notes"):
        assert "inlineScriptNonce" not in logged_in_client.get(path).text


# --- CSRF -------------------------------------------------------------------


def _request_with_session(session: dict) -> SimpleNamespace:
    return SimpleNamespace(session=session)


def test_issue_csrf_token_is_stable_per_session():
    request = _request_with_session({})
    token = issue_csrf_token(request)
    assert len(token) >= 32
    assert issue_csrf_token(request) == token
    assert request.session[CSRF_SESSION_KEY] == token


@pytest.mark.parametrize(
    ("session", "submitted", "expected"),
    [
        ({CSRF_SESSION_KEY: "tok"}, "tok", True),
        ({CSRF_SESSION_KEY: "tok"}, "other", False),
        ({CSRF_SESSION_KEY: "tok"}, None, False),
        ({CSRF_SESSION_KEY: "tok"}, ["tok"], False),
        ({}, "tok", False),
        ({CSRF_SESSION_KEY: ""}, "", False),
    ],
)
def test_csrf_token_is_valid(session, submitted, expected):
    assert csrf_token_is_valid(_request_with_session(session), submitted) is expected


# --- SchemaForms adapter under the real middleware --------------------------


class SyntheticJob(FormModel):
    title: str = Field(title="Title", min_length=2)
    mode: str = Field(
        "manual",
        title="Mode",
        ui_element="select",
        ui_options={"choices": ["manual", "url"]},
    )
    url: str | None = Field(
        None, title="URL", ui_show_when={"field": "mode", "equals": "url"}
    )


class SyntheticProfile(FormModel):
    headline: str = Field(title="Headline", min_length=3)
    jobs: list[SyntheticJob] = Field(
        default_factory=list, title="Jobs", ui_add_button_label="Add a job"
    )


def _forms_app() -> TestClient:
    """A small app with the real middleware stack's CSP and session layers."""
    app = FastAPI()

    @app.get("/form", response_class=HTMLResponse)
    async def show(request: Request):
        return await render_form_html_async(
            SyntheticProfile, **form_options(request, "/form")
        )

    @app.post(
        "/form", response_class=HTMLResponse, dependencies=[Depends(require_csrf)]
    )
    async def submit(request: Request):
        result = SyntheticProfile.validate(
            await request.form(), **form_options(request, "/form")
        )
        if not result.is_valid:
            return await result.render_with_errors_async()
        return HTMLResponse("saved")

    @app.post("/json", dependencies=[Depends(require_csrf)])
    async def json_post():
        return {"ok": True}

    app.add_middleware(SessionMiddleware, secret_key="test-secret-" + "x" * 32)
    app.add_middleware(SecurityHeadersMiddleware, enforce=True)
    return TestClient(app)


def _csrf_from(html: str) -> str:
    return re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)


def test_schemaforms_output_carries_the_request_nonce():
    response = _forms_app().get("/form")
    assert response.status_code == 200
    nonce = _nonce(response)
    _assert_tags_carry_nonce(response.text, nonce)
    _assert_tags_carry_nonce(response.text, nonce, STYLE_TAG)
    assert "<!--" not in response.text
    assert 'name="csrf_token"' in response.text


def test_failed_validation_rerender_keeps_nonce_and_token():
    forms = _forms_app()
    token = _csrf_from(forms.get("/form").text)
    response = forms.post("/form", data={"csrf_token": token, "headline": "x"})
    assert response.status_code == 200
    assert response.text != "saved"
    _assert_tags_carry_nonce(response.text, _nonce(response))
    assert _csrf_from(response.text) == token


def test_valid_post_with_token_is_accepted():
    forms = _forms_app()
    token = _csrf_from(forms.get("/form").text)
    response = forms.post("/form", data={"csrf_token": token, "headline": "Synthetic"})
    assert response.text == "saved"


def test_post_without_or_with_wrong_token_is_403():
    forms = _forms_app()
    forms.get("/form")
    assert forms.post("/form", data={"headline": "Synthetic"}).status_code == 403
    assert (
        forms.post(
            "/form", data={"csrf_token": "forged", "headline": "Synthetic"}
        ).status_code
        == 403
    )


def test_csrf_header_is_accepted_for_fetch_posts():
    forms = _forms_app()
    token = _csrf_from(forms.get("/form").text)
    assert forms.post("/json", headers={"X-CSRF-Token": token}).json() == {"ok": True}
    assert forms.post("/json", json={}).status_code == 403


def test_login_as_replaces_an_existing_session(logged_in_client, career_on):
    # Guards the helper every isolation test relies on: after login_as, the
    # requests must really run as the other user, not the admin.
    user_id = create_user(logged_in_client)
    login_as(logged_in_client, user_id)
    assert logged_in_client.get("/career", headers=JSON).status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/career/export",
        "/career/profile/approve",
        "/career/resumes",
        "/career/opportunities/new",
        "/career/alerts/read",
    ],
)
def test_posts_are_404_not_403_while_the_module_is_off(logged_in_client, path):
    # The module/access check runs before CSRF, so a POST without a token
    # doesn't reveal that the route exists.
    response = logged_in_client.post(path, data={}, headers=JSON)
    assert response.status_code == 404


def test_posts_are_404_not_403_without_career_access(client, career_on):
    user_id = create_user(client)
    login_as(client, user_id)
    for path in ("/career/export", "/career/profile/approve", "/career/resumes"):
        assert client.post(path, data={}, headers=JSON).status_code == 404, path
