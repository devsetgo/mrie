# -*- coding: utf-8 -*-
"""
Career email alerts (E7b): address validation and the confirmation code,
preferences, queueing, delivery by the worker (batching, retries, expiry,
quiet hours, the daily digest), the mailer's error mapping, and per-user
isolation and CSRF.

Synthetic data only. Nothing touches the network: `mailer.send` is always
replaced (or, for the mailer's own tests, `_send_blocking`).
"""

# ruff: noqa: F401, F811
# Fixtures are imported so pytest finds them by name; F811 is that use.

import re
import smtplib
import ssl
from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import Select, insert, update

from src.db_init import async_db
from src.db_tables import (
    CareerEmailSettings,
    CareerNotificationOutbox,
    CareerOpportunities,
    Users,
)
from src.functions.career import email_service, mailer, worker
from src.resources import db_ops
from src.settings import settings
from tests.helpers import create_user, login_as
from tests.test_career_qualification import (
    JSON,
    _admin_id,
    _csrf,
    _rows,
    career_on,
    client_,
)
from tests.test_career_review import approved, rater

PAGE = "/career/email"
ADDR = "someone@example.com"
CODE_RE = re.compile(r"code is (\d{6})")


# --- helpers ---------------------------------------------------------------------


class Mail:
    """Captures what would have been sent; `error` is what send() returns."""

    def __init__(self):
        self.sent = []
        self.error = None

    async def __call__(self, to, subject, body):
        if self.error is None:
            self.sent.append((to, subject, body))
        return self.error


@pytest.fixture
def mail(monkeypatch):
    fake = Mail()
    monkeypatch.setattr(settings, "career_email_enabled", True)
    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send", fake)
    return fake


@pytest.fixture(autouse=True)
def utc_admin(client_):
    # Hours in these tests are local hours: pin the admin to UTC.
    client_.portal.call(
        db_ops.execute_one,
        update(Users).where(Users.is_admin.is_(True)).values(my_timezone="UTC"),
    )
    return client_


def _utcnow():
    return datetime.now(UTC).replace(tzinfo=None)


def _post(client_, path, token=None, **data):
    return client_.post(
        path,
        data={"csrf_token": token or _csrf(client_, PAGE), **data},
        follow_redirects=False,
    )


def _msg(response):
    assert response.status_code == 303, response.text[:300]
    return response.headers["location"]


def _settings(client_, user_id=None):
    rows = _rows(client_, CareerEmailSettings, user_id or _admin_id(client_))
    return rows[0] if rows else None


def _outbox(client_, user_id=None, channel="email"):
    uid = user_id or _admin_id(client_)
    return [
        r for r in _rows(client_, CareerNotificationOutbox, uid) if r.channel == channel
    ]


def _set_settings(client_, user_id=None, **values):
    client_.portal.call(
        db_ops.execute_one,
        update(CareerEmailSettings)
        .where(CareerEmailSettings.user_id == (user_id or _admin_id(client_)))
        .values(**values),
    )


def _set_outbox(client_, pkid, **values):
    client_.portal.call(
        db_ops.execute_one,
        update(CareerNotificationOutbox)
        .where(CareerNotificationOutbox.pkid == pkid)
        .values(**values),
    )


def _verify(client_, mail, address=ADDR, user_id=None, uid_client=None):
    """Runs the address + code flow for the logged-in user."""
    assert "msg=code_sent" in _msg(_post(client_, f"{PAGE}/address", address=address))
    code = CODE_RE.search(mail.sent[-1][2]).group(1)
    assert "msg=verified" in _msg(_post(client_, f"{PAGE}/verify", code=code))


def _prefs(client_, **fields):
    data = {"digest_hour": "7"}
    data.update(fields)
    return _post(client_, f"{PAGE}/preferences", **data)


def _queue(client_, key, user_id=None, opp=None):
    uid = user_id or _admin_id(client_)

    async def go():
        async with async_db.get_db_session() as s:
            await email_service.queue_alert(s, uid, opp, key)
            await s.commit()

    client_.portal.call(go)


