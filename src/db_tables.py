# -*- coding: utf-8 -*-
"""
SQLAlchemy ORM models for mrie's Notes + Links (WebLinks) feature.

mrie owns its own private database - this is no longer a shared schema with
devsetgo.com (dsg). Table structure originated as a port of dsg's
src/db_tables.py (kept for continuity while notes are imported from dsg's
export), but mrie is free to evolve its own schema independently from here
on. Schema is managed by Alembic (see alembic/) for the SQLite file
database; the in-memory test database uses create_tables() on boot instead
(see resources.py::startup_event()).
"""

import re

from dsg_lib.async_database_functions import base_schema
from loguru import logger
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.orm import class_mapper, relationship

from .db_init import async_db
from .functions.encrypt import (
    DecryptionError,
    EncryptionError,
    decrypt_text,
    encrypt_text,
)

schema_base = base_schema.SchemaBaseSQLite

CASCADE_ALL_DELETE = "all,delete"
USERS_PKID_FK = "users.pkid"
OPPORTUNITIES_PKID_FK = "career_opportunities.pkid"
SEARCH_SOURCES_PKID_FK = "career_search_sources.pkid"


class Users(schema_base, async_db.Base):
    __tablename__ = "users"  # Name of the table in the database
    __tableargs__ = {"comment": "Users of the application"}

    first_name = Column(String, unique=False, index=True)
    last_name = Column(String, unique=False, index=True)
    user_name = Column(String, unique=True, index=True, nullable=False)
    email = Column(String, unique=False, index=True, nullable=True)
    provider = Column(String, unique=False)
    my_timezone = Column(String, unique=False, index=True, default="America/New_York")
    is_active = Column(Boolean, default=True, nullable=False)
    is_admin = Column(Boolean, default=False, nullable=False)
    update_by = Column(String, unique=False, index=True)
    date_last_login = Column(DateTime, unique=False, index=True)
    is_locked = Column(Boolean, default=False, index=True, nullable=False)
    roles = Column(JSON, default={})  # Roles of the user
    removal_flag = Column(DateTime, index=True)

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}"

    def to_dict(self):
        return {
            c.key: getattr(self, c.key) for c in class_mapper(self.__class__).columns
        }

    # Only relationships to tables mrie actually maps. dsg's Users model also
    # relates to Posts, but mrie has no Posts model - leaving that
    # relationship in would break mapper configuration (dangling class name).
    web_links = relationship(
        "WebLinks", back_populates="users", cascade=CASCADE_ALL_DELETE
    )
    notes = relationship("Notes", back_populates="users", cascade=CASCADE_ALL_DELETE)
    note_metrics = relationship(
        "NoteMetrics", back_populates="users", cascade=CASCADE_ALL_DELETE
    )
    notifications = relationship(
        "Notifications", back_populates="users", cascade=CASCADE_ALL_DELETE
    )
    webauthn_credentials = relationship(
        "WebAuthnCredentials", back_populates="users", cascade=CASCADE_ALL_DELETE
    )


class WebAuthnCredentials(schema_base, async_db.Base):
    __tablename__ = "webauthn_credentials"
    __tableargs__ = {"comment": "Registered passkeys for login"}

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    credential_id = Column(String, unique=True, index=True, nullable=False)
    public_key = Column(LargeBinary, nullable=False)
    sign_count = Column(Integer, default=0, nullable=False)
    transports = Column(JSON, default=list)
    device_name = Column(String, nullable=True)
    date_last_used = Column(DateTime, nullable=True)

    users = relationship("Users", back_populates="webauthn_credentials")

    def to_dict(self):
        return {
            c.key: getattr(self, c.key) for c in class_mapper(self.__class__).columns
        }


class WebLinks(schema_base, async_db.Base):
    __tablename__ = "web_links"  # Name of the table in the database
    __tableargs__ = {"comment": "Interesting things that the user finds"}

    title = Column(String, unique=False, index=True)
    summary = Column(String, unique=False)
    comment = Column(String, unique=False)
    url = Column(String, unique=False, index=True)
    category = Column(String, unique=False, index=True)
    public = Column(Boolean, default=False)
    image_preview_data = Column(
        LargeBinary,
        nullable=True,
        comment="Binary data of the image preview of the webpage",
    )
    ai_fix = Column(Boolean, default=False)

    user_id = Column(String, ForeignKey(USERS_PKID_FK))
    users = relationship("Users", back_populates="web_links")

    def to_dict(self):
        return {
            c.key: getattr(self, c.key) for c in class_mapper(self.__class__).columns
        }

    @property
    def is_youtube(self) -> bool:
        if not self.url:
            return False
        url_lower = self.url.lower()
        return "youtube.com" in url_lower or "youtu.be" in url_lower

    def update_ai_fix(self):
        self.ai_fix = compute_weblink_ai_fix(
            image_preview_data=self.image_preview_data,
            title=self.title,
            summary=self.summary,
        )


# Placeholder title/summary while a link's AI analysis runs in the
# background (see src/functions/link_analysis.py).
WEBLINK_PROCESSING = "Processing"


