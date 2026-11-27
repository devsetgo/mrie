# -*- coding: utf-8 -*-
"""
Storage for a career document that is edited as a draft and approved into
immutable versions: the profile and the search policy.

Each kind has two tables with the same shape: one draft row per user
(encrypted wizard state between steps, encrypted complete draft) and the
approved versions (`unique(user_id, version_no)`, content hash). The active
version is the highest version_no.

Every method takes the user_id from the route's ModuleUser and filters on
it. Nothing here reads a row by pkid alone (E0_ASSESSMENT.md section 7).

Uses its own AsyncSession rather than db_ops: db_ops commits each
statement separately and returns errors as dicts, and approval has to read
the draft, insert the version and clear the draft in one transaction.

Author:
    Mike Ryan
    MIT Licensed
"""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Generic, TypeVar

from loguru import logger
from pydantic import BaseModel
from sqlalchemy import Select, func, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from ...db_init import async_db
from ..encrypt import decrypt_text, encrypt_text
from .documents import canonical_json, content_hash

KEY_VERSION = 1
Doc = TypeVar("Doc", bound=BaseModel)


def _now() -> datetime:
    # Naive UTC, matching the DateTime columns the rest of the schema uses.
    return datetime.now(UTC).replace(tzinfo=None)


def _encrypt_json(value: Any) -> bytes:
    return encrypt_text(json.dumps(value, separators=(",", ":")))


def _decrypt_json(token: bytes | None) -> Any:
    return None if token is None else json.loads(decrypt_text(token))


@dataclass(frozen=True)
class DocumentState(Generic[Doc]):
    """What a document page needs, decrypted."""

    wizard_state: dict | None
    draft: Doc | None
    draft_hash: str | None
    draft_updated_at: datetime | None
    active: Doc | None
    active_version_no: int | None
    active_hash: str | None

    @property
    def editing(self) -> bool:
        return self.draft is not None or self.wizard_state is not None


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