def _run(client_):
    return client_.portal.call(
        worker.run_pass, worker.parse_args(["--process", "email"])
    )


def _alert(client_, key="k1", user_id=None):
    _queue(client_, key, user_id)
    return _outbox(client_, user_id)[-1]


@pytest.fixture
def verified(client_, mail):
    _verify(client_, mail)
    mail.sent.clear()
    return client_


def _clear_rate_limit(client_):
    _set_settings(client_, last_manual_send_at=None)


# --- pure ------------------------------------------------------------------------


@pytest.mark.parametrize("address", ["someone@example.com", "a.b+c@sub.example.co.uk"])
def test_valid_addresses(address):
    assert email_service.valid_address(address)


@pytest.mark.parametrize(
    "address",
    [
        "nobody.example.com",
        "some one@example.com",
        "<x>@example.com",
        "a@b@example.com",
        "a@b",
        "a" * 250 + "@example.com",
    ],
)
def test_invalid_addresses(address):
    assert not email_service.valid_address(address)


def test_quiet_hours_normal_window():
    assert email_service.in_quiet_hours(9, 9, 17)
    assert email_service.in_quiet_hours(16, 9, 17)
    assert not email_service.in_quiet_hours(17, 9, 17)
    assert not email_service.in_quiet_hours(8, 9, 17)


def test_quiet_hours_wrap_midnight():
    for hour in (22, 23, 0, 6):
        assert email_service.in_quiet_hours(hour, 22, 7)
    for hour in (7, 12, 21):
        assert not email_service.in_quiet_hours(hour, 22, 7)


def test_quiet_hours_off():
    assert not email_service.in_quiet_hours(3, 5, 5)
    assert not email_service.in_quiet_hours(3, None, None)
    assert not email_service.in_quiet_hours(3, 1, None)


def test_quiet_ends_at_wraps_midnight():
    now = datetime(2026, 6, 10, 23, 30)
    assert email_service.quiet_ends_at(now, "UTC", 7) == datetime(2026, 6, 11, 7)
    now = datetime(2026, 6, 10, 3, 30)
    assert email_service.quiet_ends_at(now, "UTC", 7) == datetime(2026, 6, 10, 7)
    # Winter, Dublin is UTC+0; a zone with an offset shifts the result.
    assert email_service.quiet_ends_at(now, "Europe/Dublin", 7) == datetime(
        2026, 6, 10, 6
    )


# --- mailer ----------------------------------------------------------------------


def _smtp(monkeypatch, **over):
    values = {
        "career_smtp_host": "smtp.example.com",
        "career_mail_from": "MRIE <alerts@example.com>",
        "career_smtp_username": "user",
        "career_smtp_password": SecretStr("pw"),
    }
    values.update(over)
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)


def test_configured_needs_everything(monkeypatch):
    _smtp(monkeypatch)
    assert mailer.configured()
    for name, value in [
        ("career_smtp_host", None),
        ("career_mail_from", None),
        ("career_smtp_username", None),
        ("career_smtp_password", None),
        ("career_smtp_password", SecretStr("   ")),
    ]:
        _smtp(monkeypatch)
        monkeypatch.setattr(settings, name, value)
        assert not mailer.configured(), name


def test_deliver_not_configured_does_not_send(monkeypatch):
    _smtp(monkeypatch, career_smtp_host=None)
    calls = []
    monkeypatch.setattr(mailer, "_send_blocking", lambda m: calls.append(m))
    message = mailer.build_message(ADDR, "s", "b")
    import anyio

    assert anyio.run(mailer.deliver, message) == mailer.NOT_CONFIGURED
    assert calls == []


@pytest.mark.parametrize(
    "error,code",
    [
        (smtplib.SMTPAuthenticationError(535, b"no"), mailer.AUTH),
        (smtplib.SMTPRecipientsRefused({}), mailer.REFUSED),
        (TimeoutError(), mailer.TIMEOUT),
        (ConnectionRefusedError(), mailer.CONNECT),
        (ssl.SSLError(), mailer.CONNECT),
        (ValueError("x"), mailer.OTHER),
    ],
)
def test_classify(error, code):
    assert mailer._classify(error) == code