def compute_weblink_ai_fix(*, image_preview_data, title, summary) -> bool:
    """
    Same rule as `WebLinks.update_ai_fix()`/the before_insert/before_update
    listeners below, extracted so it can also be called explicitly wherever
    a WebLinks row is created/updated via `db_ops.execute_one()` with a
    Core-level `insert()`/`update()` statement - those bypass SQLAlchemy's
    ORM mapper events entirely (they only fire for `session.add()`/flush),
    so the listeners below silently would not run for that path.

    A "Processing" placeholder counts as missing: otherwise the screenshot
    step, which recomputes this, would clear the flag on a link whose AI
    analysis never actually filled in its title/summary.
    """
    return (
        image_preview_data is None
        or title in (None, WEBLINK_PROCESSING)
        or summary in (None, WEBLINK_PROCESSING)
    )


@event.listens_for(WebLinks, "before_insert")
def before_insert_listener(mapper, connection, target):
    target.update_ai_fix()


@event.listens_for(WebLinks, "before_update")
def before_update_listener(mapper, connection, target):
    target.update_ai_fix()


class Categories(schema_base, async_db.Base):
    __tablename__ = "categories"  # Name of the table in the database
    __tableargs__ = {"comment": "Categories of interesting things"}

    name = Column(String(50), unique=False, index=True)
    description = Column(String(500), unique=False, index=True)
    is_post = Column(Boolean, default=False, index=True)
    is_weblink = Column(Boolean, default=False, index=True)
    is_system = Column(Boolean, default=True, index=True)

    def to_dict(self):
        return {
            c.key: getattr(self, c.key) for c in class_mapper(self.__class__).columns
        }


class NoteMetrics(schema_base, async_db.Base):
    __tablename__ = "note_metrics"

    user_id = Column(
        String, ForeignKey(USERS_PKID_FK), nullable=False, index=True, unique=True
    )
    # Python-computed rollups (rolling averages, streaks/milestones via
    # date-set walking, mood-weighted means keyed by
    # settings.mood_analysis_weights, 90-day tag trend deltas) - not
    # expressible in plain SQL, so this stays a stored column on every
    # dialect. See functions/notes_metrics.py::_compute_metrics_bundle().
    metrics = Column(JSON)
    users = relationship("Users", back_populates="note_metrics")

    # Plain scalar aggregates, recomputed from `notes` by
    # functions/notes_metrics.py::update_notes_metrics(). Field names must
    # match NOTE_METRICS_SCALAR_FIELDS below - notes_metrics.py builds its
    # insert/update dict from that list.
    word_count = Column(Integer, default=0)
    character_count = Column(Integer, default=0)
    note_count = Column(Integer, default=0)
    mood_metric = Column(JSON)
    ai_fix_count = Column(Integer, default=0)
    total_unique_tag_count = Column(Integer, default=0)

    def to_dict(self):
        return {
            c.key: getattr(self, c.key) for c in class_mapper(self.__class__).columns
        }


# Single source of truth for NoteMetrics' six plain scalar aggregate field
# names, shared with notes_metrics.py's dict-building code.
NOTE_METRICS_SCALAR_FIELDS = (
    "word_count",
    "character_count",
    "note_count",
    "ai_fix_count",
    "total_unique_tag_count",
    "mood_metric",
)


class Notes(schema_base, async_db.Base):
    __tablename__ = "notes"
    __tableargs__ = {"comment": "Notes that the user writes"}

    mood = Column(String(500), unique=False, index=True)
    mood_analysis = Column(String(500), unique=False, index=True)
    _note = Column(LargeBinary, unique=False, nullable=False)
    _summary = Column(LargeBinary, unique=False)
    tags = Column(JSON)
    word_count = Column(Integer)
    character_count = Column(Integer)
    ai_fix = Column(Boolean, default=False)
    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    users = relationship("Users", back_populates="notes")
    demo_created = Column(Integer, default=0, index=True)

    def to_dict(self):
        data = {
            c.key: getattr(self, c.key) for c in class_mapper(self.__class__).columns
        }
        data["note"] = self.note
        data["summary"] = self.summary
        return data

    @property
    def note(self):
        try:
            return decrypt_text(self._note)
        except DecryptionError as e:
            error: str = f"Failed to decrypt note: {e}"
            logger.error(error)
            return error

    @note.setter
    def note(self, value):
        try:
            self._note = encrypt_text(value)
        except EncryptionError as e:
            error: str = f"Failed to encrypt note: {e}"
            logger.error(error)
            return error

    @property
    def summary(self):
        try:
            return decrypt_text(self._summary)
        except DecryptionError as e:
            error: str = f"Failed to decrypt summary: {e}"
            logger.error(error)
            return error

    @summary.setter
    def summary(self, value):
        try:
            self._summary = encrypt_text(value)
        except EncryptionError as e:
            error: str = f"Failed to encrypt summary: {e}"
            logger.error(error)
            return error


