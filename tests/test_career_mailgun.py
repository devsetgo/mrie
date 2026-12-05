# -*- coding: utf-8 -*-
"""
Career email through Mailgun's HTTP API (mailer.py): which transport is
chosen, the request it makes, and how responses map to error codes.

Synthetic values only; an httpx.MockTransport stands in for Mailgun, so
nothing touches the network.
"""

import asyncio
from email import message_from_bytes

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from src.functions.career import mailer
from src.settings import Settings, settings

DOMAIN = "mg.example.com"
KEY = "key-not-a-real-secret"


@pytest.fixture
def mailgun(monkeypatch):
    monkeypatch.setattr(settings, "mailgun_api_key", SecretStr(KEY))
    monkeypatch.setattr(settings, "mailgun_domain", DOMAIN)
    monkeypatch.setattr(settings, "mailgun_base_url", "https://api.mailgun.net")
    monkeypatch.setattr(settings, "career_mail_from", None)
    for name in ("career_smtp_host", "career_smtp_username", "career_smtp_password"):
        monkeypatch.setattr(settings, name, None)


class Mailgun:
    """Records requests; answers with `status`, or raises `error`."""

    def __init__(self, monkeypatch, status=200, error=None):
        self.requests: list[httpx.Request] = []
        self.status, self.error = status, error
        real = httpx.AsyncClient

        def client(**kw):
            return real(transport=httpx.MockTransport(self), **kw)

        monkeypatch.setattr(mailer.httpx, "AsyncClient", client)

    def __call__(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        return httpx.Response(self.status, json={"message": "server text"})


def _send(to="someone@example.com"):
    return asyncio.run(mailer.send(to, "MRIE: test", "Body text"))


def test_mailgun_is_chosen_when_key_and_domain_are_set(mailgun):
    assert mailer.transport() == "mailgun"
    assert mailer.configured()
    assert mailer.sender() == f"MRIE <no-reply@{DOMAIN}>"


@pytest.mark.parametrize(
    ("key", "domain"),
    [(None, DOMAIN), ("  ", DOMAIN), (KEY, None), (KEY, "bad/domain"), (KEY, "nodot")],
)
def test_incomplete_or_unsafe_mailgun_is_not_used(mailgun, monkeypatch, key, domain):
    monkeypatch.setattr(
        settings, "mailgun_api_key", SecretStr(key) if key is not None else None
    )
    monkeypatch.setattr(settings, "mailgun_domain", domain)
    assert mailer.transport() is None
    assert _send() == mailer.NOT_CONFIGURED


def test_mailgun_wins_over_smtp(mailgun, monkeypatch):
    monkeypatch.setattr(settings, "career_smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "career_smtp_username", "user")
    monkeypatch.setattr(settings, "career_smtp_password", SecretStr("pw"))
    monkeypatch.setattr(settings, "career_mail_from", "MRIE <no-reply@example.com>")
    assert mailer.transport() == "mailgun"
    monkeypatch.setattr(settings, "mailgun_domain", None)
    assert mailer.transport() == "smtp"


def test_request_posts_the_mime_message_with_basic_auth(mailgun, monkeypatch):
    server = Mailgun(monkeypatch)
    smtp_called = []
    monkeypatch.setattr(mailer, "_send_blocking", lambda m: smtp_called.append(m))
    assert _send() is None
    assert smtp_called == []
    (request,) = server.requests
    assert request.method == "POST"
    assert str(request.url) == f"https://api.mailgun.net/v3/{DOMAIN}/messages.mime"
    assert request.headers["authorization"].startswith("Basic ")
    import base64

    user, _, password = (
        base64.b64decode(request.headers["authorization"][6:]).decode().partition(":")
    )
    assert (user, password) == ("api", KEY)
    body = request.content
    assert b'name="to"' in body
    assert b"someone@example.com" in body
    # The uploaded MIME carries our headers.
    mime = body[body.index(b"From:") :]
    parsed = message_from_bytes(mime)
    assert parsed["From"] == f"MRIE <no-reply@{DOMAIN}>"
    assert parsed["Auto-Submitted"] == "auto-generated"
    assert parsed["Message-ID"].endswith(f"@{DOMAIN}>")


def test_eu_base_url(mailgun, monkeypatch):
    monkeypatch.setattr(settings, "mailgun_base_url", "https://api.eu.mailgun.net")
    server = Mailgun(monkeypatch)
    assert _send() is None
    assert server.requests[0].url.host == "api.eu.mailgun.net"


def test_explicit_from_is_used(mailgun, monkeypatch):
    monkeypatch.setattr(settings, "career_mail_from", f"Alerts <alerts@{DOMAIN}>")
    server = Mailgun(monkeypatch)
    assert _send() is None
    assert f"Alerts <alerts@{DOMAIN}>".encode() in server.requests[0].content


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, mailer.AUTH),
        (403, mailer.AUTH),
        (400, mailer.REFUSED),
        (404, mailer.REFUSED),
        (429, mailer.RATE_LIMITED),
        (500, mailer.CONNECT),
        (503, mailer.CONNECT),
    ],
)
def test_status_codes_map_to_error_codes(mailgun, monkeypatch, status, code):
    Mailgun(monkeypatch, status=status)
    assert _send() == code


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (httpx.ConnectTimeout("t"), mailer.TIMEOUT),
        (httpx.ReadTimeout("t"), mailer.TIMEOUT),
        (httpx.ConnectError("c"), mailer.CONNECT),
    ],
)
def test_network_errors_map_to_codes(mailgun, monkeypatch, error, code):
    Mailgun(monkeypatch, error=error)
    assert _send() == code


def test_every_code_has_a_label():
    for code in (
        mailer.NOT_CONFIGURED,
        mailer.AUTH,
        mailer.REFUSED,
        mailer.CONNECT,
        mailer.TIMEOUT,
        mailer.RATE_LIMITED,
        mailer.OTHER,
    ):
        assert mailer.ERROR_LABELS[code]


def test_settings_accept_the_sandbox_name_and_only_mailgun_hosts(monkeypatch):
    base = {"phrase": "p", "salt": "s"}
    loaded = Settings(
        _env_file=None,
        **base,
        mailgun_sandbox_domain="sandbox123.mailgun.org",
        mailgun_base_url="https://api.eu.mailgun.net/",
    )
    assert loaded.mailgun_domain == "sandbox123.mailgun.org"
    assert loaded.mailgun_base_url == "https://api.eu.mailgun.net"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **base, mailgun_base_url="https://evil.example.com")