def test_deliver_turns_exceptions_into_codes(monkeypatch):
    import anyio

    _smtp(monkeypatch)

    def boom(message):
        raise smtplib.SMTPAuthenticationError(535, b"secret server text")

    monkeypatch.setattr(mailer, "_send_blocking", boom)
    message = mailer.build_message(ADDR, "s", "b")
    assert anyio.run(mailer.deliver, message) == mailer.AUTH
    monkeypatch.setattr(mailer, "_send_blocking", lambda m: None)
    assert anyio.run(mailer.deliver, message) is None


def test_build_message_headers(monkeypatch):
    _smtp(monkeypatch)
    message = mailer.build_message(ADDR, "Hello", "Body text")
    assert message["To"] == ADDR
    assert message["Subject"] == "Hello"
    assert "alerts@example.com" in message["From"]
    assert message["Auto-Submitted"] == "auto-generated"
    assert message["Message-ID"].rstrip(">").endswith("@example.com")
    assert "Body text" in message.get_content()


# --- address and code ------------------------------------------------------------


def test_email_off_sends_nothing(client_, monkeypatch):
    sent = Mail()
    monkeypatch.setattr(settings, "career_email_enabled", False)
    monkeypatch.setattr(mailer, "send", sent)
    assert "msg=email_off" in _msg(_post(client_, f"{PAGE}/address", address=ADDR))
    assert sent.sent == []
    assert _settings(client_) is None
    assert "switched off" in client_.get(PAGE).text


def test_bad_address(client_, mail):
    assert "msg=bad_address" in _msg(
        _post(client_, f"{PAGE}/address", address="nope@x")
    )
    assert mail.sent == []


def test_valid_address_sends_code_and_stores_only_hash(client_, mail):
    assert "msg=code_sent" in _msg(_post(client_, f"{PAGE}/address", address=ADDR))
    (to, subject, body) = mail.sent[0]
    assert to == ADDR
    code = CODE_RE.search(body).group(1)
    assert len(code) == 6
    # Nothing but the code and the site's own link.
    assert "alerts" not in body.lower().replace("email alerts page", "")
    row = _settings(client_)
    assert row.address_verified_at is None
    assert ADDR.encode() not in row.encrypted_address
    for column in CareerEmailSettings.__table__.columns:
        value = getattr(row, column.name)
        if column.name == "encrypted_address":
            continue
        assert code not in str(value), column.name
    assert row.code_hash
    assert row.code_hash != code
    page = client_.get(PAGE).text
    assert ADDR in page
    assert "not confirmed" in page


def test_second_address_request_within_a_minute(client_, mail):
    _post(client_, f"{PAGE}/address", address=ADDR)
    assert "msg=too_soon" in _msg(_post(client_, f"{PAGE}/address", address=ADDR))
    assert len(mail.sent) == 1


def test_wrong_code_then_lockout(client_, mail):
    _post(client_, f"{PAGE}/address", address=ADDR)
    code = CODE_RE.search(mail.sent[0][2]).group(1)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(4):
        assert "msg=wrong_code" in _msg(_post(client_, f"{PAGE}/verify", code=wrong))
    # The 5th wrong code is the one that locks it, and then the right one fails.
    assert "msg=code_locked" in _msg(_post(client_, f"{PAGE}/verify", code=wrong))
    assert "msg=code_locked" in _msg(_post(client_, f"{PAGE}/verify", code=code))
    assert _settings(client_).address_verified_at is None


def test_expired_code(client_, mail):
    _post(client_, f"{PAGE}/address", address=ADDR)
    code = CODE_RE.search(mail.sent[0][2]).group(1)
    _set_settings(client_, code_expires_at=_utcnow() - timedelta(minutes=1))
    assert "msg=code_expired" in _msg(_post(client_, f"{PAGE}/verify", code=code))


def test_right_code_verifies(client_, mail):
    _verify(client_, mail)
    row = _settings(client_)
    assert row.address_verified_at is not None
    assert row.code_hash is None
    page = client_.get(PAGE).text
    assert "confirmed" in page
    assert "/career/email/preferences" in page
    assert "Send a test email" in page