def compute_note_derived_fields(
    *, note: str, mood: str, mood_analysis: str, tags: list, demo_created: int = 0
) -> dict:
    """
    Same computation as the before_insert/before_update listener below,
    extracted so it can also be called explicitly wherever a Notes row is
    created/updated via `db_ops.execute_one()` with a Core-level
    `insert()`/`update()` statement - those bypass SQLAlchemy's ORM mapper
    events entirely (they only fire for `session.add()`/flush), so the
    listener below silently would not run for that path. Returns the fields
    to pass into `.values()`: word_count, character_count, ai_fix,
    demo_created (bumped from 1 to 2, same as the listener does, so a demo
    note is only ever flagged for AI review once).
    """
    word_count = len(note.split())
    character_count = len(note)

    pattern = re.compile("[^a-zA-Z, ]")
    ai_fix = False

    if mood not in ["positive", "negative", "neutral"]:
        ai_fix = True

    if " " in mood_analysis:
        ai_fix = True

    for tag in tags:
        if pattern.search(tag) or " " in tag:
            ai_fix = True
            break

    if demo_created == 1:
        ai_fix = True
        demo_created = 2

    return {
        "word_count": word_count,
        "character_count": character_count,
        "ai_fix": ai_fix,
        "demo_created": demo_created,
    }


@event.listens_for(Notes, "before_insert")
@event.listens_for(Notes, "before_update")
def note_on_change(mapper, connection, target):
    derived = compute_note_derived_fields(
        note=target.note,
        mood=target.mood,
        mood_analysis=target.mood_analysis,
        tags=target.tags,
        demo_created=target.demo_created,
    )
    target.word_count = derived["word_count"]
    target.character_count = derived["character_count"]
    target.ai_fix = derived["ai_fix"]
    target.demo_created = derived["demo_created"]


class AboutPage(schema_base, async_db.Base):
    __tablename__ = "about_page"
    __tableargs__ = {"comment": "Singleton public About page content, admin-editable"}

    content = Column(String, nullable=False, default="")

    def to_dict(self):
        return {
            c.key: getattr(self, c.key) for c in class_mapper(self.__class__).columns
        }


class AboutImages(schema_base, async_db.Base):
    # Stored in the DB rather than on disk so the one SQLite file is the
    # whole site's state and a single backup captures the images too - see
    # src/endpoints/about.py's module docstring.
    __tablename__ = "about_images"
    __tableargs__ = {"comment": "Images uploaded via the About page editor"}

    content_type = Column(String(50), nullable=False)
    data = Column(LargeBinary, nullable=False)

    def to_dict(self):
        return {
            c.key: getattr(self, c.key) for c in class_mapper(self.__class__).columns
        }


class Notifications(schema_base, async_db.Base):
    __tablename__ = "notifications"
    __tableargs__ = {
        "comment": "User notifications from background tasks and system events"
    }

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    message = Column(String(500), nullable=False)
    category = Column(String(50), default="info", index=True)  # ai, error, info
    is_read = Column(Boolean, default=False, index=True)
    note_id = Column(String, nullable=True)  # optional link back to a note
    users = relationship("Users", back_populates="notifications")

    def to_dict(self):
        return {
            c.key: getattr(self, c.key) for c in class_mapper(self.__class__).columns
        }


# --- Career module (docs/career/) -------------------------------------------
# Every career table carries user_id, child tables included, and every query
# filters on it (docs/career/E0_ASSESSMENT.md section 7, I1). No relationship()
# back to Users and no ON DELETE CASCADE: deleting a user must go through the
# career purge (I8), so with foreign_keys=ON a plain user delete fails rather
# than silently dropping or orphaning career history.
# Encrypted columns hold Fernet tokens (functions/encrypt.py). key_version
# records which key wrote them, so a separate career key can come later.


class CareerProfiles(schema_base, async_db.Base):
    """One row per user: the profile being edited, not yet approved."""

    __tablename__ = "career_profiles"
    __table_args__ = {"comment": "Career profile drafts, one per user"}

    user_id = Column(
        String, ForeignKey(USERS_PKID_FK), nullable=False, unique=True, index=True
    )
    # The pydantic-schemaforms save_steps wizard state, between steps.
    encrypted_wizard_state = Column(LargeBinary, nullable=True)
    # A complete, validated profile waiting for approval.
    encrypted_draft = Column(LargeBinary, nullable=True)
    draft_updated_at = Column(DateTime, nullable=True)
    key_version = Column(Integer, nullable=False, default=1)


