# -*- coding: utf-8 -*-
"""
Forwarded job-alert email (spec 8.3, FR-10, AC-28; E5b).

The user forwards alert emails (LinkedIn, Indeed, employer alerts) from
their own confirmed address to a private address the app gives them,
jobs-<token>@CAREER_INBOUND_DOMAIN. Mailgun receives the domain's mail and
a route posts each message to /career/inbound/mailgun. MRIE never reads a
mailbox: it sees only what the user forwards.

A message is accepted only when all of these hold (anything else is a 406,
which Mailgun doesn't retry):
- Mailgun's signature verifies (HMAC-SHA256 of timestamp + token with the
  webhook signing key), the timestamp is within MAX_SKEW, and the token
  hasn't been used (it's the message's dedupe key);
- it was sent to a user's active forwarding address;
- it comes from that user's confirmed email address (Email alerts page),
  and Mailgun saw SPF or DKIM pass, so a forged From line isn't enough.

Only job links are kept, encrypted: no body, subject or headers. Tracking
links are rewritten to the plain job link before anything fetches them
(LinkedIn /comm/jobs/view/<id> -> /jobs/view/<id>, Indeed rc/clk?jk=<id>
-> viewjob?jk=<id>), and unsubscribe, sign-in and settings links are never
kept, so nothing ever "clicks" them. The worker later checks each link the
way web discovery does (web_discovery.check_links): a posting is imported
and assessed, anything else becomes a lead.

Author:
    Mike Ryan
    MIT Licensed
"""

import hashlib
import hmac
import html
import json
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import getaddresses
from enum import StrEnum
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import Select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ...db_init import async_db
from ...db_tables import (
    CareerEmailSettings,
    CareerInboundMessages,
    CareerSearchSources,
)
from ...settings import settings
from ..encrypt import decrypt_text, encrypt_text
from .job_urls import canonical_url, unwrap_link

PROVIDER = "email"
ADDRESS_PREFIX = "jobs-"
MAX_SKEW = 15 * 60  # seconds either side of Mailgun's timestamp
MAX_LINKS_PER_MESSAGE = 25
MAX_MESSAGES_PER_RUN = 5
MAX_LINKS_PER_RUN = 25
MAX_BODY_CHARS = 2_000_000
# Messages arrive whenever; the run is made due when one does.
IDLE_INTERVAL_MINUTES = 1440
_TOKEN = re.compile(r"^[a-z0-9]{20}$")

# A link whose host or path says it's account plumbing, not a job.
_NEVER = re.compile(
    r"unsubscribe|optout|opt-out|preferences|settings|/login|/signin|sign-in|"
    r"/account|/help|privacy|/legal|/terms|/feedback|mailto:",
    re.IGNORECASE,
)
_JOBBY_PATH = re.compile(
    r"/jobs?/|/job-|/careers?/|/positions?/|/openings?/|/vacanc|/requisition|"
    r"viewjob|/postings?/",
    re.IGNORECASE,
)
_LINKEDIN_JOB = re.compile(r"/(?:comm/)?jobs/view/(?:[\w-]*?-)?(\d{6,})")
# "See all jobs", "View more jobs": a search page, not a posting.
_LIST_LINK_TEXT = re.compile(
    r"^\s*(?:see|view|browse|search|show|explore)\s+(?:all|more)\b", re.IGNORECASE
)
_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"')\]]+")


class Reject(StrEnum):
    OFF = "off"
    BAD_SIGNATURE = "bad_signature"
    STALE = "stale"
    UNKNOWN_RECIPIENT = "unknown_recipient"
    NOT_CONFIRMED = "sender_not_confirmed"
    WRONG_SENDER = "wrong_sender"
    NOT_AUTHENTICATED = "sender_not_authenticated"
    DUPLICATE = "duplicate"
    NO_LINKS = "no_job_links"


REJECT_LABELS = {
    Reject.BAD_SIGNATURE: (
        "Mailgun's signature didn't match: the site's webhook signing key may "
        "not be the one Mailgun uses."
    ),
    Reject.STALE: (
        "Its Mailgun timestamp was more than 15 minutes off: check the server's clock."
    ),
    Reject.UNKNOWN_RECIPIENT: (
        "It was sent to an address this site doesn't accept now: a different "
        "domain from the site's inbound domain, or this source is disabled."
    ),
    Reject.NOT_CONFIRMED: "Confirm your address on the Email alerts page first.",
    Reject.WRONG_SENDER: "It wasn't forwarded from your confirmed address.",
    Reject.NOT_AUTHENTICATED: "The sender couldn't be authenticated (SPF/DKIM).",
    Reject.NO_LINKS: "It had no job links.",
}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def configured() -> bool:
    key = settings.mailgun_webhook_signing_key
    return bool(
        settings.career_inbound_domain
        and key is not None
        and key.get_secret_value().strip()
    )


