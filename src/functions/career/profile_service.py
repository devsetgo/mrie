# -*- coding: utf-8 -*-
"""
Career profile storage: drafts, wizard state and approved versions.

Every function takes the user_id from the route's ModuleUser and filters
on it. Nothing here reads a row by pkid alone (E0_ASSESSMENT.md section 7).

Uses its own AsyncSession rather than db_ops: db_ops commits each
statement separately and returns errors as dicts, and approval has to read
the draft, insert the version and clear the draft in one transaction.

Author:
    Mike Ryan
    MIT Licensed
"""

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from loguru import logger
from sqlalchemy import Select, func, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from ...db_init import async_db
from ...db_tables import CareerProfiles, CareerProfileVersions
from ..encrypt import decrypt_text, encrypt_text
from .profile_domain import (
    SCHEMA_VERSION,
    CareerProfileV1,
    canonical_json,
    content_hash,
    load_profile,
)

KEY_VERSION = 1


def _now() -> datetime:
    # Naive UTC, matching the DateTime columns the rest of the schema uses.
    return datetime.now(UTC).replace(tzinfo=None)


def _encrypt_json(value: Any) -> bytes:
    return encrypt_text(json.dumps(value, separators=(",", ":")))


def _decrypt_json(token: bytes | None) -> Any:
    return None if token is None else json.loads(decrypt_text(token))


@dataclass(frozen=True)
class ProfileState:
    """What the profile page needs, decrypted."""

    wizard_state: dict | None
    draft: CareerProfileV1 | None
    draft_hash: str | None
    draft_updated_at: datetime | None
    active: CareerProfileV1 | None
    active_version_no: int | None
    active_hash: str | None


@dataclass(frozen=True)
class VersionSummary:
    version_no: int
    approved_at: datetime
    content_hash: str


class ApproveOutcome(StrEnum):
    APPROVED = "approved"
    UNCHANGED = "unchanged"  # the draft equals the active version
    STALE = "stale"  # the draft changed after the page was rendered
    NO_DRAFT = "no_draft"


async def _profile_row(session, user_id: str) -> CareerProfiles | None:
    result = await session.execute(
        Select(CareerProfiles).where(CareerProfiles.user_id == user_id)
    )
    return result.scalar_one_or_none()


async def _ensure_profile_row(session, user_id: str) -> CareerProfiles:
    # INSERT OR IGNORE then read: two tabs saving at once can't both create
    # one (user_id is unique) and neither errors.
    await session.execute(
        sqlite_insert(CareerProfiles)
        .values(pkid=str(uuid.uuid4()), user_id=user_id, key_version=KEY_VERSION)
        .on_conflict_do_nothing(index_elements=["user_id"])
    )
    return await _profile_row(session, user_id)