class CareerProfileVersions(schema_base, async_db.Base):
    """
    Approved profiles. Never updated or deleted: assessments reference the
    exact version they were made with. The active version is the highest
    version_no, so there's no pointer column to keep in sync.
    """

    __tablename__ = "career_profile_versions"
    __table_args__ = (
        UniqueConstraint("user_id", "version_no", name="uq_career_profile_version"),
        {"comment": "Immutable approved career profile versions"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    profile_id = Column(
        String, ForeignKey("career_profiles.pkid"), nullable=False, index=True
    )
    version_no = Column(Integer, nullable=False)
    schema_version = Column(String(20), nullable=False)
    encrypted_profile_json = Column(LargeBinary, nullable=False)
    # sha256 of the canonical JSON, so "approve the same thing twice" and
    # "approve what I reviewed" can be checked without decrypting.
    content_hash = Column(String(64), nullable=False)
    approved_at = Column(DateTime, nullable=False)
    key_version = Column(Integer, nullable=False, default=1)


class CareerPolicies(schema_base, async_db.Base):
    """One row per user: the search policy being edited, not yet approved."""

    __tablename__ = "career_policies"
    __table_args__ = {"comment": "Career search policy drafts, one per user"}

    user_id = Column(
        String, ForeignKey(USERS_PKID_FK), nullable=False, unique=True, index=True
    )
    encrypted_wizard_state = Column(LargeBinary, nullable=True)
    encrypted_draft = Column(LargeBinary, nullable=True)
    draft_updated_at = Column(DateTime, nullable=True)
    key_version = Column(Integer, nullable=False, default=1)


class CareerPolicyVersions(schema_base, async_db.Base):
    """Approved search policies; immutable, like CareerProfileVersions."""

    __tablename__ = "career_policy_versions"
    __table_args__ = (
        UniqueConstraint("user_id", "version_no", name="uq_career_policy_version"),
        {"comment": "Immutable approved career search policy versions"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    policy_id = Column(
        String, ForeignKey("career_policies.pkid"), nullable=False, index=True
    )
    version_no = Column(Integer, nullable=False)
    schema_version = Column(String(20), nullable=False)
    encrypted_policy_json = Column(LargeBinary, nullable=False)
    content_hash = Column(String(64), nullable=False)
    approved_at = Column(DateTime, nullable=False)
    key_version = Column(Integer, nullable=False, default=1)


class CareerResumes(schema_base, async_db.Base):
    """
    One row per résumé version. Its content never changes after upload:
    an edited résumé is a new row. Approved ones are retired, never deleted,
    because applications record the exact version sent.
    """

    __tablename__ = "career_resumes"
    __table_args__ = (
        # At most one default per user, enforced by the database.
        Index(
            "uq_career_resumes_one_default",
            "user_id",
            unique=True,
            sqlite_where=text("is_default = 1"),
        ),
        {"comment": "Career résumé library, versions per user"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    version_label = Column(String(100), nullable=False)
    # The original file; None for pasted text.
    encrypted_file_bytes = Column(LargeBinary, nullable=True)
    encrypted_extracted_text = Column(LargeBinary, nullable=False)
    text_truncated = Column(Boolean, nullable=False, default=False)
    # Generated by the app (never the uploaded name as a path), ASCII only.
    safe_filename = Column(String(120), nullable=False)
    # Detected from the file's signature, not the browser's content type.
    mime_type = Column(String(100), nullable=False)
    size_bytes = Column(Integer, nullable=False)
    # Of the file bytes, or of the text when pasted: catches duplicates.
    sha256 = Column(String(64), nullable=False, index=True)
    approved_at = Column(DateTime, nullable=True)
    retired_at = Column(DateTime, nullable=True)
    is_default = Column(Boolean, nullable=False, default=False)
    key_version = Column(Integer, nullable=False, default=1)


class CareerCompanies(schema_base, async_db.Base):
    """Employers, per user. Name matching is per user only (I5)."""

    __tablename__ = "career_companies"
    __table_args__ = (
        UniqueConstraint("user_id", "normalized_name", name="uq_career_company_name"),
        {"comment": "Employers in a user's career search"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    display_name = Column(String(200), nullable=False)
    normalized_name = Column(String(200), nullable=False)
    domain = Column(String(255), nullable=True)


class CareerOpportunities(schema_base, async_db.Base):
    """
    One canonical job posting, which can be reached through several sources.
    Posting text is public, so it's plaintext; the private DB keeps the fact
    that this user is looking at it.
    """

    __tablename__ = "career_opportunities"
    __table_args__ = {"comment": "Job opportunities in a user's career search"}

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    company_id = Column(
        String, ForeignKey("career_companies.pkid"), nullable=True, index=True
    )
    # Only when the listing hides the employer; otherwise company_id is set.
    company_confidential = Column(Boolean, nullable=False, default=False)
    title = Column(String(300), nullable=False)
    normalized_title = Column(String(300), nullable=False, index=True)
    canonical_url = Column(String(2000), nullable=True)
    requisition_id = Column(String(100), nullable=True)
    location_text = Column(String(300), nullable=True)
    remote_mode = Column(String(20), nullable=False, default="unknown")
    first_seen_at = Column(DateTime, nullable=False)
    last_seen_at = Column(DateTime, nullable=False)
    # Only from the posting itself (JSON-LD datePosted) or the user; never an
    # "updated" date (AC-13). posted_date_source says which.
    posted_at = Column(DateTime, nullable=True)
    posted_date_source = Column(String(20), nullable=True)
    availability_state = Column(String(20), nullable=False, default="unverified")
    review_state = Column(String(20), nullable=False, default="new", index=True)
    # "complete", or "incomplete" with a reason (no usable description).
    completeness = Column(String(20), nullable=False, default="incomplete")
    incomplete_reason = Column(String(300), nullable=True)


class CareerOpportunitySources(schema_base, async_db.Base):
    """
    How an opportunity was reached. identity_key is the deterministic
    identity (spec 9.2: provider board + ID, then company + requisition, then
    canonical URL, then exact pasted text); the unique constraint makes a
    repeated import attach to the same opportunity instead of duplicating it.
    """

    __tablename__ = "career_opportunity_sources"
    __table_args__ = (
        UniqueConstraint("user_id", "identity_key", name="uq_career_source_identity"),
        {"comment": "Where each career opportunity was found"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    opportunity_id = Column(
        String, ForeignKey(OPPORTUNITIES_PKID_FK), nullable=False, index=True
    )
    source_type = Column(String(30), nullable=False)  # manual_paste, manual_url
    source_label = Column(String(100), nullable=False)  # what the user called it
    identity_key = Column(String(2100), nullable=False)
    canonical_url = Column(String(2000), nullable=True)
    discovered_at = Column(DateTime, nullable=False)
    last_seen_at = Column(DateTime, nullable=False)
    fetch_status = Column(String(20), nullable=False)  # ok, failed, not_fetched
    # The job feed this identity came from (None for manual imports), and how
    # many complete runs of that feed in a row didn't list it (spec 9.3).
    search_source_id = Column(
        String, ForeignKey(SEARCH_SOURCES_PKID_FK), nullable=True, index=True
    )
    consecutive_misses = Column(Integer, nullable=False, default=0, server_default="0")


class CareerJobSnapshots(schema_base, async_db.Base):
    """
    An immutable copy of a posting's text as normalized paragraphs with IDs
    (j1, j2, ...). The latest captured_at is the current one. Assessments
    cite paragraph IDs of a specific snapshot.
    """

    __tablename__ = "career_job_snapshots"
    __table_args__ = (
        UniqueConstraint("opportunity_id", "content_hash", name="uq_career_snapshot"),
        {"comment": "Normalized text snapshots of career job postings"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    opportunity_id = Column(
        String, ForeignKey(OPPORTUNITIES_PKID_FK), nullable=False, index=True
    )
    source_id = Column(
        String, ForeignKey("career_opportunity_sources.pkid"), nullable=True
    )
    content_hash = Column(String(64), nullable=False)
    paragraphs_json = Column(JSON, nullable=False)  # [{"id": "j1", "text": ...}]
    truncated = Column(Boolean, nullable=False, default=False)
    captured_at = Column(DateTime, nullable=False, index=True)


class CareerAccounts(schema_base, async_db.Base):
    """
    Per-user career controls the admin sets (E0_ASSESSMENT.md section 10).
    No row means the defaults: not paused, the site's monthly cap.
    """

    __tablename__ = "career_accounts"
    __table_args__ = {"comment": "Per-user career AI pause and budget"}

    user_id = Column(
        String, ForeignKey(USERS_PKID_FK), nullable=False, unique=True, index=True
    )
    ai_paused = Column(Boolean, nullable=False, default=False)
    search_paused = Column(Boolean, nullable=False, default=False)
    # Micro-dollars (1e-6 USD); None = the site's monthly cap.
    monthly_ai_budget_micros = Column(Integer, nullable=True)
    paused_at = Column(DateTime, nullable=True)
    paused_reason = Column(String(300), nullable=True)  # the admin's own note


class CareerUsageLedger(schema_base, async_db.Base):
    """
    One row per paid model call: reserved before the call, settled after.
    Usage only (who, when, what kind of call, model, tokens, cost); no
    free-text column, so it can't hold job or profile content.
    """

    __tablename__ = "career_usage_ledger"
    __table_args__ = {"comment": "Career AI spend: reservations and actual usage"}

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    operation = Column(String(30), nullable=False)  # qualification, extraction, ...
    model = Column(String(100), nullable=False)
    # Micro-dollars (1e-6 USD): one call costs a fraction of a cent.
    reserved_micros = Column(Integer, nullable=False)
    actual_micros = Column(Integer, nullable=True)
    input_tokens = Column(Integer, nullable=True)
    output_tokens = Column(Integer, nullable=True)
    # reserved -> settled (call made) | released (call not made or no usage)
    status = Column(String(20), nullable=False, default="reserved", index=True)
    error_code = Column(String(50), nullable=True)
    reserved_at = Column(DateTime, nullable=False, index=True)
    settled_at = Column(DateTime, nullable=True)


class CareerWorkItems(schema_base, async_db.Base):
    """
    Queued work (spec 12.2): today only "qualify" an opportunity. A worker
    claims an item with a conditional UPDATE that sets a lease, so two
    workers can never run the same item; an expired lease can be reclaimed.
    idempotency_key makes re-queuing the same evaluation a no-op.
    """

    __tablename__ = "career_work_items"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "kind", "idempotency_key", name="uq_career_work_item"
        ),
        {"comment": "Career background work queue"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    kind = Column(String(30), nullable=False)
    idempotency_key = Column(String(64), nullable=False)
    # IDs only, never profile or job text (spec 6.2).
    payload_json = Column(JSON, nullable=False)
    # pending -> leased -> completed | retry_wait -> ... | dead_letter
    state = Column(String(20), nullable=False, default="pending", index=True)
    available_at = Column(DateTime, nullable=False, index=True)
    attempt_count = Column(Integer, nullable=False, default=0)
    lease_token = Column(String(36), nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    last_error_code = Column(String(50), nullable=True)


class CareerAssessments(schema_base, async_db.Base):
    """
    One model evaluation of one job snapshot against exact profile and
    policy versions. Never updated: a new profile, policy, prompt or model
    is a new assessment (evaluation_key). The model's answer is encrypted;
    the deterministic scores beside it are what lists sort by.
    """

    __tablename__ = "career_assessments"
    __table_args__ = (
        UniqueConstraint("user_id", "evaluation_key", name="uq_career_assessment"),
        {"comment": "Career job qualification results"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    opportunity_id = Column(
        String, ForeignKey(OPPORTUNITIES_PKID_FK), nullable=False, index=True
    )
    snapshot_id = Column(
        String, ForeignKey("career_job_snapshots.pkid"), nullable=False
    )
    profile_version_id = Column(
        String, ForeignKey("career_profile_versions.pkid"), nullable=False
    )
    policy_version_id = Column(
        String, ForeignKey("career_policy_versions.pkid"), nullable=False
    )
    evaluation_key = Column(String(64), nullable=False)
    provider = Column(String(30), nullable=False)
    model = Column(String(100), nullable=False)
    prompt_version = Column(String(20), nullable=False)
    prompt_hash = Column(String(64), nullable=False)
    output_schema_version = Column(String(20), nullable=False)
    formula_version = Column(String(20), nullable=False)
    encrypted_result = Column(LargeBinary, nullable=False)
    # Deterministic, from scoring.py; reasons encrypted (they echo the policy).
    candidate_fit = Column(Integer, nullable=True)
    fit_coverage = Column(Integer, nullable=False)
    eligibility = Column(String(20), nullable=False)
    encrypted_eligibility_reasons = Column(LargeBinary, nullable=False)
    priority = Column(String(20), nullable=False, index=True)
    input_tokens = Column(Integer, nullable=True)
    output_tokens = Column(Integer, nullable=True)
    cost_micros = Column(Integer, nullable=True)
    key_version = Column(Integer, nullable=False, default=1)


class CareerEvents(schema_base, async_db.Base):
    """
    Append-only history: review decisions on an opportunity now, application
    stages and interviews from E3b (application_id). Never updated or
    deleted. Details are encrypted: a dismissal reason can be personal.
    """

    __tablename__ = "career_events"
    __table_args__ = {"comment": "Career decision and application history"}

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    opportunity_id = Column(
        String, ForeignKey(OPPORTUNITIES_PKID_FK), nullable=True, index=True
    )
    application_id = Column(String, nullable=True, index=True)
    event_type = Column(String(30), nullable=False)
    # When it happened (may be in the past for a recorded event), separate
    # from date_created (when it was recorded).
    event_at = Column(DateTime, nullable=False)
    encrypted_details = Column(LargeBinary, nullable=True)
    key_version = Column(Integer, nullable=False, default=1)


class CareerNotificationOutbox(schema_base, async_db.Base):
    """
    Alerts to show or send (spec 13.1). In-app only for now: the dashboard
    lists unread ones. dedupe_key makes the same alert for the same posting
    text happen once. No text column: the page builds the wording from the
    opportunity it links to.
    """

    __tablename__ = "career_notification_outbox"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "channel", "dedupe_key", name="uq_career_outbox_dedupe"
        ),
        {"comment": "Career alerts, deduplicated per user and channel"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    opportunity_id = Column(
        String, ForeignKey(OPPORTUNITIES_PKID_FK), nullable=True, index=True
    )
    event_type = Column(String(30), nullable=False)  # high_priority, ...
    channel = Column(String(20), nullable=False, default="in_app")
    dedupe_key = Column(String(64), nullable=False)
    # in_app: pending (unread) -> read. email: pending -> sending (leased)
    # -> sent | failed (gave up) | expired (too old to send) | cancelled.
    state = Column(String(20), nullable=False, default="pending", index=True)
    delivered_at = Column(DateTime, nullable=True)  # in_app: when marked read
    # Email delivery only: retries with backoff, and a lease while sending.
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at = Column(DateTime, nullable=True, index=True)
    lease_expires_at = Column(DateTime, nullable=True)
    last_error_code = Column(String(30), nullable=True)


class CareerLeads(schema_base, async_db.Base):
    """
    A page a web search cited that couldn't be confirmed as a job posting
    (spec 8.4, AC-30): unverified until the user imports it, so it can never
    raise an alert. One row per canonical URL per user; seeing it again only
    updates last_seen_at and times_seen.
    """

    __tablename__ = "career_leads"
    __table_args__ = (
        UniqueConstraint("user_id", "url_hash", name="uq_career_leads_url"),
        {"comment": "Unverified job leads from web searches"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    source_id = Column(
        String, ForeignKey(SEARCH_SOURCES_PKID_FK), nullable=True, index=True
    )
    url_hash = Column(String(64), nullable=False)  # sha256 of the canonical URL
    encrypted_url = Column(LargeBinary, nullable=False)
    encrypted_title = Column(LargeBinary, nullable=True)  # the citation's title
    # Why it isn't verified: fetch_failed, not_a_posting, no_description.
    reason = Column(String(30), nullable=False)
    state = Column(String(20), nullable=False, default="new", index=True)
    first_seen_at = Column(DateTime, nullable=False)
    last_seen_at = Column(DateTime, nullable=False)
    times_seen = Column(Integer, nullable=False, default=1)
    opportunity_id = Column(String, ForeignKey(OPPORTUNITIES_PKID_FK), nullable=True)
    key_version = Column(Integer, nullable=False, default=1)


class CareerInboundMessages(schema_base, async_db.Base):
    """
    A forwarded job-alert email (spec 8.3, E5b), reduced to its job links on
    arrival: no body, subject or headers are kept. The worker checks the
    links later. message_hash dedupes Mailgun's retries and re-forwards.
    """

    __tablename__ = "career_inbound_messages"
    __table_args__ = (
        UniqueConstraint("user_id", "message_hash", name="uq_career_inbound_message"),
        {"comment": "Forwarded job-alert emails, as job links"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    source_id = Column(
        String, ForeignKey(SEARCH_SOURCES_PKID_FK), nullable=False, index=True
    )
    message_hash = Column(String(64), nullable=False)
    received_at = Column(DateTime, nullable=False)
    encrypted_links = Column(LargeBinary, nullable=False)  # JSON [[url, title], ...]
    link_count = Column(Integer, nullable=False)
    state = Column(String(20), nullable=False, default="pending", index=True)
    processed_at = Column(DateTime, nullable=True)
    key_version = Column(Integer, nullable=False, default=1)


class CareerEmailSettings(schema_base, async_db.Base):
    """
    Where and when a user's career alerts are emailed (spec 13.1, E7b).
    One row per user. The address is encrypted and used only after the user
    confirms a one-time code sent to it; only the code's hash is stored.
    """

    __tablename__ = "career_email_settings"
    __table_args__ = ({"comment": "Career email alert settings, one per user"},)

    user_id = Column(
        String, ForeignKey(USERS_PKID_FK), nullable=False, unique=True, index=True
    )
    encrypted_address = Column(LargeBinary, nullable=True)
    address_verified_at = Column(DateTime, nullable=True)
    code_hash = Column(String(64), nullable=True)
    code_expires_at = Column(DateTime, nullable=True)
    code_attempts = Column(Integer, nullable=False, default=0)
    # The last code or test message sent on request: rate-limits both.
    last_manual_send_at = Column(DateTime, nullable=True)
    # What happened to it: "accepted" by the mail service, or an error code
    # (mailer.ERROR_LABELS). Shown on the page, so a lost email is explained.
    last_send_result = Column(String(30), nullable=True)
    alerts_enabled = Column(Boolean, nullable=False, default=True)
    digest_enabled = Column(Boolean, nullable=False, default=False)
    digest_hour = Column(Integer, nullable=False, default=7)  # user's local time
    # Quiet hours, local, [start, end) and may wrap midnight; None = off.
    quiet_start_hour = Column(Integer, nullable=True)
    quiet_end_hour = Column(Integer, nullable=True)
    alerts_break_quiet = Column(Boolean, nullable=False, default=False)
    # Opt-in: put counts (never job details) in the email text.
    include_counts = Column(Boolean, nullable=False, default=False)
    last_digest_on = Column(Date, nullable=True)  # user's local date
    key_version = Column(Integer, nullable=False, default=1)


class CareerApplications(schema_base, async_db.Base):
    """
    A record of an application the user made themselves, outside MRIE
    (AC-37: nothing is ever submitted from here). It keeps the exact résumé
    version sent. Stage history is in CareerEvents (application_id).
    revision guards against two tabs changing the stage at once.
    """

    __tablename__ = "career_applications"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "opportunity_id", "attempt_no", name="uq_career_application"
        ),
        {"comment": "Career job applications the user recorded"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    opportunity_id = Column(
        String, ForeignKey(OPPORTUNITIES_PKID_FK), nullable=False, index=True
    )
    # 1 normally; a second application to the same job is a deliberate,
    # explained new attempt (spec 6.2).
    attempt_no = Column(Integer, nullable=False, default=1)
    resume_id = Column(String, ForeignKey("career_resumes.pkid"), nullable=True)
    submitted_at = Column(DateTime, nullable=True)  # None while a draft
    stage = Column(String(30), nullable=False, index=True)
    channel = Column(String(20), nullable=False)
    encrypted_confirmation = Column(LargeBinary, nullable=True)
    encrypted_notes = Column(LargeBinary, nullable=True)
    next_followup_at = Column(DateTime, nullable=True, index=True)
    closed_at = Column(DateTime, nullable=True)
    revision = Column(Integer, nullable=False, default=1)
    key_version = Column(Integer, nullable=False, default=1)


class CareerSearchSources(schema_base, async_db.Base):
    """
    A job feed one user follows, e.g. an employer's public Greenhouse board.
    Claimed by the worker with a lease like work items; every write after
    the claim checks lease_token. Configuration only, never credentials.
    """

    __tablename__ = "career_search_sources"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "provider", "board_key", name="uq_career_search_source"
        ),
        {"comment": "Job feeds a user follows"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    # greenhouse, lever, lever_eu, ashby, or web (a web search, E5a)
    provider = Column(String(30), nullable=False)
    # A feed's board key; for a web search, a random id (the query is below).
    board_key = Column(String(100), nullable=False)
    # A feed's employer; for a web search, the name the user gave it.
    company_name = Column(String(200), nullable=False)
    # Web search only: the query text (encrypted: it describes the search)
    # and where to search, "job_boards" (an ATS allowlist) or "web".
    encrypted_query = Column(LargeBinary, nullable=True)
    search_scope = Column(String(20), nullable=True)
    enabled = Column(Boolean, nullable=False, default=True)
    interval_minutes = Column(Integer, nullable=False, default=60)
    next_due_at = Column(DateTime, nullable=False, index=True)
    backoff_until = Column(DateTime, nullable=True)
    # ok, error, rate_limited, invalid (wrong board key), auth, new
    status = Column(String(20), nullable=False, default="new")
    last_error_code = Column(String(50), nullable=True)
    consecutive_failures = Column(Integer, nullable=False, default=0)
    last_run_at = Column(DateTime, nullable=True)
    last_success_at = Column(DateTime, nullable=True)
    # False until a successful run imports everything that matched (nothing
    # deferred by the per-run cap). Until then the board's existing jobs are
    # still being taken in, and raise no alerts.
    baseline_done = Column(Boolean, nullable=False, default=False)
    lease_token = Column(String(36), nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)


class CareerSearchRuns(schema_base, async_db.Base):
    """One fetch of one source: when, how it went, and counts (no job text)."""

    __tablename__ = "career_search_runs"
    __table_args__ = {"comment": "History of career job feed fetches"}

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    source_id = Column(
        String, ForeignKey(SEARCH_SOURCES_PKID_FK), nullable=False, index=True
    )
    trigger = Column(String(20), nullable=False)  # schedule, manual
    started_at = Column(DateTime, nullable=False, index=True)
    ended_at = Column(DateTime, nullable=True)
    # running, succeeded, partial (some records unreadable), failed, abandoned
    outcome = Column(String(20), nullable=False, default="running")
    counts_json = Column(JSON, nullable=False, default=dict)
    error_code = Column(String(50), nullable=True)
    complete_snapshot = Column(Boolean, nullable=False, default=False)


class CareerGapThemes(schema_base, async_db.Base):
    """
    A fit gap the user has triaged (E9, docs/career/E9_RESUME_GAPS.md). Gap
    items themselves aren't stored: they are read from the latest
    assessments each time. Only the user's decision is kept: have_it,
    partial, real_gap, not_relevant (or back to open), plus the owner's own
    answer on the theme and the latest AI review of it (E9e).
    """

    __tablename__ = "career_gap_themes"
    __table_args__ = {"comment": "Career fit gaps the user has triaged"}

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    # The label can echo the candidate (barrier text), so it's encrypted.
    encrypted_label = Column(LargeBinary, nullable=False)
    status = Column(String(20), nullable=False, default="open")
    encrypted_note = Column(LargeBinary, nullable=True)
    decided_at = Column(DateTime, nullable=True)
    # E9e: the owner's answer, and the latest review of it as JSON
    # (gap_coaching.py). Both private, so encrypted like résumés.
    encrypted_answer = Column(LargeBinary, nullable=True)
    encrypted_analysis = Column(LargeBinary, nullable=True)
    analyzed_at = Column(DateTime, nullable=True)
    key_version = Column(Integer, nullable=False, default=1)


class CareerGapThemeTexts(schema_base, async_db.Base):
    """
    Which gap texts belong to which theme. E9a maps each distinct normalized
    text to its own theme; E9b's grouping maps several texts to one.
    """

    __tablename__ = "career_gap_theme_texts"
    __table_args__ = (
        UniqueConstraint("user_id", "text_hash", name="uq_career_gap_text"),
        {"comment": "Gap texts mapped to their triaged theme"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    text_hash = Column(String(64), nullable=False)  # gap_service.text_hash()
    theme_id = Column(
        String, ForeignKey("career_gap_themes.pkid"), nullable=False, index=True
    )


class CareerGapGroupingRuns(schema_base, async_db.Base):
    """
    One AI grouping of fit gaps into themes (E9b). Holds no gap text: only
    when, which model and prompt, counts and how it ended.
    """

    __tablename__ = "career_gap_grouping_runs"
    __table_args__ = {"comment": "History of AI fit-gap grouping runs"}

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    started_at = Column(DateTime, nullable=False, index=True)
    ended_at = Column(DateTime, nullable=True)
    # running, succeeded, refused, invalid_output, api_error, timeout
    outcome = Column(String(20), nullable=False, default="running")
    error_code = Column(String(50), nullable=True)
    model = Column(String(100), nullable=True)
    prompt_hash = Column(String(64), nullable=False)
    item_count = Column(Integer, nullable=False, default=0)
    theme_count = Column(Integer, nullable=False, default=0)
    ledger_id = Column(String, nullable=True)  # CareerUsageLedger.pkid


class CareerGapResumeOverrides(schema_base, async_db.Base):
    """
    "It's on my résumé, worded differently" for one gap-review fact (E9d).
    The automatic check is computed on each page load from the default
    résumé's text, so only this decision is stored. It holds for that one
    résumé: a new default résumé is checked again from scratch.
    """

    __tablename__ = "career_gap_resume_overrides"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "fact_id", "resume_id", name="uq_career_gap_resume_override"
        ),
        {"comment": "Gap-review facts the user says a résumé already covers"},
    )

    user_id = Column(String, ForeignKey(USERS_PKID_FK), nullable=False, index=True)
    fact_id = Column(String(20), nullable=False)  # profile fact id, f-xxxxxxxx
    resume_id = Column(
        String, ForeignKey("career_resumes.pkid"), nullable=False, index=True
    )