def address_for(token: str) -> str:
    return f"{ADDRESS_PREFIX}{token}@{settings.career_inbound_domain}"


def new_token() -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    return "".join(secrets.choice(alphabet) for _ in range(20))


def token_from_recipient(recipient: str, *, any_domain: bool = False) -> str | None:
    """
    The token from jobs-<token>@<inbound domain>, else None. any_domain only
    finds whose source a refusal belongs to; it never accepts mail.
    """
    domain = (settings.career_inbound_domain or "").lower()
    for _, addr in getaddresses([recipient or ""]):
        local, _, host = addr.lower().partition("@")
        if (any_domain or host == domain) and local.startswith(ADDRESS_PREFIX):
            token = local.removeprefix(ADDRESS_PREFIX)
            if _TOKEN.fullmatch(token):
                return token
    return None


# --- signature ------------------------------------------------------------------


def signature_ok(timestamp: str, token: str, signature: str) -> bool:
    key = settings.mailgun_webhook_signing_key
    if key is None or not (timestamp and token and signature):
        return False
    expected = hmac.new(
        key.get_secret_value().strip().encode(),
        f"{timestamp}{token}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def fresh(timestamp: str, now: float | None = None) -> bool:
    try:
        stamp = int(timestamp)
    except TypeError, ValueError:
        return False
    return abs((now or time.time()) - stamp) <= MAX_SKEW


# --- sender ---------------------------------------------------------------------


def _headers(raw: str | None) -> list[tuple[str, str]]:
    try:
        pairs = json.loads(raw or "[]")
    except ValueError:
        return []
    return [
        (str(p[0]).lower(), str(p[1]))
        for p in pairs
        if isinstance(p, list | tuple) and len(p) == 2
    ]


def authenticated(headers_json: str | None) -> bool:
    """Mailgun's own SPF or DKIM verdict on the message says Pass."""
    for name, value in _headers(headers_json):
        if name in ("x-mailgun-spf", "x-mailgun-dkim-check-result"):
            if value.strip().lower() == "pass":
                return True
    return False


def sender_matches(confirmed: str, *candidates: str) -> bool:
    want = confirmed.strip().lower()
    for value in candidates:
        for _, addr in getaddresses([value or ""]):
            if addr.strip().lower() == want:
                return True
    return False


# --- links ----------------------------------------------------------------------


class _Anchors(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            text = " ".join(" ".join(self._text).split())
            self.links.append((self._href, text))
            self._href = None


def job_link(raw: str) -> str | None:
    """
    The plain job link for a URL in an alert email, or None when it isn't
    one (or is account plumbing). Tracking wrappers are unwrapped here, so
    the tracked URL itself is never fetched.
    """
    url = unwrap_link(html.unescape((raw or "").strip()))
    if not url.lower().startswith(("http://", "https://")) or _NEVER.search(url):
        return None
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host.endswith("linkedin.com"):
        match = _LINKEDIN_JOB.search(parts.path)
        return f"https://www.linkedin.com/jobs/view/{match[1]}/" if match else None
    if host.endswith("indeed.com"):
        jk = parse_qs(parts.query).get("jk", [""])[0]
        if re.fullmatch(r"[0-9a-f]{16}", jk):
            return f"https://www.indeed.com/viewjob?jk={jk}"
        return None
    if not _JOBBY_PATH.search(parts.path + ("?" + parts.query if parts.query else "")):
        return None
    return canonical_url(url)


def extract_links(body_html: str | None, body_plain: str | None) -> list[list[str]]:
    """[[url, title], ...] job links, once each, in order, at most 25."""
    found: list[tuple[str, str]] = []
    if body_html:
        parser = _Anchors()
        try:
            parser.feed(body_html[:MAX_BODY_CHARS])
            parser.close()
        except Exception:  # malformed HTML: keep what was parsed
            pass
        found.extend(parser.links)
    if body_plain:
        found.extend((u, "") for u in _URL_IN_TEXT.findall(body_plain[:MAX_BODY_CHARS]))
    out: list[list[str]] = []
    seen: set[str] = set()
    for raw, text in found:
        if _LIST_LINK_TEXT.match(text):
            continue
        url = job_link(raw)
        if url and url not in seen:
            seen.add(url)
            out.append([url, text[:300]])
            if len(out) >= MAX_LINKS_PER_MESSAGE:
                break
    return out


# --- the user's forwarding source ---------------------------------------------


async def get_source(user_id: str) -> CareerSearchSources | None:
    async with async_db.get_db_session() as session:
        return (
            await session.execute(
                Select(CareerSearchSources).where(
                    CareerSearchSources.user_id == user_id,
                    CareerSearchSources.provider == PROVIDER,
                )
            )
        ).scalar_one_or_none()


async def create_source(user_id: str) -> str:
    """The user's forwarding source (one per user). Returns its id."""
    existing = await get_source(user_id)
    if existing:
        return existing.pkid
    pkid = str(uuid.uuid4())
    async with async_db.get_db_session() as session:
        session.add(
            CareerSearchSources(
                pkid=pkid,
                user_id=user_id,
                provider=PROVIDER,
                board_key=new_token(),
                company_name="Forwarded job alerts",
                enabled=True,
                interval_minutes=IDLE_INTERVAL_MINUTES,
                next_due_at=_now() + timedelta(minutes=IDLE_INTERVAL_MINUTES),
                status="new",
                consecutive_failures=0,
                baseline_done=True,
            )
        )
        await session.commit()
    return pkid


# --- receiving ------------------------------------------------------------------


@dataclass(frozen=True)
class Received:
    accepted: bool
    reason: str | None = None
    links: int = 0


async def _note_rejection(source_id: str, reason: Reject) -> None:
    """Shown on the Sources page, so the user can see why mail went missing."""
    async with async_db.get_db_session() as session:
        await session.execute(
            update(CareerSearchSources)
            .where(CareerSearchSources.pkid == source_id)
            .values(last_error_code=f"inbound_{reason}")
        )
        await session.commit()


async def _note_refusal_by_token(recipient: str, reason: Reject) -> None:
    """
    Records a refusal made before the source was known (signature, timestamp,
    domain, disabled source) on the source whose token the address carries, so
    a misconfiguration shows on the Sources page instead of only in the log.
    Only a label is written; the message is still refused. The token is the
    user's private address, so only someone who has it can set the label.
    """
    user_token = token_from_recipient(recipient, any_domain=True)
    if user_token is None:
        return
    async with async_db.get_db_session() as session:
        await session.execute(
            update(CareerSearchSources)
            .where(
                CareerSearchSources.provider == PROVIDER,
                CareerSearchSources.board_key == user_token,
            )
            .values(last_error_code=f"inbound_{reason}")
        )
        await session.commit()


def _envelope_problem(form) -> Reject | None:
    """Mailgun's signature and timestamp: is this really Mailgun, just now?"""
    timestamp = str(form.get("timestamp") or "")
    token = str(form.get("token") or "")
    if not signature_ok(timestamp, token, str(form.get("signature") or "")):
        return Reject.BAD_SIGNATURE
    if not fresh(timestamp):
        return Reject.STALE
    return None


async def _find_source(
    user_token: str,
) -> tuple[CareerSearchSources, CareerEmailSettings | None] | None:
    """The enabled forwarding source for this token, with its owner's mail prefs."""
    async with async_db.get_db_session() as session:
        source = (
            await session.execute(
                Select(CareerSearchSources).where(
                    CareerSearchSources.provider == PROVIDER,
                    CareerSearchSources.board_key == user_token,
                    CareerSearchSources.enabled.is_(True),
                )
            )
        ).scalar_one_or_none()
        if source is None:
            return None
        prefs = (
            await session.execute(
                Select(CareerEmailSettings).where(
                    CareerEmailSettings.user_id == source.user_id
                )
            )
        ).scalar_one_or_none()
    return source, prefs


def _sender_problem(form, prefs: CareerEmailSettings | None) -> Reject | None:
    """Why the sender can't be trusted, or None."""
    confirmed = (
        decrypt_text(prefs.encrypted_address)
        if prefs and prefs.address_verified_at and prefs.encrypted_address
        else None
    )
    if confirmed is None:
        return Reject.NOT_CONFIRMED
    if not sender_matches(
        confirmed, str(form.get("sender") or ""), str(form.get("from") or "")
    ):
        return Reject.WRONG_SENDER
    if not authenticated(str(form.get("message-headers") or "")):
        return Reject.NOT_AUTHENTICATED
    return None


async def _store(
    source: CareerSearchSources, links: list[list[str]], form, token: str
) -> Received:
    """Keeps the message (once) and makes the source due."""
    # Mailgun's token is unique per delivery; the Message-Id catches the same
    # alert forwarded twice.
    message_id = str(form.get("Message-Id") or form.get("message-id") or token)
    hashed = hashlib.sha256(message_id.strip().encode()).hexdigest()
    now = _now()
    async with async_db.get_db_session() as session:
        result = await session.execute(
            sqlite_insert(CareerInboundMessages)
            .values(
                pkid=str(uuid.uuid4()),
                user_id=source.user_id,
                source_id=source.pkid,
                message_hash=hashed,
                received_at=now,
                encrypted_links=encrypt_text(json.dumps(links)),
                link_count=len(links),
                state="pending",
                key_version=1,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "message_hash"])
        )
        if result.rowcount == 0:
            await session.rollback()
            return Received(False, Reject.DUPLICATE)
        # Due now (a minute back, as source_service.DUE_NOW_SLACK): the next
        # worker pass checks the links.
        await session.execute(
            update(CareerSearchSources)
            .where(CareerSearchSources.pkid == source.pkid)
            .values(next_due_at=now - timedelta(minutes=1), last_error_code=None)
        )
        await session.commit()
    return Received(True, None, len(links))


async def receive(form) -> Received:
    """
    Mailgun's POST (form fields). Verifies it, keeps its job links and makes
    the user's source due. Never raises for bad input.
    """
    if not configured():
        # No signing key: nothing can be verified, and the Sources page
        # already says receiving isn't set up.
        return Received(False, Reject.OFF)
    recipient = str(form.get("recipient") or "")
    found = None
    reason = _envelope_problem(form)
    if reason is None:
        user_token = token_from_recipient(recipient)
        found = await _find_source(user_token) if user_token else None
        reason = None if found else Reject.UNKNOWN_RECIPIENT
    if found is None:
        await _note_refusal_by_token(recipient, reason)
        return Received(False, reason)
    source, prefs = found
    token = str(form.get("token") or "")
    reason = _sender_problem(form, prefs)
    if reason:
        await _note_rejection(source.pkid, reason)
        return Received(False, reason)

    links = extract_links(
        str(form.get("body-html") or ""), str(form.get("body-plain") or "")
    )
    if not links:
        await _note_rejection(source.pkid, Reject.NO_LINKS)
        return Received(False, Reject.NO_LINKS)
    return await _store(source, links, form, token)


# --- processing (worker) --------------------------------------------------------


async def process(user, source: CareerSearchSources, counts, *, transport=None) -> None:
    """Checks the links of up to MAX_MESSAGES_PER_RUN pending messages."""
    from .web_discovery import check_links  # late: web_discovery is a sibling

    async with async_db.get_db_session() as session:
        messages = (
            (
                await session.execute(
                    Select(CareerInboundMessages)
                    .where(
                        CareerInboundMessages.user_id == user.user_id,
                        CareerInboundMessages.source_id == source.pkid,
                        CareerInboundMessages.state == "pending",
                    )
                    .order_by(CareerInboundMessages.received_at)
                    .limit(MAX_MESSAGES_PER_RUN)
                )
            )
            .scalars()
            .all()
        )
    # Whole messages only, up to the run's link budget (one message always
    # fits: it holds at most MAX_LINKS_PER_MESSAGE), so a message is "done"
    # exactly when all its links were checked.
    taken, links = [], []
    for message in messages:
        if taken and len(links) + message.link_count > MAX_LINKS_PER_RUN:
            break
        taken.append(message)
        links.extend(
            tuple(pair) for pair in json.loads(decrypt_text(message.encrypted_links))
        )
    messages = taken
    counts.fetched = len(links)
    counts.extra["messages"] = len(messages)
    await check_links(
        user,
        source,
        links,
        counts,
        source_type="email_alert",
        source_label="Forwarded job alert",
        limit=MAX_LINKS_PER_RUN,
        transport=transport,
    )
    async with async_db.get_db_session() as session:
        await session.execute(
            update(CareerInboundMessages)
            .where(CareerInboundMessages.pkid.in_([m.pkid for m in messages]))
            .values(state="done", processed_at=_now())
        )
        # More waiting: due again now rather than in a day.
        remaining = (
            await session.execute(
                Select(CareerInboundMessages.pkid)
                .where(
                    CareerInboundMessages.user_id == user.user_id,
                    CareerInboundMessages.source_id == source.pkid,
                    CareerInboundMessages.state == "pending",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        await session.commit()
    if remaining:
        counts.extra["more_pending"] = True
