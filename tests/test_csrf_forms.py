# -*- coding: utf-8 -*-
"""
CSRF tokens on the Notes, Links, About and user routes (the career module
has its own tests): every POST needs the session's token, every POST form
in the templates carries it, and the public pages don't hand anonymous
visitors a session just to hold one.

The other test files' logged-in client sends the token as a header
(conftest.attach_csrf_header); these tests use one that doesn't.
"""

import re
from pathlib import Path

import pytest

from tests.conftest import attach_csrf_header

# Every POST route outside the career module, with an id where it takes one.
# The id needn't exist: the token is checked before the route runs.
POST_ROUTES = [
    "/notes/new",
    "/notes/bulk",
    "/notes/edit/00000000-0000-0000-0000-000000000000",
    "/notes/delete/00000000-0000-0000-0000-000000000000",
    "/notes/ai-fix/00000000-0000-0000-0000-000000000000",
    "/weblinks/new",
    "/weblinks/bulk",
    "/weblinks/update/00000000-0000-0000-0000-000000000000",
    "/weblinks/update/comment/00000000-0000-0000-0000-000000000000",
    "/weblinks/delete/00000000-0000-0000-0000-000000000000",
    "/about/edit",
    "/about/upload-image",
    "/about/generate-from-resume",
    "/users/logout",
    "/users/login/verify",
    "/users/register/verify",
]
JSON = {"Accept": "application/json"}


@pytest.fixture
def bare(client):
    """Logged in (dev login), with no CSRF header."""
    assert client.get("/users/dev-login", follow_redirects=False).status_code == 303
    client.headers.pop("X-CSRF-Token", None)
    return client


@pytest.mark.parametrize("path", POST_ROUTES)
def test_post_without_a_token_is_403(bare, path):
    response = bare.post(path, data={"x": "1"}, headers=JSON)
    assert response.status_code == 403
    assert "Invalid or expired form" in response.json()["detail"]


@pytest.mark.parametrize("path", POST_ROUTES)
def test_post_with_a_wrong_token_is_403(bare, path):
    response = bare.post(path, data={"csrf_token": "not-the-token"}, headers=JSON)
    assert response.status_code == 403
    response = bare.post(
        path, data={"x": "1"}, headers=JSON | {"X-CSRF-Token": "not-the-token"}
    )
    assert response.status_code == 403


def test_the_form_field_is_accepted(bare):
    token = attach_csrf_header(bare)
    bare.headers.pop("X-CSRF-Token")
    response = bare.post(
        "/users/logout", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_the_header_is_accepted(bare):
    attach_csrf_header(bare)
    response = bare.post("/users/logout", follow_redirects=False)
    assert response.status_code == 303


def test_a_token_from_another_session_is_rejected(client):
    # Session A's token...
    assert client.get("/users/dev-login", follow_redirects=False).status_code == 303
    old = attach_csrf_header(client)
    # ...is useless once that session ends.
    client.post("/users/logout", follow_redirects=False)
    assert client.get("/users/dev-login", follow_redirects=False).status_code == 303
    response = client.post(
        "/notes/new", data={"csrf_token": old}, headers=JSON | {"X-CSRF-Token": old}
    )
    assert response.status_code == 403


@pytest.mark.parametrize(
    "path", [p for p in POST_ROUTES if p.startswith(("/notes", "/weblinks", "/about"))]
)
def test_logged_out_post_goes_to_login_not_403(client, path):
    """Login is checked before the token, so the logged-out see the way in."""
    response = client.post(path, data={"x": "1"}, follow_redirects=False)
    assert response.status_code in (302, 303, 307)
    assert "/users/login" in response.headers["location"]


@pytest.mark.parametrize(
    "path", ["/notes/", "/weblinks/", "/about/edit", "/users/login"]
)
def test_app_pages_carry_the_meta_tag_and_htmx_header(bare, path):
    html = bare.get(path).text
    token = re.search(r'<meta name="csrf-token" content="([^"]+)">', html).group(1)
    assert f'"X-CSRF-Token": "{token}"' in html  # <body hx-headers=...>


def test_logout_form_in_the_app_shell_has_the_field(bare):
    html = bare.get("/notes/").text
    form = re.search(
        r'<form method="post" action="/users/logout">(.*?)</form>', html, re.S
    )
    assert form
    assert 'name="csrf_token"' in form.group(1)


@pytest.mark.parametrize("path", ["/", "/about"])
def test_public_pages_give_anonymous_visitors_no_session(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert "csrf-token" not in response.text
    assert 'name="csrf_token"' not in response.text
    assert "set-cookie" not in response.headers


def test_public_page_logout_form_has_the_field_when_logged_in(bare):
    html = bare.get("/about").text
    form = re.search(
        r'<form method="post" action="/users/logout">(.*?)</form>', html, re.S
    )
    assert form
    assert 'name="csrf_token"' in form.group(1)


# Every POST form in a template must carry the token: csrf_field() in the
# older templates, the csrf_token value in the career ones, or a
# pydantic-schemaforms form (which renders its own hidden field).
_POST_FORM = re.compile(
    r"<form\b[^>]*\bmethod=[\"']?post[\"']?[^>]*>(.*?)</form>", re.I | re.S
)


def _post_forms():
    for path in sorted(Path("templates").rglob("*.html")):
        for match in _POST_FORM.finditer(path.read_text()):
            yield str(path), match.group(0)


@pytest.mark.parametrize(("path", "form"), list(_post_forms()))
def test_every_post_form_in_the_templates_has_the_token(path, form):
    assert "csrf_field()" in form or 'name="csrf_token"' in form, path


def test_the_scan_finds_the_forms():
    found = {p for p, _ in _post_forms()}
    assert "templates/notes/new.html" in found
    assert "templates/base_app.html" in found
    assert len(list(_post_forms())) >= 20


def test_js_posts_send_the_header():
    """The fetch() POSTs that aren't forms send X-CSRF-Token."""
    webauthn = Path("static/js/webauthn.js").read_text()
    assert webauthn.count("...CSRF_HEADERS") == 2
    about = Path("templates/about/edit.html").read_text()
    assert "'X-CSRF-Token': csrfToken" in about
    assert about.count("csrfToken") >= 3  # defined, upload headers, fetch headers