async def _latest_version(session, user_id: str) -> CareerProfileVersions | None:
    result = await session.execute(
        Select(CareerProfileVersions)
        .where(CareerProfileVersions.user_id == user_id)
        .order_by(CareerProfileVersions.version_no.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_state(user_id: str) -> ProfileState:
    async with async_db.get_db_session() as session:
        row = await _profile_row(session, user_id)
        latest = await _latest_version(session, user_id)
    draft = None
    if row is not None and row.encrypted_draft is not None:
        draft = load_profile(decrypt_text(row.encrypted_draft))
    active = None
    if latest is not None:
        active = load_profile(decrypt_text(latest.encrypted_profile_json))
    return ProfileState(
        wizard_state=_decrypt_json(row.encrypted_wizard_state) if row else None,
        draft=draft,
        draft_hash=content_hash(draft) if draft else None,
        draft_updated_at=row.draft_updated_at if row else None,
        active=active,
        active_version_no=latest.version_no if latest else None,
        active_hash=latest.content_hash if latest else None,
    )


async def list_versions(user_id: str) -> list[VersionSummary]:
    """Version metadata only; nothing is decrypted."""
    async with async_db.get_db_session() as session:
        result = await session.execute(
            Select(
                CareerProfileVersions.version_no,
                CareerProfileVersions.approved_at,
                CareerProfileVersions.content_hash,
            )
            .where(CareerProfileVersions.user_id == user_id)
            .order_by(CareerProfileVersions.version_no.desc())
        )
        return [VersionSummary(*row) for row in result.all()]


async def save_wizard_state(user_id: str, wizard_state: dict) -> None:
    async with async_db.get_db_session() as session:
        await _ensure_profile_row(session, user_id)
        await session.execute(
            update(CareerProfiles)
            .where(CareerProfiles.user_id == user_id)
            .values(
                encrypted_wizard_state=_encrypt_json(wizard_state),
                key_version=KEY_VERSION,
            )
        )
        await session.commit()


async def save_draft(user_id: str, profile: CareerProfileV1) -> None:
    """Stores a complete profile for approval and ends the wizard session."""
    async with async_db.get_db_session() as session:
        await _ensure_profile_row(session, user_id)
        await session.execute(
            update(CareerProfiles)
            .where(CareerProfiles.user_id == user_id)
            .values(
                encrypted_draft=encrypt_text(canonical_json(profile)),
                encrypted_wizard_state=None,
                draft_updated_at=_now(),
                key_version=KEY_VERSION,
            )
        )
        await session.commit()


async def discard_draft(user_id: str) -> None:
    """Drops the draft and any wizard progress. Approved versions stay."""
    async with async_db.get_db_session() as session:
        await session.execute(
            update(CareerProfiles)
            .where(CareerProfiles.user_id == user_id)
            .values(
                encrypted_draft=None, encrypted_wizard_state=None, draft_updated_at=None
            )
        )
        await session.commit()


async def approve_draft(
    user_id: str, expected_hash: str
) -> tuple[ApproveOutcome, int | None]:
    """
    Turns the draft into the next immutable version, in one transaction.

    expected_hash is the hash of the draft the user was looking at. If the
    draft has changed since (another tab saved), nothing is approved: the
    user approves only what they reviewed.
    """
    async with async_db.get_db_session() as session:
        row = await _profile_row(session, user_id)
        if row is None or row.encrypted_draft is None:
            return ApproveOutcome.NO_DRAFT, None
        draft = load_profile(decrypt_text(row.encrypted_draft))
        draft_hash = content_hash(draft)
        if draft_hash != expected_hash:
            return ApproveOutcome.STALE, None

        latest = await _latest_version(session, user_id)
        clear_draft = (
            update(CareerProfiles)
            .where(CareerProfiles.user_id == user_id)
            .values(encrypted_draft=None, draft_updated_at=None)
        )
        if latest is not None and latest.content_hash == draft_hash:
            await session.execute(clear_draft)
            await session.commit()
            return ApproveOutcome.UNCHANGED, latest.version_no

        next_no = (
            await session.execute(
                Select(func.coalesce(func.max(CareerProfileVersions.version_no), 0)).where(
                    CareerProfileVersions.user_id == user_id
                )
            )
        ).scalar_one() + 1
        session.add(
            CareerProfileVersions(
                pkid=str(uuid.uuid4()),
                user_id=user_id,
                profile_id=row.pkid,
                version_no=next_no,
                schema_version=SCHEMA_VERSION,
                encrypted_profile_json=encrypt_text(canonical_json(draft)),
                content_hash=draft_hash,
                approved_at=_now(),
                key_version=KEY_VERSION,
            )
        )
        await session.execute(clear_draft)
        try:
            await session.commit()
        except IntegrityError:
            # Two approvals raced for the same version_no. The other one won;
            # this user's draft is already that version or has moved on.
            await session.rollback()
            logger.warning("career profile approval lost a version_no race")
            return ApproveOutcome.STALE, None
        return ApproveOutcome.APPROVED, next_no


async def clear_wizard_state(user_id: str) -> None:
    """Forgets unfinished wizard steps; the draft and versions stay."""
    async with async_db.get_db_session() as session:
        await session.execute(
            update(CareerProfiles)
            .where(CareerProfiles.user_id == user_id)
            .values(encrypted_wizard_state=None)
        )
        await session.commit()
