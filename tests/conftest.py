# -*- coding: utf-8 -*-
import os
import re

from tests.env_isolation import strip_app_settings

# First, drop every app setting the developer's shell exported (VS Code's
# python.terminal.useEnvFile exports .env into the terminal); real env vars
# beat everything in pydantic-settings, so MRIE_ENV_FILE="" alone didn't
# keep CAREER_ENABLED, CSP_ENFORCE etc. out. Docker secrets likewise: a
# nonexistent SECRETS_DIR means none are read.
strip_app_settings()
os.environ["SECRETS_DIR"] = "/nonexistent-mrie-test-secrets"

# Hard safety guard - must run before src.main (and everything it transitively
# imports, including src.settings/src.db_init) is ever imported. Settings are
# read once at first import (functools.lru_cache'd in src/settings.py), and
# pydantic-settings gives real environment variables priority over the local
# .env file, so setting these here guarantees the entire test session runs
# against a private in-memory SQLite database and the dev-login bypass - no
# matter what a developer's own .env happens to have configured (e.g.
# DB_DRIVER=sqlite pointing at the real dev database file).
# Tests must never be able to reach a real/shared database.
os.environ["DB_DRIVER"] = "memory"
os.environ["RELEASE_ENV"] = "test"
os.environ["DEV_FAKE_LOGIN_ENABLED"] = "True"
# TestClient talks to "http://testserver" (plain HTTP, no TLS). If
# HTTPS_ONLY is left on (as a developer's local .env may have it, to match
# real deployment), the session cookie comes back marked Secure and never
# gets sent on a later request in the same test - see the documented
# HTTPS_ONLY/plain-HTTP gotcha in CLAUDE.md. Every login-gated test would
# otherwise look logged-in on the first request and unauthenticated on the
# next.
os.environ["HTTPS_ONLY"] = "False"
# Never read the developer's .env: its feature flags (CAREER_ENABLED,
# CSP_ENFORCE, ...) silently changed what ~20 tests saw. Every setting
# comes from its default or from here, as in CI (no .env there either).
# Placeholders, not secrets; any shell or CI value was stripped above.
os.environ["MRIE_ENV_FILE"] = ""
for _name, _value in {
    "PHRASE": "test-phrase-not-a-real-secret",
    "SALT": "test-salt-not-a-real-secret",
    "ADMIN_USER": "test-admin",
    "SESSION_SECRET_KEY": "test-session-secret-not-a-real-secret",
    "REGISTRATION_BOOTSTRAP_TOKEN": "test-bootstrap-token",
    "OPENAI_KEY": "test-openai-key-not-a-real-secret",
}.items():
    os.environ[_name] = _value

import sqlite3  # noqa: E402
import time  # noqa: E402

import itsdangerous.timed  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import event  # noqa: E402
from sqlalchemy.util import await_only  # noqa: E402

from src.db_init import db_config  # noqa: E402
from src.main import app  # noqa: E402
from src.settings import DatabaseDriverEnum, settings  # noqa: E402

assert settings.db_driver == DatabaseDriverEnum.memory, (
    "Refusing to run tests: DB_DRIVER did not resolve to the in-memory test "
    "database. Tests must never run against a real/shared database."
)


# Session cookies are signed with a whole-second wall-clock timestamp, and
# itsdangerous rejects one dated in the future ("Signature age -1 < 0").
# Under the parallel suite, WSL2 steps the wall clock back ~1.7 s every
# ~30 s, so a cookie set by one response was refused on the next request:
# Starlette then treats the session as empty, check_login answers 401, and
# the test lands on /users/login (issue #40). The signer's clock here never
# goes backwards. Real servers slew their clock rather than step it.
_latest_signer_second = 0


def _never_backwards(self) -> int:
    global _latest_signer_second
    now = int(time.time())
    if now < _latest_signer_second:
        return _latest_signer_second
    _latest_signer_second = now
    return now


itsdangerous.timed.TimestampSigner.get_timestamp = _never_backwards


