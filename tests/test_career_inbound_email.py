# -*- coding: utf-8 -*-
"""
Career forwarded job-alert email (E5b): the pure link, signature and sender
rules, setting up the forwarding address, the Mailgun webhook, processing the
kept links through the worker pass, and per-user isolation.

Synthetic data only (addresses at example.com, inbound domain in.example.com).
Page fetches (web_discovery.fetch_html) are always replaced; nothing touches
the network.
"""

# ruff: noqa: F401, F811

import hashlib
import hmac
import json
import time
import uuid
from datetime import timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import Select, insert

from src.db_tables import (
    CareerEmailSettings,
    CareerInboundMessages,
    CareerLeads,
    CareerOpportunitySources,
    CareerSearchSources,
    CareerWorkItems,
)
from src.functions.career import inbound_email, web_discovery
from src.functions.encrypt import decrypt_text, encrypt_text
from src.resources import db_ops
from src.settings import settings
from tests.helpers import create_user, login_as

# Fixtures are imported so pytest finds them; F811 is the by-name use below.
from tests.test_career_qualification import (
    JSON,
    _admin_id,
    _csrf,
    _now,
    _other_user_with_documents,
    _rows,
    approved,
    career_on,
    client_,
    user,
)
from tests.test_career_sources import (
    LONG,
    NOT_MATCHING,
    SOURCES,
    _act,
    _opps,
    _pass,
    _runs,
    _sources,
    board,
    env,
    rater,
    search_on,
)
from tests.test_career_web_discovery import (
    LEADS,
    PLAIN_PAGE,
    Pages,
    _items,
    _leads,
    posting_page,
)

DOMAIN = "in.example.com"
KEY = "whsec-test"
ME = "pro@example.com"
HOOK = "/career/inbound/mailgun"
SUBJECT = "Subject: Your weekly Zebra Analytics alerts"
GOOD_HEADERS = json.dumps(
    [["X-Mailgun-Spf", "Pass"], ["X-Mailgun-Dkim-Check-Result", "Pass"]]
)
BAD_HEADERS = json.dumps(
    [["X-Mailgun-Spf", "Fail"], ["X-Mailgun-Dkim-Check-Result", "None"]]
)
LINK = "https://jobs.example.com/careers/1"


# --- fixtures and helpers -------------------------------------------------------


@pytest.fixture
def inbound(env, monkeypatch):
    monkeypatch.setattr(settings, "career_inbound_domain", DOMAIN)
    monkeypatch.setattr(settings, "mailgun_webhook_signing_key", SecretStr(KEY))
    return env


@pytest.fixture
def pages(monkeypatch):
    fake = Pages()
    monkeypatch.setattr(web_discovery, "fetch_html", fake)
    return fake


def signed(form, key=KEY, ts=None, tok=None):
    ts = ts or str(int(time.time()))
    tok = tok or uuid.uuid4().hex
    sig = hmac.new(key.encode(), (ts + tok).encode(), hashlib.sha256).hexdigest()
    return form | {"timestamp": ts, "token": tok, "signature": sig}


def _confirm(client, user_id, address=ME):
    client.portal.call(
        db_ops.execute_one,
        insert(CareerEmailSettings).values(
            pkid=str(uuid.uuid4()),
            user_id=user_id,
            encrypted_address=encrypt_text(address),
            address_verified_at=_now(),
        ),
    )


