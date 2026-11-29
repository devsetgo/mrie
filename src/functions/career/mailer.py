# -*- coding: utf-8 -*-
"""
Sends one plain-text email (E7b), for career alerts, by one of two
transports:

- Mailgun's HTTP API, when MAILGUN_API_KEY and MAILGUN_DOMAIN are set: the
  same MIME message, posted to /v3/<domain>/messages.mime over HTTPS on
  Mailgun's own US or EU host only. The From address defaults to
  no-reply@<that domain>, the only kind Mailgun accepts for it.
- SMTP otherwise: always encrypted, STARTTLS (port 587) or implicit TLS
  (465), with certificate checks; plain SMTP isn't offered. smtplib runs in
  a worker thread with a timeout.

Errors come back as a short fixed code, never the server's text, so
nothing from the conversation reaches the log or a page. The recipient
address is never logged.

Tests replace `send` or `deliver`; `_send_blocking` and `_post_mailgun`
are the only functions that touch the network.

Author:
    Mike Ryan
    MIT Licensed
"""

import re
import smtplib
import socket
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr

import anyio
import httpx

from ...settings import settings

# Error codes (stored on the outbox row and shown on the email page).
NOT_CONFIGURED = "not_configured"
AUTH = "auth"  # the SMTP login was refused: fix the settings
REFUSED = "refused"  # the server refused the recipient or the message
CONNECT = "connect"  # couldn't reach or talk TLS to the server
TIMEOUT = "timeout"
RATE_LIMITED = "rate_limited"
OTHER = "other"
# Codes retrying won't fix without a settings change.
PERMANENT = {NOT_CONFIGURED, AUTH, REFUSED}

ERROR_LABELS = {
    NOT_CONFIGURED: "Email isn't set up on this site",
    AUTH: "The mail server refused the site's login",
    REFUSED: "The mail server refused the message",
    CONNECT: "Couldn't reach the mail server",
    TIMEOUT: "The mail server didn't answer in time",
    RATE_LIMITED: "The mail service asked us to slow down",
    OTHER: "Sending failed",
}


_DOMAIN = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")


def _secret(value) -> str:
    return value.get_secret_value().strip() if value is not None else ""


def transport() -> str | None:
    """ "mailgun", "smtp", or None when neither is fully set up."""
    domain = settings.mailgun_domain or ""
    if _secret(settings.mailgun_api_key) and _DOMAIN.fullmatch(domain):
        return "mailgun"
    if (
        settings.career_smtp_host
        and settings.career_smtp_username
        and _secret(settings.career_smtp_password)
        and parseaddr(settings.career_mail_from or "")[1]
    ):
        return "smtp"
    return None


def configured() -> bool:
    return transport() is not None


def sender() -> str | None:
    """The From address: CAREER_MAIL_FROM, else no-reply@ the Mailgun domain."""
    if settings.career_mail_from:
        return settings.career_mail_from
    if settings.mailgun_domain:
        return f"MRIE <no-reply@{settings.mailgun_domain}>"
    return None


def build_message(to: str, subject: str, body: str) -> EmailMessage:
    message = EmailMessage()
    message["From"] = sender() or ""  # deliver() refuses when unconfigured
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=False, usegmt=True)
    sender_domain = parseaddr(sender() or "")[1].rpartition("@")[2]
    message["Message-ID"] = make_msgid(domain=sender_domain or None)
    # RFC 3834: an automatic message; well-behaved servers won't auto-reply.
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(body)
    return message


def _send_blocking(message: EmailMessage) -> None:
    host = settings.career_smtp_host
    port = settings.career_smtp_port
    timeout = settings.career_smtp_timeout_seconds
    context = ssl.create_default_context()
    if settings.career_smtp_security == "ssl":
        client = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
    else:
        # The only other mode: upgraded to TLS before anything is sent.
        client = smtplib.SMTP(host, port, timeout=timeout)
        client.starttls(context=context)
    with client:
        client.login(
            settings.career_smtp_username,
            settings.career_smtp_password.get_secret_value().strip(),
        )
        client.send_message(message)


def _classify(error: Exception) -> str:
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return AUTH
    if isinstance(
        error,
        smtplib.SMTPRecipientsRefused
        | smtplib.SMTPSenderRefused
        | smtplib.SMTPDataError,
    ):
        return REFUSED
    if isinstance(error, TimeoutError | socket.timeout):
        return TIMEOUT
    if isinstance(
        error,
        smtplib.SMTPConnectError
        | smtplib.SMTPServerDisconnected
        | smtplib.SMTPNotSupportedError
        | ssl.SSLError
        | OSError,
    ):
        return CONNECT
    return OTHER


async def _post_mailgun(message: EmailMessage) -> str | None:
    url = f"{settings.mailgun_base_url}/v3/{settings.mailgun_domain}/messages.mime"
    try:
        async with httpx.AsyncClient(
            timeout=settings.career_smtp_timeout_seconds, follow_redirects=False
        ) as client:
            response = await client.post(
                url,
                auth=("api", _secret(settings.mailgun_api_key)),
                data={"to": message["To"]},
                files={"message": ("message.mime", message.as_bytes())},
            )
    except httpx.TimeoutException:
        return TIMEOUT
    except httpx.HTTPError:
        return CONNECT
    status = response.status_code
    if status == 200:
        return None
    if status in (401, 403):
        return AUTH
    if status == 429:
        return RATE_LIMITED
    if 400 <= status < 500:
        return REFUSED
    return CONNECT  # 5xx: Mailgun's side; retried later


async def deliver(message: EmailMessage) -> str | None:
    """Sends it. None when the service accepted it, else an error code."""
    mode = transport()
    if mode is None:
        return NOT_CONFIGURED
    if mode == "mailgun":
        return await _post_mailgun(message)
    try:
        await anyio.to_thread.run_sync(_send_blocking, message)
    except Exception as error:  # every failure becomes a code, never raised
        return _classify(error)
    return None


async def send(to: str, subject: str, body: str) -> str | None:
    return await deliver(build_message(to, subject, body))