# Building the schema and seeding the demo data took ~0.3 s per test, about
# three quarters of the whole suite's time (issue #40). Each xdist worker
# now builds that database once, keeps it as a template, and copies it into
# every `client` test's fresh database with SQLite's backup API.
#
# The app's "memory" URL is a plain private ":memory:" database (SQLAlchemy
# drops "?cache=shared") held by StaticPool's single connection, so the copy
# has to go into that connection when the engine opens it: the "connect"
# event below. aiosqlite owns the sqlite3 connection on its own thread, so
# the copy runs there, through aiosqlite's job queue (_execute).
_demo_template: sqlite3.Connection | None = None
_restore_demo_template = False


@event.listens_for(db_config.engine.sync_engine, "connect")
def _restore_from_template(dbapi_connection, _connection_record):
    if not _restore_demo_template or _demo_template is None:
        return
    aio_connection = dbapi_connection.driver_connection
    await_only(aio_connection._execute(_demo_template.backup, aio_connection._conn))


@pytest.fixture(scope="session")
def demo_template():
    """The seeded database, built once per worker by the app's own startup
    (create_tables() + seed_demo_data()) and copied out before shutdown."""
    global _demo_template
    if _demo_template is None:
        template = sqlite3.connect(":memory:", check_same_thread=False)

        async def copy_out():
            async with db_config.engine.connect() as connection:
                raw = await connection.get_raw_connection()
                await raw.driver_connection.backup(template)

        with TestClient(app) as test_client:
            test_client.portal.call(copy_out)
        _demo_template = template
    return _demo_template


@pytest.fixture
def client(demo_template):
    # TestClient(app) without a `with` block never runs FastAPI's lifespan
    # (src.resources.startup_event), so DB-backed routes would 500 or
    # silently no-op. The `with` form runs startup on enter and shutdown on
    # exit.
    #
    # Each use of this fixture gets its own in-memory database: shutdown
    # disposes the engine, which closes its only connection, and SQLite
    # discards the database. On enter the engine opens a new connection,
    # _restore_from_template() fills it with a copy of the demo template,
    # and startup then finds the tables and users already there, so it
    # neither recreates nor reseeds them. Tests never see another test's
    # data, but every test sees ~40 demo notes/weblinks, so assertions
    # should look for specific content rather than assume an empty table.
    #
    # The copy applies only while startup runs: a test that builds its own
    # TestClient(app) or reconnects mid-test still gets an empty database,
    # as before.
    global _restore_demo_template
    _restore_demo_template = True
    try:
        with TestClient(app) as test_client:
            _restore_demo_template = False
            yield test_client
    finally:
        _restore_demo_template = False


@pytest.fixture
def logged_in_client(client, request):
    """A `client` already authenticated as the single admin user via the
    dev-login bypass (forced on above), so tests for login-gated routes don't
    each need to run the full WebAuthn ceremony."""
    response = client.get("/users/dev-login", follow_redirects=False)
    assert response.status_code == 303
    # The career tests read each form's hidden token themselves and test
    # missing or foreign tokens on purpose, so they get no default header.
    if not request.module.__name__.rpartition(".")[2].startswith("test_career"):
        attach_csrf_header(client)
    return client


_CSRF_META = re.compile(r'<meta name="csrf-token" content="([^"]+)">')


def attach_csrf_header(client, page: str = "/users/login") -> str:
    """
    Sends the session's CSRF token on every later request from this client,
    as the X-CSRF-Token header (what webauthn.js and htmx do), so tests of
    POST routes don't each have to read the hidden field. Tests that check
    the token itself (tests/test_csrf_forms.py) use a client without it.
    """
    match = _CSRF_META.search(client.get(page).text)
    assert match, "no csrf-token meta tag on " + page
    client.headers["X-CSRF-Token"] = match.group(1)
    return match.group(1)


# Shared fit-gap fixtures (career, gap_rater). pytest loads these after this
# module has run, so the environment isolation above is already in place;
# pytest_plugins belongs only in the root conftest.
pytest_plugins = ["tests.career_gap_fixtures"]