class VersionedStore(Generic[Doc]):
    def __init__(
        self,
        draft_table,
        version_table,
        *,
        json_column: str,
        parent_column: str,
        load: Callable[[str], Doc],
        schema_version: str,
    ):
        self.draft_table = draft_table
        self.version_table = version_table
        self.json_column = json_column  # encrypted document column on versions
        self.parent_column = parent_column  # versions -> draft row FK
        self.load = load
        self.schema_version = schema_version

    async def _draft_row(self, session, user_id: str):
        result = await session.execute(
            Select(self.draft_table).where(self.draft_table.user_id == user_id)
        )
        return result.scalar_one_or_none()

    async def _ensure_draft_row(self, session, user_id: str):
        # INSERT OR IGNORE then read: two tabs saving at once can't both
        # create one (user_id is unique) and neither errors.
        await session.execute(
            sqlite_insert(self.draft_table)
            .values(pkid=str(uuid.uuid4()), user_id=user_id, key_version=KEY_VERSION)
            .on_conflict_do_nothing(index_elements=["user_id"])
        )
        return await self._draft_row(session, user_id)

    async def _latest_version(self, session, user_id: str):
        table = self.version_table
        result = await session.execute(
            Select(table)
            .where(table.user_id == user_id)
            .order_by(table.version_no.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    def _update(self, user_id: str):
        return update(self.draft_table).where(self.draft_table.user_id == user_id)

    async def get_state(self, user_id: str) -> DocumentState[Doc]:
        async with async_db.get_db_session() as session:
            row = await self._draft_row(session, user_id)
            latest = await self._latest_version(session, user_id)
        draft = None
        if row is not None and row.encrypted_draft is not None:
            draft = self.load(decrypt_text(row.encrypted_draft))
        active = None
        if latest is not None:
            active = self.load(decrypt_text(getattr(latest, self.json_column)))
        return DocumentState(
            wizard_state=_decrypt_json(row.encrypted_wizard_state) if row else None,
            draft=draft,
            draft_hash=content_hash(draft) if draft else None,
            draft_updated_at=row.draft_updated_at if row else None,
            active=active,
            active_version_no=latest.version_no if latest else None,
            active_hash=latest.content_hash if latest else None,
        )

    async def active_version(self, user_id: str) -> tuple[str, Doc] | None:
        """(version row pkid, document) of the approved version in use, if any."""
        async with async_db.get_db_session() as session:
            latest = await self._latest_version(session, user_id)
        if latest is None:
            return None
        return latest.pkid, self.load(decrypt_text(getattr(latest, self.json_column)))

    async def version_by_id(self, user_id: str, pkid: str) -> Doc | None:
        """A specific approved version (an assessment's input), this user's only."""
        table = self.version_table
        async with async_db.get_db_session() as session:
            result = await session.execute(
                Select(table).where(table.user_id == user_id, table.pkid == pkid)
            )
            row = result.scalar_one_or_none()
        return (
            None
            if row is None
            else self.load(decrypt_text(getattr(row, self.json_column)))
        )

    async def list_versions(self, user_id: str) -> list[VersionSummary]:
        """Version metadata only; nothing is decrypted."""
        table = self.version_table
        async with async_db.get_db_session() as session:
            result = await session.execute(
                Select(table.version_no, table.approved_at, table.content_hash)
                .where(table.user_id == user_id)
                .order_by(table.version_no.desc())
            )
            return [VersionSummary(*row) for row in result.all()]

    async def save_wizard_state(self, user_id: str, wizard_state: dict) -> None:
        async with async_db.get_db_session() as session:
            await self._ensure_draft_row(session, user_id)
            await session.execute(
                self._update(user_id).values(
                    encrypted_wizard_state=_encrypt_json(wizard_state),
                    key_version=KEY_VERSION,
                )
            )
            await session.commit()

    async def clear_wizard_state(self, user_id: str) -> None:
        """Forgets unfinished wizard steps; the draft and versions stay."""
        async with async_db.get_db_session() as session:
            await session.execute(
                self._update(user_id).values(encrypted_wizard_state=None)
            )
            await session.commit()

    async def save_draft(self, user_id: str, document: Doc) -> None:
        """Stores a complete document for approval and ends the wizard session."""
        async with async_db.get_db_session() as session:
            await self._ensure_draft_row(session, user_id)
            await session.execute(
                self._update(user_id).values(
                    encrypted_draft=encrypt_text(canonical_json(document)),
                    encrypted_wizard_state=None,
                    draft_updated_at=_now(),
                    key_version=KEY_VERSION,
                )
            )
            await session.commit()

    async def discard_draft(self, user_id: str) -> None:
        """Drops the draft and any wizard progress. Approved versions stay."""
        async with async_db.get_db_session() as session:
            await session.execute(
                self._update(user_id).values(
                    encrypted_draft=None,
                    encrypted_wizard_state=None,
                    draft_updated_at=None,
                )
            )
            await session.commit()

    async def approve_draft(
        self, user_id: str, expected_hash: str
    ) -> tuple[ApproveOutcome, int | None]:
        """
        Turns the draft into the next immutable version, in one transaction.

        expected_hash is the hash of the draft the user was looking at. If the
        draft has changed since (another tab saved), nothing is approved: the
        user approves only what they reviewed.
        """
        table = self.version_table
        async with async_db.get_db_session() as session:
            row = await self._draft_row(session, user_id)
            if row is None or row.encrypted_draft is None:
                return ApproveOutcome.NO_DRAFT, None
            draft = self.load(decrypt_text(row.encrypted_draft))
            draft_hash = content_hash(draft)
            if draft_hash != expected_hash:
                return ApproveOutcome.STALE, None

            latest = await self._latest_version(session, user_id)
            clear_draft = self._update(user_id).values(
                encrypted_draft=None, draft_updated_at=None
            )
            if latest is not None and latest.content_hash == draft_hash:
                await session.execute(clear_draft)
                await session.commit()
                return ApproveOutcome.UNCHANGED, latest.version_no

            next_no = (
                await session.execute(
                    Select(func.coalesce(func.max(table.version_no), 0)).where(
                        table.user_id == user_id
                    )
                )
            ).scalar_one() + 1
            session.add(
                table(
                    pkid=str(uuid.uuid4()),
                    user_id=user_id,
                    version_no=next_no,
                    schema_version=self.schema_version,
                    content_hash=draft_hash,
                    approved_at=_now(),
                    key_version=KEY_VERSION,
                    **{
                        self.parent_column: row.pkid,
                        self.json_column: encrypt_text(canonical_json(draft)),
                    },
                )
            )
            await session.execute(clear_draft)
            try:
                await session.commit()
            except IntegrityError:
                # Two approvals raced for the same version_no. The other one
                # won; this user's draft is already that version or has moved on.
                await session.rollback()
                logger.warning(f"{table.__tablename__} approval lost a version_no race")
                return ApproveOutcome.STALE, None
            return ApproveOutcome.APPROVED, next_no