def test_send_failure_shows_connect_label(client_, mail):
    mail.error = mailer.CONNECT
    response = _post(client_, f"{PAGE}/address", address=ADDR)
    location = _msg(response)
    assert "msg=send_failed" in location
    assert "error=connect" in location
    page = client_.get(location).text
    assert "reach the mail server" in page


def test_changing_address_cancels_queued_and_clears_verification(verified, mail):
    _alert(verified, "k1")
    failed = _alert(verified, "k2")
    _set_outbox(verified, failed.pkid, state="failed")
    _clear_rate_limit(verified)
    assert "msg=code_sent" in _msg(
        _post(verified, f"{PAGE}/address", address="other@example.com")
    )
    assert {r.state for r in _outbox(verified)} == {"cancelled"}
    row = _settings(verified)
    assert row.address_verified_at is None
    assert mail.sent[-1][0] == "other@example.com"


def test_remove_deletes_settings_and_cancels_queue(verified):
    _alert(verified)
    assert "msg=removed" in _msg(_post(verified, f"{PAGE}/remove"))
    assert _settings(verified) is None
    assert {r.state for r in _outbox(verified)} == {"cancelled"}


# --- preferences -----------------------------------------------------------------


def test_one_quiet_hour_is_an_error_and_not_saved(verified):
    response = _prefs(verified, quiet_start_hour="22")
    assert response.status_code == 200
    assert "Set both quiet hours, or neither." in response.text
    assert _settings(verified).quiet_start_hour is None


def test_unticked_checkboxes_save_false(verified):
    assert "msg=saved" in _msg(_prefs(verified))
    row = _settings(verified)
    assert row.alerts_enabled is False
    assert row.digest_enabled is False
    assert row.include_counts is False
    assert row.alerts_break_quiet is False


def test_preferences_save_values(verified):
    _prefs(
        verified,
        alerts_enabled="on",
        digest_enabled="on",
        digest_hour="9",
        quiet_start_hour="22",
        quiet_end_hour="7",
        include_counts="on",
    )
    row = _settings(verified)
    assert (row.alerts_enabled, row.digest_enabled, row.digest_hour) == (True, True, 9)
    assert (row.quiet_start_hour, row.quiet_end_hour) == (22, 7)
    assert row.include_counts is True


def test_alerts_off_cancels_pending_alerts(verified):
    _alert(verified)
    _prefs(verified, digest_enabled="on")
    assert {r.state for r in _outbox(verified)} == {"cancelled"}


def test_preferences_before_verification(client_, mail):
    _post(client_, f"{PAGE}/address", address=ADDR)
    assert "msg=not_verified" in _msg(_prefs(client_, alerts_enabled="on"))


# --- queueing --------------------------------------------------------------------


def test_queue_does_nothing_when_email_off(verified, monkeypatch):
    monkeypatch.setattr(settings, "career_email_enabled", False)
    _queue(verified, "k1")
    assert _outbox(verified) == []


def test_queue_does_nothing_when_unverified(client_, mail):
    _post(client_, f"{PAGE}/address", address=ADDR)
    _queue(client_, "k1")
    assert _outbox(client_) == []


def test_queue_does_nothing_without_settings(client_, mail):
    _queue(client_, "k1")
    assert _outbox(client_) == []


def test_queue_does_nothing_when_alerts_off(verified):
    _prefs(verified)
    _queue(verified, "k1")
    assert _outbox(verified) == []


def test_same_key_twice_is_one_row(verified):
    _queue(verified, "k1")
    _queue(verified, "k1")
    assert len(_outbox(verified)) == 1


def _job(client_, title):
    from tests.test_career_review import _job

    return _job(client_, title)[0]


def test_high_priority_assessment_queues_email_row(approved, mail):
    _verify(approved, mail)
    _prefs(approved, alerts_enabled="on")
    opp, _ = None, None
    from tests.test_career_review import _job as job

    opp, _ = job(approved, "T-EmailAlert")
    emails = _outbox(approved)
    assert len(emails) == 1
    assert (emails[0].state, emails[0].event_type) == ("pending", "high_priority")
    assert emails[0].opportunity_id == opp
    assert len(_outbox(approved, channel="in_app")) == 1