def _create_email_source(client, user_id=None):
    token = _csrf(client, SOURCES)
    response = client.post(
        "/career/sources/email", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"{SOURCES}?msg=email_added"
    user_id = user_id or _admin_id(client)
    (row,) = [s for s in _sources(client, user_id) if s.provider == "email"]
    return row


@pytest.fixture
def mail_ready(inbound):
    """Confirmed address plus a forwarding source: (client, source)."""
    _confirm(inbound, _admin_id(inbound))
    return inbound, _create_email_source(inbound)


def _address(source):
    return f"jobs-{source.board_key}@{DOMAIN}"


def _html(*urls):
    return "<html><body>" + "".join(f'<a href="{u}">Job {u}</a>' for u in urls)


def _form(source, links=(LINK,), **over):
    form = {
        "recipient": _address(source),
        "sender": ME,
        "from": f"Me <{ME}>",
        "body-html": _html(*links),
        "message-headers": GOOD_HEADERS,
        "Message-Id": f"<{uuid.uuid4().hex}@mail.example.com>",
        "subject": SUBJECT,
    }
    return {k: v for k, v in (form | over).items() if v is not None}


def _post(client, form, sign=True, **kw):
    form = signed(form, **kw) if sign else form
    return client.post(
        HOOK,
        files={k: (None, v) for k, v in form.items()},
        follow_redirects=False,
    )


def _messages(client, user_id=None):
    return _rows(client, CareerInboundMessages, user_id)


def _source_row(client, pkid):
    (row,) = [s for s in _sources(client) if s.pkid == pkid]
    return row


def _stored_text(client):
    """Every column of every inbound message and source, as one string."""
    parts = []
    for row in _messages(client) + _sources(client):
        parts.extend(repr(getattr(row, c.name)) for c in row.__table__.columns)
    return " ".join(parts)


def _links_of(message):
    return json.loads(decrypt_text(message.encrypted_links))


# --- pure: job_link -------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "https://www.linkedin.com/comm/jobs/view/3812345678?trackingId=abc%3D%3D&refId=x",
        "https://www.linkedin.com/jobs/view/some-title-at-acme-3812345678?trk=email",
        "https://linkedin.com/jobs/view/3812345678/",
    ],
)
def test_linkedin_job_links_become_the_plain_link(raw):
    assert (
        inbound_email.job_link(raw) == "https://www.linkedin.com/jobs/view/3812345678/"
    )


@pytest.mark.parametrize(
    "raw",
    [
        "https://www.linkedin.com/in/someone",
        "https://www.linkedin.com/feed/",
        "https://www.linkedin.com/jobs/collections/recommended/",
        "https://www.linkedin.com/comm/jobs/search?keywords=x",
    ],
)
def test_linkedin_non_job_links_are_dropped(raw):
    assert inbound_email.job_link(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "https://www.indeed.com/rc/clk?jk=0123456789abcdef&fccid=x&vjs=3",
        "https://www.indeed.com/viewjob?jk=0123456789abcdef",
        "https://www.indeed.com/viewjob?from=email&jk=0123456789abcdef&tk=zz",
    ],
)
def test_indeed_links_become_viewjob(raw):
    assert (
        inbound_email.job_link(raw)
        == "https://www.indeed.com/viewjob?jk=0123456789abcdef"
    )


@pytest.mark.parametrize(
    "raw",
    [
        "https://www.indeed.com/rc/clk?fccid=x",
        "https://www.indeed.com/viewjob?jk=short",
        "https://www.indeed.com/viewjob?jk=ZZZZZZZZZZZZZZZZ",
        "https://www.indeed.com/",
    ],
)
def test_indeed_link_without_a_valid_jk_is_dropped(raw):
    assert inbound_email.job_link(raw) is None


@pytest.mark.parametrize(
    "path", ["/jobs/123", "/careers/abc", "/positions/staff-engineer"]
)
def test_generic_job_paths_are_kept_without_tracking(path):
    url = f"https://jobs.example.com{path}?utm_source=email&utm_medium=x&utm_campaign=y"
    result = inbound_email.job_link(url)
    assert result is not None
    assert result.startswith(f"https://jobs.example.com{path}")
    assert "utm_" not in result


@pytest.mark.parametrize(
    "raw",
    [
        "https://jobs.example.com/careers/unsubscribe?u=1",
        "https://jobs.example.com/jobs/optout",
        "https://jobs.example.com/login?next=/jobs/1",
        "https://jobs.example.com/jobs/settings",
        "https://jobs.example.com/privacy",
        "https://jobs.example.com/careers/preferences",
        "mailto:jobs@example.com",
        "javascript:alert(1)",
        "",
        None,
        "ftp://jobs.example.com/jobs/1",
    ],
)
def test_account_plumbing_and_non_http_links_are_dropped(raw):
    assert inbound_email.job_link(raw) is None


def test_a_plain_homepage_is_dropped():
    assert inbound_email.job_link("https://www.example.com/") is None
    assert inbound_email.job_link("https://www.example.com/about") is None


def test_html_entities_are_unescaped():
    result = inbound_email.job_link(
        "https://www.indeed.com/rc/clk?fccid=x&amp;jk=0123456789abcdef&amp;vjs=3"
    )
    assert result == "https://www.indeed.com/viewjob?jk=0123456789abcdef"
    generic = inbound_email.job_link("https://jobs.example.com/jobs/1?a=1&amp;b=2")
    assert "&amp;" not in generic


# --- pure: extract_links --------------------------------------------------------