# --- delivery --------------------------------------------------------------------


def test_worker_notes_when_email_off(client_, monkeypatch):
    monkeypatch.setattr(settings, "career_email_enabled", False)
    sent = Mail()
    monkeypatch.setattr(mailer, "send", sent)
    assert "email off" in _run(client_).notes
    assert sent.sent == []


def test_worker_notes_when_not_configured(client_, monkeypatch):
    monkeypatch.setattr(settings, "career_email_enabled", True)
    monkeypatch.setattr(mailer, "configured", lambda: False)
    sent = Mail()
    monkeypatch.setattr(mailer, "send", sent)
    assert "email not configured" in _run(client_).notes
    assert sent.sent == []


def test_two_alerts_go_as_one_generic_message(verified, mail):
    _prefs(verified, alerts_enabled="on")
    _queue(verified, "k1")
    _queue(verified, "k2")
    _run(verified)
    assert len(mail.sent) == 1
    to, subject, body = mail.sent[0]
    assert to == ADDR
    assert subject == "MRIE: new item to review"
    assert email_service.site_url() in body
    rows = _outbox(verified)
    assert {r.state for r in rows} == {"sent"}
    assert all(r.delivered_at for r in rows)
    _run(verified)
    assert len(mail.sent) == 1


def test_alert_mail_has_no_job_details(approved, mail):
    _verify(approved, mail)
    _prefs(approved, alerts_enabled="on")
    mail.sent.clear()
    from tests.test_career_review import _job as job

    job(approved, "T-SecretTitle", company="Secret Employer (fictional)")
    _run(approved)
    assert len(mail.sent) == 1
    blob = " ".join(mail.sent[0]).lower()
    assert "t-secrettitle" not in blob
    assert "secret employer" not in blob


def test_include_counts_subject(verified, mail):
    _prefs(verified, alerts_enabled="on", include_counts="on")
    _queue(verified, "k1")
    _queue(verified, "k2")
    _run(verified)
    assert mail.sent[0][1] == "MRIE: 2 new high-priority matches"


def test_failure_backs_off_then_fails_and_retries(verified, mail):
    _prefs(verified, alerts_enabled="on")
    row = _alert(verified)
    mail.error = mailer.CONNECT
    before = _utcnow()
    _run(verified)
    row = _outbox(verified)[0]
    assert (row.state, row.attempts, row.last_error_code) == ("pending", 1, "connect")
    delta = row.next_attempt_at - before
    assert timedelta(minutes=4) < delta < timedelta(minutes=6)
    # Not due yet: not tried again.
    _run(verified)
    assert _outbox(verified)[0].attempts == 1
    for _ in range(4):
        _set_outbox(
            verified, row.pkid, next_attempt_at=_utcnow() - timedelta(minutes=1)
        )
        _run(verified)
    row = _outbox(verified)[0]
    assert (row.state, row.attempts) == ("failed", 5)
    page = verified.get(PAGE).text
    assert "Retry failed" in page
    assert "Failed" in page
    mail.error = None
    assert "msg=retried" in _msg(_post(verified, f"{PAGE}/retry"))
    row = _outbox(verified)[0]
    assert (row.state, row.attempts) == ("pending", 0)
    _run(verified)
    assert _outbox(verified)[0].state == "sent"


def test_old_alert_expires_unsent(verified, mail):
    _prefs(verified, alerts_enabled="on")
    row = _alert(verified)
    _set_outbox(verified, row.pkid, date_created=_utcnow() - timedelta(hours=49))
    _run(verified)
    assert _outbox(verified)[0].state == "expired"
    assert mail.sent == []


def _quiet_now(client_, **extra):
    hour = _utcnow().hour
    _prefs(
        client_,
        alerts_enabled="on",
        quiet_start_hour=str(hour),
        quiet_end_hour=str((hour + 2) % 24),
        **extra,
    )


def test_quiet_hours_hold_alert(verified, mail):
    _quiet_now(verified)
    _alert(verified)
    _run(verified)
    row = _outbox(verified)[0]
    assert mail.sent == []
    assert row.state == "pending"
    assert row.next_attempt_at > _utcnow()
    assert row.next_attempt_at.minute == 0
    # Held until then: a second pass still sends nothing.
    _run(verified)
    assert mail.sent == []


def test_alert_may_break_quiet_hours(verified, mail):
    _quiet_now(verified, alerts_break_quiet="on")
    _alert(verified)
    _run(verified)
    assert len(mail.sent) == 1
    assert _outbox(verified)[0].state == "sent"


def test_expired_lease_is_picked_up_again(verified, mail):
    _prefs(verified, alerts_enabled="on")
    row = _alert(verified)
    _set_outbox(
        verified,
        row.pkid,
        state="sending",
        lease_expires_at=_utcnow() - timedelta(minutes=1),
    )
    _run(verified)
    assert len(mail.sent) == 1
    assert _outbox(verified)[0].state == "sent"


def test_live_lease_is_left_alone(verified, mail):
    _prefs(verified, alerts_enabled="on")
    row = _alert(verified)
    _set_outbox(
        verified,
        row.pkid,
        state="sending",
        lease_expires_at=_utcnow() + timedelta(minutes=5),
    )
    _run(verified)
    assert mail.sent == []


def test_user_who_lost_access_gets_no_mail(client_, mail):
    other = create_user(client_, roles={"career": True})
    login_as(client_, other, roles={"career": True})
    _verify(client_, mail)
    _prefs(client_, alerts_enabled="on")
    _queue(client_, "k1", other)
    mail.sent.clear()
    client_.portal.call(
        db_ops.execute_one,
        update(Users).where(Users.pkid == other).values(roles={"career": False}),
    )
    report = _run(client_)
    assert mail.sent == []
    assert report.skipped_users >= 1
    assert _outbox(client_, other)[0].state == "pending"


# --- digest ----------------------------------------------------------------------


def _digest_on(client_, hour=0, **extra):
    _prefs(client_, digest_enabled="on", digest_hour=str(hour), **extra)
    # Yesterday, so today's digest is due.
    _set_settings(client_, last_digest_on=_utcnow().date() - timedelta(days=1))


def _something_new(client_):
    from tests.test_career_qualification import _add

    _add(client_, title="Digest Role")


def test_digest_queued_and_sent_once(verified, mail):
    _something_new(verified)
    _digest_on(verified)
    mail.sent.clear()
    report = _run(verified)
    assert report.results["email_digest_queued"] == 1
    assert [m[1] for m in mail.sent] == ["MRIE: daily summary"]
    assert "digest role" not in mail.sent[0][2].lower()
    assert _settings(verified).last_digest_on == _utcnow().date()
    rows = _outbox(verified)
    assert [r.event_type for r in rows] == ["digest"]
    assert rows[0].state == "sent"
    _run(verified)
    assert len(mail.sent) == 1
    assert len(_outbox(verified)) == 1


def test_digest_with_nothing_marks_day_and_sends_nothing(verified, mail):
    _digest_on(verified)
    mail.sent.clear()
    _run(verified)
    assert mail.sent == []
    assert _outbox(verified) == []
    assert _settings(verified).last_digest_on == _utcnow().date()


def test_digest_waits_for_its_hour(verified, mail):
    _something_new(verified)
    hour = _utcnow().hour
    if hour == 23:
        pytest.skip("no later hour left today")
    _digest_on(verified, hour=hour + 1)
    _run(verified)
    assert _outbox(verified) == []
    assert _settings(verified).last_digest_on == _utcnow().date() - timedelta(days=1)


def test_quiet_hours_hold_digest_even_when_alerts_break_quiet(verified, mail):
    _something_new(verified)
    hour = _utcnow().hour
    _digest_on(
        verified,
        alerts_break_quiet="on",
        quiet_start_hour=str(hour),
        quiet_end_hour=str((hour + 2) % 24),
    )
    _run(verified)
    assert mail.sent == []
    rows = _outbox(verified)
    assert len(rows) == 1
    assert rows[0].state == "pending"
    assert rows[0].next_attempt_at > _utcnow()