def test_extract_links_from_html_uses_anchor_text_as_title():
    html = (
        '<p><a href="https://jobs.example.com/careers/1">  Staff   '
        "<b>Engineer</b> </a></p>"
        '<a href="https://jobs.example.com/careers/2">Platform Lead</a>'
    )
    assert inbound_email.extract_links(html, None) == [
        ["https://jobs.example.com/careers/1", "Staff Engineer"],
        ["https://jobs.example.com/careers/2", "Platform Lead"],
    ]


def test_extract_links_from_plain_text():
    text = (
        "New jobs:\nhttps://jobs.example.com/careers/1\n"
        "(https://jobs.example.com/jobs/2) and <https://jobs.example.com/jobs/3>\n"
        "https://www.example.com/ is not one."
    )
    links = inbound_email.extract_links(None, text)
    assert [u for u, _ in links] == [
        "https://jobs.example.com/careers/1",
        "https://jobs.example.com/jobs/2",
        "https://jobs.example.com/jobs/3",
    ]
    assert all(title == "" for _, title in links)


def test_extract_links_dedupes_keeps_order_and_merges_html_and_text():
    html = (
        '<a href="https://jobs.example.com/careers/2">Two</a>'
        '<a href="https://jobs.example.com/careers/1">One</a>'
        '<a href="https://jobs.example.com/careers/2">Two again</a>'
    )
    text = "https://jobs.example.com/careers/1 https://jobs.example.com/careers/3"
    links = inbound_email.extract_links(html, text)
    assert [u for u, _ in links] == [
        "https://jobs.example.com/careers/2",
        "https://jobs.example.com/careers/1",
        "https://jobs.example.com/careers/3",
    ]
    assert links[0][1] == "Two"


def test_extract_links_caps_at_twenty_five():
    html = "".join(
        f'<a href="https://jobs.example.com/careers/{i}">J{i}</a>' for i in range(40)
    )
    links = inbound_email.extract_links(html, None)
    assert len(links) == inbound_email.MAX_LINKS_PER_MESSAGE == 25
    assert links[0][0].endswith("/careers/0")
    assert links[-1][0].endswith("/careers/24")


@pytest.mark.parametrize(
    "html",
    [
        '<a href="https://jobs.example.com/careers/1">unclosed <b>',
        "<a href=><<>>/a><a",
        '<a href="https://jobs.example.com/careers/1"<a href="x">',
        "</a></a><a>",
    ],
)
def test_extract_links_on_malformed_html_does_not_raise(html):
    result = inbound_email.extract_links(html, None)
    assert isinstance(result, list)


def test_extract_links_with_nothing():
    assert inbound_email.extract_links(None, None) == []
    assert inbound_email.extract_links("", "") == []


# --- pure: signature, freshness, recipient, sender ------------------------------


def _key(monkeypatch, value=KEY):
    monkeypatch.setattr(settings, "mailgun_webhook_signing_key", SecretStr(value))


def _sig(ts, tok, key=KEY):
    return hmac.new(key.encode(), (ts + tok).encode(), hashlib.sha256).hexdigest()


def test_signature_ok(monkeypatch):
    _key(monkeypatch)
    assert inbound_email.signature_ok("1700000000", "tok", _sig("1700000000", "tok"))


def test_signature_wrong_key_or_tampered(monkeypatch):
    _key(monkeypatch)
    good = _sig("1700000000", "tok")
    assert not inbound_email.signature_ok(
        "1700000000", "tok", _sig("1700000000", "tok", key="other")
    )
    assert not inbound_email.signature_ok("1700000000", "tok2", good)
    assert not inbound_email.signature_ok("1700000001", "tok", good)
    assert not inbound_email.signature_ok("1700000000", "tok", good[:-1] + "0")


def test_signature_missing_fields_or_key(monkeypatch):
    _key(monkeypatch)
    good = _sig("1700000000", "tok")
    assert not inbound_email.signature_ok("", "tok", good)
    assert not inbound_email.signature_ok("1700000000", "", good)
    assert not inbound_email.signature_ok("1700000000", "tok", "")
    monkeypatch.setattr(settings, "mailgun_webhook_signing_key", None)
    assert not inbound_email.signature_ok("1700000000", "tok", good)


def test_fresh_window():
    now = 1_700_000_000.0
    assert inbound_email.fresh(str(int(now)), now)
    assert inbound_email.fresh(str(int(now) - 14 * 60), now)
    assert inbound_email.fresh(str(int(now) + 14 * 60), now)
    assert not inbound_email.fresh(str(int(now) - 16 * 60), now)
    assert not inbound_email.fresh(str(int(now) + 16 * 60), now)
    assert not inbound_email.fresh("soon", now)
    assert not inbound_email.fresh("", now)
    assert not inbound_email.fresh(None, now)