def test_verifying_sets_last_digest_on_today(client_, mail):
    _verify(client_, mail)
    assert _settings(client_).last_digest_on == _utcnow().date()


# --- isolation and access --------------------------------------------------------


def test_other_users_data_never_on_my_page(verified, mail, client_):
    _prefs(verified, alerts_enabled="on")
    _alert(verified, "mine")
    other = create_user(verified, roles={"career": True})
    login_as(client_, other, roles={"career": True})
    other_addr = "other.person@example.com"
    _verify(client_, mail, address=other_addr)
    _queue(client_, "theirs", other)
    page = client_.get(PAGE).text
    assert other_addr in page
    assert ADDR not in page
    assert len(_outbox(client_, other)) == 1
    # And the other way round.
    admin = _admin_id(client_)
    login_as(client_, admin, is_admin=True)
    page = client_.get(PAGE).text
    assert ADDR in page
    assert other_addr not in page


def test_cannot_retry_another_users_rows(verified, mail):
    row = _alert(verified)
    _set_outbox(verified, row.pkid, state="failed", attempts=5)
    other = create_user(verified, roles={"career": True})
    login_as(verified, other, roles={"career": True})
    _verify(verified, mail, address="other.person@example.com")
    assert "msg=retried" in _msg(_post(verified, f"{PAGE}/retry"))
    admin_rows = _outbox(verified, _admin_id(verified))
    assert (admin_rows[0].state, admin_rows[0].attempts) == ("failed", 5)


def test_user_without_career_role_gets_404(client_, mail):
    plain = create_user(client_, roles={})
    login_as(client_, plain)
    assert client_.get(PAGE, headers=JSON).status_code == 404
    for path in ("address", "verify", "preferences", "test", "remove", "retry"):
        response = client_.post(
            f"{PAGE}/{path}", data={"csrf_token": "x"}, headers=JSON
        )
        assert response.status_code == 404, path


def test_module_off_gives_404(client_, monkeypatch):
    monkeypatch.setattr(settings, "career_enabled", False)
    assert client_.get(PAGE, headers=JSON).status_code == 404
    assert client_.post(f"{PAGE}/address", data={}, headers=JSON).status_code == 404


@pytest.mark.parametrize(
    "path", ["address", "verify", "preferences", "test", "remove", "retry"]
)
def test_posts_without_csrf_are_403(verified, path):
    response = verified.post(f"{PAGE}/{path}", data={}, headers=JSON)
    assert response.status_code == 403


# --- resend, start over and the status panel --------------------------------------


def _codes(mail):
    return [CODE_RE.search(body).group(1) for _, _, body in mail.sent]


def test_resend_sends_a_new_code_and_the_old_one_stops_working(client_, mail):
    _post(client_, f"{PAGE}/address", address=ADDR)
    _clear_rate_limit(client_)
    assert "msg=code_sent" in _msg(_post(client_, f"{PAGE}/resend"))
    first, second = _codes(mail)
    assert mail.sent[1][0] == ADDR
    if first != second:
        assert "msg=wrong_code" in _msg(_post(client_, f"{PAGE}/verify", code=first))
    assert "msg=verified" in _msg(_post(client_, f"{PAGE}/verify", code=second))


def test_resend_resets_the_tries_and_the_expiry(client_, mail):
    _post(client_, f"{PAGE}/address", address=ADDR)
    _set_settings(
        client_,
        code_attempts=3,
        code_expires_at=_utcnow() - timedelta(minutes=1),
        last_manual_send_at=None,
    )
    _post(client_, f"{PAGE}/resend")
    row = _settings(client_)
    assert row.code_attempts == 0
    assert row.code_expires_at > _utcnow() + timedelta(minutes=14)


def test_resend_within_a_minute_says_how_long_to_wait(client_, mail):
    _post(client_, f"{PAGE}/address", address=ADDR)
    location = _msg(_post(client_, f"{PAGE}/resend"))
    assert "msg=too_soon" in location
    wait = int(re.search(r"wait=(\d+)", location).group(1))
    assert 1 <= wait <= 60
    assert len(mail.sent) == 1
    page = client_.get(location).text
    assert f"Try again in {wait} seconds" in page


@pytest.mark.parametrize("wait", ["abc", "999", "-5", ""])
def test_a_forged_wait_shows_sixty(client_, wait):
    page = client_.get(f"{PAGE}?msg=too_soon&wait={wait}").text
    assert "Try again in 60 seconds" in page


def test_resend_with_nothing_to_confirm(client_, mail):
    assert "msg=nothing_to_resend" in _msg(_post(client_, f"{PAGE}/resend"))
    assert mail.sent == []


def test_resend_after_confirming_is_refused(client_, mail, verified):
    _clear_rate_limit(client_)
    assert "msg=nothing_to_resend" in _msg(_post(client_, f"{PAGE}/resend"))
    assert mail.sent == []


def test_resend_with_email_off(client_, mail, monkeypatch):
    _post(client_, f"{PAGE}/address", address=ADDR)
    monkeypatch.setattr(settings, "career_email_enabled", False)
    _clear_rate_limit(client_)
    assert "msg=email_off" in _msg(_post(client_, f"{PAGE}/resend"))


def test_resend_failure_is_recorded_and_shown(client_, mail):
    _post(client_, f"{PAGE}/address", address=ADDR)
    _clear_rate_limit(client_)
    mail.error = mailer.CONNECT
    location = _msg(_post(client_, f"{PAGE}/resend"))
    assert "msg=send_failed" in location
    assert "error=connect" in location
    assert _settings(client_).last_send_result == mailer.CONNECT
    page = client_.get(PAGE).text
    assert "not sent (couldn&#39;t reach the mail server)" in page


def test_start_over_clears_and_allows_a_new_address_at_once(client_, mail):
    _post(client_, f"{PAGE}/address", address=ADDR)
    assert "Start over" in client_.get(PAGE).text
    assert "msg=removed" in _msg(_post(client_, f"{PAGE}/remove"))
    assert _settings(client_) is None
    assert "msg=code_sent" in _msg(
        _post(client_, f"{PAGE}/address", address="other@example.com")
    )
    assert mail.sent[-1][0] == "other@example.com"


def test_status_panel_while_unconfirmed(client_, mail, monkeypatch):
    monkeypatch.setattr(mailer, "sender", lambda: "MRIE <no-reply@example.com>")
    _post(client_, f"{PAGE}/address", address=ADDR)
    page = client_.get(PAGE).text
    assert "MRIE &lt;no-reply@example.com&gt;" in page
    assert "accepted by the mail service" in page
    assert "newest" in page
    assert "5 tries left" in page
    assert "Resend code" in page
    assert "You can ask for another email in" in page  # still within the minute
    status = client_.portal.call(email_service.get_status, _settings(client_).user_id)
    assert status.code_sent_at is not None
    assert status.attempts_left == 5
    assert 1 <= status.resend_in <= 60


def test_status_panel_after_the_code_expired(client_, mail):
    _post(client_, f"{PAGE}/address", address=ADDR)
    _set_settings(client_, code_expires_at=_utcnow() - timedelta(minutes=1))
    page = client_.get(PAGE).text
    assert "has expired or was used up" in page
    assert "Resend code" in page


def test_page_says_when_sending_is_not_set_up(client_):
    page = client_.get(PAGE).text
    assert "Sending email isn't set up on this site" in page


def test_sender_is_none_without_a_domain_or_from(monkeypatch):
    monkeypatch.setattr(settings, "career_mail_from", None)
    monkeypatch.setattr(settings, "mailgun_domain", None)
    assert mailer.sender() is None
    monkeypatch.setattr(settings, "mailgun_domain", "mg.example.com")
    assert mailer.sender() == "MRIE <no-reply@mg.example.com>"
    monkeypatch.setattr(settings, "career_mail_from", "Alerts <a@example.com>")
    assert mailer.sender() == "Alerts <a@example.com>"