TOKEN = "abcdefghij0123456789"


def test_token_from_recipient(monkeypatch):
    monkeypatch.setattr(settings, "career_inbound_domain", DOMAIN)
    assert inbound_email.token_from_recipient(f"jobs-{TOKEN}@{DOMAIN}") == TOKEN
    assert inbound_email.token_from_recipient(f"Name <jobs-{TOKEN}@{DOMAIN}>") == TOKEN
    assert (
        inbound_email.token_from_recipient(
            f"Name <JOBS-{TOKEN.upper()}@IN.Example.COM>"
        )
        == TOKEN
    )


def test_token_from_recipient_any_domain(monkeypatch):
    monkeypatch.setattr(settings, "career_inbound_domain", DOMAIN)
    other = f"jobs-{TOKEN}@other.example.com"
    assert inbound_email.token_from_recipient(other) is None
    assert inbound_email.token_from_recipient(other, any_domain=True) == TOKEN
    assert inbound_email.token_from_recipient("x@y.z", any_domain=True) is None


@pytest.mark.parametrize(
    "recipient",
    [
        f"jobs-{TOKEN}@other.example.com",
        f"mail-{TOKEN}@{DOMAIN}",
        f"{TOKEN}@{DOMAIN}",
        f"jobs-{TOKEN[:-1]}@{DOMAIN}",
        f"jobs-{TOKEN}x@{DOMAIN}",
        f"jobs-{TOKEN[:-1]}_@{DOMAIN}",
        f"jobs-{TOKEN[:-1]}-@{DOMAIN}",
        "",
        "not an address",
    ],
)
def test_token_from_recipient_rejects(monkeypatch, recipient):
    monkeypatch.setattr(settings, "career_inbound_domain", DOMAIN)
    assert inbound_email.token_from_recipient(recipient) is None


def test_authenticated():
    def headers(**pairs):
        return json.dumps([[k, v] for k, v in pairs.items()])

    assert inbound_email.authenticated(headers(**{"X-Mailgun-Spf": "Pass"}))
    assert inbound_email.authenticated(
        headers(**{"X-Mailgun-Dkim-Check-Result": "pass"})
    )
    assert inbound_email.authenticated(GOOD_HEADERS)
    assert inbound_email.authenticated(
        headers(**{"X-Mailgun-Spf": "Fail", "X-Mailgun-Dkim-Check-Result": "Pass"})
    )
    assert not inbound_email.authenticated(BAD_HEADERS)
    assert not inbound_email.authenticated(headers(Subject="Pass"))
    assert not inbound_email.authenticated("[]")
    assert not inbound_email.authenticated("")
    assert not inbound_email.authenticated(None)
    assert not inbound_email.authenticated("{not json")
    assert not inbound_email.authenticated('{"X-Mailgun-Spf": "Pass"}')


def test_sender_matches():
    assert inbound_email.sender_matches(ME, "PRO@Example.com")
    assert inbound_email.sender_matches(ME, "", f"Pro Person <{ME.upper()}>")
    assert inbound_email.sender_matches("Pro@Example.com", ME)
    assert not inbound_email.sender_matches(ME, "other@example.com")
    assert not inbound_email.sender_matches(ME, "xpro@example.com")
    assert not inbound_email.sender_matches(ME, "", "")
    assert not inbound_email.sender_matches(ME, "pro@example.com.evil.example")


# --- setup: the Sources page and the email source -------------------------------


def test_page_says_receiving_is_not_set_up(env):
    page = env.get(SOURCES).text
    assert "Receiving email isn&#39;t set up" in page or (
        "Receiving email isn't set up" in page
    )


def test_page_asks_to_confirm_an_address_first(inbound):
    page = inbound.get(SOURCES).text
    assert "Email alerts" in page
    assert "Create my forwarding address" not in page


def test_page_offers_the_forwarding_address_once_confirmed(inbound):
    _confirm(inbound, _admin_id(inbound))
    assert "Create my forwarding address" in inbound.get(SOURCES).text


def test_creating_the_address_makes_one_source(mail_ready):
    client, source = mail_ready
    assert source.provider == "email"
    assert source.user_id == _admin_id(client)
    assert len(source.board_key) == 20
    assert source.board_key.isalnum()
    assert source.board_key == source.board_key.lower()
    token = _csrf(client, SOURCES)
    again = client.post(
        "/career/sources/email", data={"csrf_token": token}, follow_redirects=False
    )
    assert again.status_code == 303
    assert len([s for s in _sources(client) if s.provider == "email"]) == 1
    page = client.get(SOURCES).text
    assert f"jobs-{source.board_key}@{DOMAIN}" in page
    assert "Create my forwarding address" not in page
    assert "Forward job-alert emails" not in page


def test_creating_the_address_when_not_set_up_does_nothing(env):
    token = _csrf(env, SOURCES)
    response = env.post(
        "/career/sources/email", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"{SOURCES}?msg=inbound_off"
    assert _sources(env) == []


def test_creating_the_address_needs_csrf(inbound):
    response = inbound.post("/career/sources/email", data={}, headers=JSON)
    assert response.status_code == 403
    assert _sources(inbound) == []


def test_creating_the_address_without_the_role_is_404(inbound):
    login_as(inbound, create_user(inbound, roles={}))
    response = inbound.post(
        "/career/sources/email", data={"csrf_token": "x"}, headers=JSON
    )
    assert response.status_code == 404
    assert _sources(inbound) == []


def test_creating_the_address_with_the_module_off_is_404(inbound, monkeypatch):
    monkeypatch.setattr(settings, "career_enabled", False)
    response = inbound.post(
        "/career/sources/email", data={"csrf_token": "x"}, headers=JSON
    )
    assert response.status_code == 404
    assert _sources(inbound) == []


# --- the webhook ----------------------------------------------------------------


def test_a_valid_post_keeps_only_the_encrypted_links(mail_ready):
    client, source = mail_ready
    link = "https://jobs.example.com/careers/1?utm_source=email"
    response = _post(client, _form(source, links=[link]))
    assert response.status_code == 200
    (message,) = _messages(client)
    assert message.state == "pending"
    assert message.user_id == _admin_id(client)
    assert message.source_id == source.pkid
    assert message.link_count == 1
    assert message.processed_at is None
    assert b"jobs.example.com" not in message.encrypted_links
    assert _links_of(message) == [[LINK, f"Job {link}"]]
    assert "Zebra" not in _stored_text(client)
    assert SUBJECT not in _stored_text(client)
    row = _source_row(client, source.pkid)
    assert row.next_due_at <= _now()  # due for the next worker pass
    assert row.last_error_code is None


def test_plain_text_only_post_is_accepted(mail_ready):
    client, source = mail_ready
    form = _form(source, **{"body-html": None, "body-plain": f"See {LINK} now"})
    assert _post(client, form).status_code == 200
    (message,) = _messages(client)
    assert [u for u, _ in _links_of(message)] == [LINK]


def test_the_webhook_needs_no_session(mail_ready):
    client, source = mail_ready
    client.cookies.clear()
    assert _post(client, _form(source)).status_code == 200
    assert len(_messages(client)) == 1


def test_the_same_message_id_twice_is_refused(mail_ready):
    client, source = mail_ready
    form = _form(source, **{"Message-Id": "<same@mail.example.com>"})
    assert _post(client, form).status_code == 200
    assert _post(client, form).status_code == 406  # new token each time
    assert len(_messages(client)) == 1


def test_bad_signature_is_refused(mail_ready):
    client, source = mail_ready
    assert _post(client, _form(source), key="wrong-key").status_code == 406
    form = signed(_form(source)) | {"token": "tampered"}
    assert _post(client, form, sign=False).status_code == 406
    unsigned = _form(source)
    assert _post(client, unsigned, sign=False).status_code == 406
    assert _messages(client) == []


def test_a_stale_timestamp_is_refused(mail_ready):
    client, source = mail_ready
    old = str(int(time.time()) - 20 * 60)
    assert _post(client, _form(source), ts=old).status_code == 406
    assert _post(client, _form(source), ts="yesterday").status_code == 406
    assert _messages(client) == []


def test_inbound_not_configured_is_refused(mail_ready, monkeypatch):
    client, source = mail_ready
    monkeypatch.setattr(settings, "mailgun_webhook_signing_key", None)
    assert _post(client, _form(source)).status_code == 406
    monkeypatch.setattr(settings, "mailgun_webhook_signing_key", SecretStr(KEY))
    monkeypatch.setattr(settings, "career_inbound_domain", None)
    assert _post(client, _form(source)).status_code == 406
    assert _messages(client) == []


def test_module_off_is_refused(mail_ready, monkeypatch):
    client, source = mail_ready
    monkeypatch.setattr(settings, "career_enabled", False)
    assert _post(client, _form(source)).status_code == 406
    assert _messages(client) == []


def test_too_large_is_413(mail_ready):
    client, source = mail_ready
    response = client.post(
        HOOK,
        content=b"x" * (10 * 1024 * 1024 + 1),
        headers={"content-type": "multipart/form-data; boundary=zz"},
        follow_redirects=False,
    )
    assert response.status_code == 413
    assert _messages(client) == []


def test_malformed_multipart_is_406(mail_ready):
    client, _ = mail_ready
    response = client.post(
        HOOK,
        content=b"not multipart",
        headers={"content-type": "multipart/form-data; boundary=zz"},
        follow_redirects=False,
    )
    assert response.status_code == 406


@pytest.mark.parametrize(
    "recipient",
    [
        f"jobs-{'z' * 20}@{DOMAIN}",
        f"jobs-short@{DOMAIN}",
        "jobs-" + "a" * 20 + "@other.example.com",
        "nonsense",
        "",
    ],
)
def test_unknown_or_malformed_recipient_is_406(mail_ready, recipient):
    client, source = mail_ready
    assert _post(client, _form(source, recipient=recipient)).status_code == 406
    assert _messages(client) == []


def test_a_disabled_source_is_406(mail_ready):
    client, source = mail_ready
    assert _act(client, source.pkid, "disable").status_code == 303
    assert _post(client, _form(source)).status_code == 406
    assert _messages(client) == []


def test_unconfirmed_address_is_refused_and_shown(inbound):
    # A source can exist without a confirmed address (confirmed then removed).
    _confirm(inbound, _admin_id(inbound))
    source = _create_email_source(inbound)
    inbound.portal.call(
        db_ops.execute_one,
        CareerEmailSettings.__table__.update().values(address_verified_at=None),
    )
    assert _post(inbound, _form(source)).status_code == 406
    assert _messages(inbound) == []
    row = _source_row(inbound, source.pkid)
    assert row.last_error_code == "inbound_sender_not_confirmed"
    assert "Confirm your address on the Email alerts page first" in (
        inbound.get(SOURCES).text
    )


def test_wrong_sender_is_refused_and_shown(mail_ready):
    client, source = mail_ready
    form = _form(
        source, sender="stranger@example.com", **{"from": "Stranger <s@example.com>"}
    )
    assert _post(client, form).status_code == 406
    assert _messages(client) == []
    row = _source_row(client, source.pkid)
    assert row.last_error_code == "inbound_wrong_sender"
    assert (
        "It wasn&#39;t forwarded from your confirmed address"
        in client.get(SOURCES).text
        or "It wasn't forwarded from your confirmed address" in client.get(SOURCES).text
    )


def test_sender_may_match_through_the_from_line(mail_ready):
    client, source = mail_ready
    form = _form(source, sender="bounce@mail.example.com", **{"from": f"Me <{ME}>"})
    assert _post(client, form).status_code == 200


def test_failing_spf_and_dkim_is_refused_and_shown(mail_ready):
    client, source = mail_ready
    form = _form(source, **{"message-headers": BAD_HEADERS})
    assert _post(client, form).status_code == 406
    assert _messages(client) == []
    row = _source_row(client, source.pkid)
    assert row.last_error_code == "inbound_sender_not_authenticated"
    assert "SPF/DKIM" in client.get(SOURCES).text


def test_no_job_links_is_refused_and_shown(mail_ready):
    client, source = mail_ready
    form = _form(source, **{"body-html": '<a href="https://www.example.com/">Home</a>'})
    assert _post(client, form).status_code == 406
    assert _messages(client) == []
    row = _source_row(client, source.pkid)
    assert row.last_error_code == "inbound_no_job_links"
    assert "It had no job links" in client.get(SOURCES).text


def _refusal_shown(client, source, code, text):
    assert _messages(client) == []
    assert _source_row(client, source.pkid).last_error_code == code
    page = client.get(SOURCES).text.replace("&#39;", "'")
    assert text in page


def test_bad_signature_is_shown_on_its_source(mail_ready):
    # A signing key that doesn't match Mailgun's refuses every forward; the
    # user should see that, not only the server log.
    client, source = mail_ready
    assert _post(client, _form(source), key="wrong-key").status_code == 406
    _refusal_shown(
        client, source, "inbound_bad_signature", "Mailgun's signature didn't match"
    )


def test_stale_timestamp_is_shown_on_its_source(mail_ready):
    client, source = mail_ready
    old = str(int(time.time()) - 20 * 60)
    assert _post(client, _form(source), ts=old).status_code == 406
    _refusal_shown(client, source, "inbound_stale", "check the server's clock")


def test_wrong_domain_is_refused_but_shown_on_its_source(mail_ready):
    # The 2026-11 production case: mail sent to the tracking subdomain.
    client, source = mail_ready
    form = _form(source, recipient=f"jobs-{source.board_key}@other.example.com")
    assert _post(client, form).status_code == 406
    _refusal_shown(client, source, "inbound_unknown_recipient", "a different domain")


def test_a_disabled_source_shows_the_refusal(mail_ready):
    client, source = mail_ready
    assert _act(client, source.pkid, "disable").status_code == 303
    assert _post(client, _form(source)).status_code == 406
    assert (
        _source_row(client, source.pkid).last_error_code == "inbound_unknown_recipient"
    )


def test_an_unknown_token_marks_no_source(mail_ready):
    client, source = mail_ready
    form = _form(source, recipient=f"jobs-{'z' * 20}@{DOMAIN}")
    assert _post(client, form).status_code == 406
    assert _source_row(client, source.pkid).last_error_code is None


def test_not_configured_marks_no_source(mail_ready, monkeypatch):
    client, source = mail_ready
    monkeypatch.setattr(settings, "mailgun_webhook_signing_key", None)
    assert _post(client, _form(source)).status_code == 406
    assert _source_row(client, source.pkid).last_error_code is None


def test_an_accepted_message_clears_the_refusal(mail_ready):
    client, source = mail_ready
    _post(client, _form(source, sender="x@example.com", **{"from": "x@example.com"}))
    assert _source_row(client, source.pkid).last_error_code == "inbound_wrong_sender"
    assert _post(client, _form(source)).status_code == 200
    assert _source_row(client, source.pkid).last_error_code is None


def test_the_response_is_never_a_redirect(mail_ready, monkeypatch):
    client, source = mail_ready
    statuses = {
        _post(client, _form(source)).status_code,
        _post(client, _form(source), key="bad").status_code,
        _post(client, _form(source, recipient="x")).status_code,
        _post(
            client, _form(source, sender="a@b.example", **{"from": "a@b.example"})
        ).status_code,
        client.post(HOOK, content=b"", follow_redirects=False).status_code,
    }
    monkeypatch.setattr(settings, "career_enabled", False)
    statuses.add(_post(client, _form(source)).status_code)
    assert statuses <= {200, 406, 413}


# --- processing -----------------------------------------------------------------


def _run(client):
    return _pass(client, "--process", "due")


def _last_run(client):
    return _runs(client)[-1]


def test_a_posting_becomes_an_alerted_opportunity(mail_ready, pages):
    client, source = mail_ready
    pages.pages[LINK] = posting_page()
    assert _post(client, _form(source)).status_code == 200
    _run(client)
    (opp,) = _opps(client)
    assert opp.title == "Engineering Lead"
    identities = _rows(client, CareerOpportunitySources)
    assert identities
    assert all(i.search_source_id == source.pkid for i in identities)
    assert {i.source_type for i in identities} == {"email_alert"}
    (item,) = _items(client)
    assert item.payload_json["alert"] is True
    assert item.payload_json["opportunity_id"] == opp.pkid
    (message,) = _messages(client)
    assert message.state == "done"
    assert message.processed_at is not None
    run = _last_run(client)
    assert run.outcome == "succeeded"
    assert run.counts_json["messages"] == 1
    assert run.counts_json["new"] == 1
    assert _leads(client) == []


def test_an_unreadable_page_becomes_a_fetch_failed_lead(mail_ready, pages):
    client, source = mail_ready
    pages.default = None
    _post(client, _form(source))
    _run(client)
    (lead,) = _leads(client)
    assert lead.reason == "fetch_failed"
    assert decrypt_text(lead.encrypted_url) == LINK
    assert lead.source_id == source.pkid
    assert _opps(client) == []
    assert _items(client) == []
    (message,) = _messages(client)
    assert message.state == "done"
    assert _last_run(client).counts_json["leads"] == 1


def test_a_non_posting_page_is_a_lead(mail_ready, pages):
    client, source = mail_ready
    pages.default = PLAIN_PAGE
    _post(client, _form(source))
    _run(client)
    (lead,) = _leads(client)
    assert lead.reason == "not_a_posting"
    assert _opps(client) == []


def _many(client, source, messages=3, per=10):
    for m in range(messages):
        links = [f"https://jobs.example.com/careers/{m}-{i}" for i in range(per)]
        assert _post(client, _form(source, links=links)).status_code == 200


def test_more_messages_than_fit_leave_the_source_due(mail_ready, pages):
    client, source = mail_ready
    pages.default = PLAIN_PAGE
    _many(client, source)
    _run(client)
    states = sorted(m.state for m in _messages(client))
    assert states == ["done", "done", "pending"]
    run = _last_run(client)
    assert run.counts_json["messages"] == 2
    assert len(pages.calls) == 20
    row = _source_row(client, source.pkid)
    assert row.next_due_at <= _now()
    _run(client)
    assert [m.state for m in _messages(client)] == ["done"] * 3
    assert len(pages.calls) == 30
    assert _last_run(client).counts_json["messages"] == 1
    assert _source_row(client, source.pkid).next_due_at > _now() + timedelta(hours=1)


def test_search_off_leaves_messages_pending(mail_ready, pages, monkeypatch):
    client, source = mail_ready
    pages.default = PLAIN_PAGE
    _post(client, _form(source))
    monkeypatch.setattr(settings, "career_search_enabled", False)
    _run(client)
    assert [m.state for m in _messages(client)] == ["pending"]
    assert pages.calls == []
    assert _leads(client) == []


def test_a_dismissed_lead_is_not_fetched_again(mail_ready, pages):
    client, source = mail_ready
    pages.default = PLAIN_PAGE
    _post(client, _form(source))
    _run(client)
    (lead,) = _leads(client)
    token = _csrf(client, SOURCES)
    client.post(f"{LEADS}/{lead.pkid}/dismiss", data={"csrf_token": token})
    assert len(pages.calls) == 1
    _post(client, _form(source))
    _run(client)
    assert len(pages.calls) == 1
    assert _leads(client)[0].state == "dismissed"
    assert _last_run(client).counts_json["leads_skipped"] == 1


def test_deleting_the_source_removes_messages_and_keeps_leads(mail_ready, pages):
    client, source = mail_ready
    pages.default = PLAIN_PAGE
    _post(client, _form(source))
    _run(client)
    _post(client, _form(source, links=["https://jobs.example.com/careers/9"]))
    assert len(_messages(client)) == 2
    assert _act(client, source.pkid, "delete").status_code == 303
    assert _messages(client) == []
    assert [s for s in _sources(client) if s.provider == "email"] == []
    (lead,) = _leads(client)
    assert lead.source_id is None


def test_run_now_and_no_dry_check_for_email(mail_ready):
    client, source = mail_ready
    assert _act(client, source.pkid, "check", headers=JSON).status_code == 404
    page = client.get(SOURCES).text
    assert "Run now" in page


# --- isolation ------------------------------------------------------------------


def test_one_users_address_only_ever_creates_their_own_rows(mail_ready, pages):
    client, admin_source = mail_ready
    admin = _admin_id(client)
    other = _other_user_with_documents(client)  # now logged in as the other user
    _confirm(client, other, "other@example.com")
    other_source = _create_email_source(client, other)
    assert other_source.user_id == other
    assert other_source.board_key != admin_source.board_key

    # The admin's confirmed address mailing the other user's address: refused.
    response = _post(client, _form(other_source))
    assert response.status_code == 406
    assert _messages(client) == []
    assert (
        _source_row(client, other_source.pkid).last_error_code == "inbound_wrong_sender"
    )
    assert _source_row(client, admin_source.pkid).last_error_code is None

    # The other user's own mail lands on them alone.
    pages.pages[LINK] = posting_page()
    form = _form(
        other_source, sender="other@example.com", **{"from": "other@example.com"}
    )
    assert _post(client, form).status_code == 200
    assert len(_messages(client, other)) == 1
    assert _messages(client, admin) == []
    _run(client)
    assert len(_opps(client, other)) == 1
    assert _opps(client, admin) == []
    assert _leads(client, admin) == []
    assert _source_row(client, admin_source.pkid).last_error_code is None


# --- export ---------------------------------------------------------------------


def test_inbound_messages_are_exported_with_decrypted_links(mail_ready):
    client, source = mail_ready
    _post(client, _form(source))
    token = _csrf(client, "/career/export")
    result = client.post("/career/export", data={"csrf_token": token, "confirm": "on"})
    assert result.status_code == 200
    (message,) = result.json()["inbound_messages"]
    assert message["links"] == [[LINK, f"Job {LINK}"]]
    assert "encrypted_links" not in message
    assert message["state"] == "pending"
