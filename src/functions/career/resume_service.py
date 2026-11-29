# -*- coding: utf-8 -*-
"""
Résumé library storage.

Every function takes the user_id from the route's ModuleUser and filters on
it, and every lookup by ID is `pkid AND user_id`: another user's résumé is
"not found", the same as a missing one (E0_ASSESSMENT.md section 7).

Content never changes after upload. The lifecycle is:
uploaded -> approved -> (default) -> retired. Only a never-approved résumé
can be deleted; an approved one may be referenced by an application.

Author:
    Mike Ryan
    MIT Licensed
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import Select, delete, update
from sqlalchemy.exc import IntegrityError

from ...db_init import async_db
from ...db_tables import CareerResumes
from ..encrypt import decrypt_bytes, decrypt_text, encrypt_bytes, encrypt_text
from .resume_files import CheckedResume

KEY_VERSION = 1


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@dataclass(frozen=True)
class ResumeSummary:
    """List view: metadata only, nothing decrypted."""

    pkid: str
    version_label: str
    mime_type: str
    size_bytes: int
    has_file: bool
    text_truncated: bool
    uploaded_at: datetime | None
    approved_at: datetime | None
    retired_at: datetime | None
    is_default: bool

    @property
    def status(self) -> str:
        if self.retired_at:
            return "retired"
        if self.is_default:
            return "default"
        return "approved" if self.approved_at else "not approved"


@dataclass(frozen=True)
class ResumeDetail(ResumeSummary):
    extracted_text: str = ""
    safe_filename: str = ""


class ResumeAction(StrEnum):
    DONE = "done"
    NOT_FOUND = "not_found"
    NOT_ALLOWED = "not_allowed"  # e.g. retire an unapproved one


_SUMMARY_COLUMNS = (
    CareerResumes.pkid,
    CareerResumes.version_label,
    CareerResumes.mime_type,
    CareerResumes.size_bytes,
    CareerResumes.encrypted_file_bytes.is_not(None),
    CareerResumes.text_truncated,
    CareerResumes.date_created,
    CareerResumes.approved_at,
    CareerResumes.retired_at,
    CareerResumes.is_default,
)


def _owned(user_id: str, pkid: str):
    return (CareerResumes.user_id == user_id) & (CareerResumes.pkid == pkid)


async def list_resumes(user_id: str) -> list[ResumeSummary]:
    async with async_db.get_db_session() as session:
        result = await session.execute(
            Select(*_SUMMARY_COLUMNS)
            .where(CareerResumes.user_id == user_id)
            .order_by(CareerResumes.date_created.desc())
        )
        return [ResumeSummary(*row) for row in result.all()]


async def _get_row(session, user_id: str, pkid: str) -> CareerResumes | None:
    result = await session.execute(Select(CareerResumes).where(_owned(user_id, pkid)))
    return result.scalar_one_or_none()


async def get_resume(user_id: str, pkid: str) -> ResumeDetail | None:
    async with async_db.get_db_session() as session:
        row = await _get_row(session, user_id, pkid)
    if row is None:
        return None
    return ResumeDetail(
        pkid=row.pkid,
        version_label=row.version_label,
        mime_type=row.mime_type,
        size_bytes=row.size_bytes,
        has_file=row.encrypted_file_bytes is not None,
        text_truncated=row.text_truncated,
        uploaded_at=row.date_created,
        approved_at=row.approved_at,
        retired_at=row.retired_at,
        is_default=row.is_default,
        extracted_text=decrypt_text(row.encrypted_extracted_text),
        safe_filename=row.safe_filename,
    )


async def get_download(user_id: str, pkid: str) -> tuple[bytes, str, str] | None:
    """(bytes, filename, MIME type): the original file, or the pasted text."""
    async with async_db.get_db_session() as session:
        row = await _get_row(session, user_id, pkid)
    if row is None:
        return None
    if row.encrypted_file_bytes is not None:
        data = decrypt_bytes(row.encrypted_file_bytes)
    else:
        data = decrypt_text(row.encrypted_extracted_text).encode("utf-8")
    return data, row.safe_filename, row.mime_type


async def find_duplicate(user_id: str, sha256: str) -> str | None:
    """The label of a résumé in use (not retired) with the same content."""
    async with async_db.get_db_session() as session:
        result = await session.execute(
            Select(CareerResumes.version_label).where(
                CareerResumes.user_id == user_id,
                CareerResumes.sha256 == sha256,
                CareerResumes.retired_at.is_(None),
            )
        )
        return result.scalars().first()


async def add_resume(user_id: str, label: str, checked: CheckedResume) -> str:
    pkid = str(uuid.uuid4())
    async with async_db.get_db_session() as session:
        session.add(
            CareerResumes(
                pkid=pkid,
                user_id=user_id,
                version_label=label,
                encrypted_file_bytes=encrypt_bytes(checked.file_bytes)
                if checked.file_bytes is not None
                else None,
                encrypted_extracted_text=encrypt_text(checked.extracted.text),
                text_truncated=checked.extracted.truncated,
                safe_filename=checked.safe_filename,
                mime_type=checked.mime_type,
                size_bytes=checked.size_bytes,
                sha256=checked.sha256,
                is_default=False,
                key_version=KEY_VERSION,
            )
        )
        await session.commit()
    return pkid


async def _has_default(session, user_id: str) -> bool:
    result = await session.execute(
        Select(CareerResumes.pkid).where(
            CareerResumes.user_id == user_id, CareerResumes.is_default.is_(True)
        )
    )
    return result.first() is not None


async def approve(user_id: str, pkid: str) -> ResumeAction:
    """Approves it; the first approved résumé also becomes the default."""
    async with async_db.get_db_session() as session:
        row = await _get_row(session, user_id, pkid)
        if row is None:
            return ResumeAction.NOT_FOUND
        if row.retired_at is not None:
            return ResumeAction.NOT_ALLOWED
        if row.approved_at is None:
            row.approved_at = _now()
        if not await _has_default(session, user_id):
            row.is_default = True
        await session.commit()
    return ResumeAction.DONE


async def set_default(user_id: str, pkid: str) -> ResumeAction:
    async with async_db.get_db_session() as session:
        row = await _get_row(session, user_id, pkid)
        if row is None:
            return ResumeAction.NOT_FOUND
        if row.approved_at is None or row.retired_at is not None:
            return ResumeAction.NOT_ALLOWED
        # Clear the old default first, flushed before setting the new one,
        # so the one-default unique index never sees two at once.
        await session.execute(
            update(CareerResumes)
            .where(CareerResumes.user_id == user_id, CareerResumes.pkid != pkid)
            .values(is_default=False)
        )
        await session.flush()
        row.is_default = True
        try:
            await session.commit()
        except IntegrityError:
            # Another request set a different default at the same moment.
            await session.rollback()
            return ResumeAction.NOT_ALLOWED
    return ResumeAction.DONE


async def retire(user_id: str, pkid: str) -> ResumeAction:
    """Takes an approved résumé out of use. It stays for past applications."""
    async with async_db.get_db_session() as session:
        row = await _get_row(session, user_id, pkid)
        if row is None:
            return ResumeAction.NOT_FOUND
        if row.approved_at is None or row.retired_at is not None:
            return ResumeAction.NOT_ALLOWED
        row.retired_at = _now()
        row.is_default = False
        await session.commit()
    return ResumeAction.DONE


async def delete_unapproved(user_id: str, pkid: str) -> ResumeAction:
    """Deletes a résumé that was never approved. Approved ones are retired."""
    async with async_db.get_db_session() as session:
        row = await _get_row(session, user_id, pkid)
        if row is None:
            return ResumeAction.NOT_FOUND
        if row.approved_at is not None:
            return ResumeAction.NOT_ALLOWED
        await session.execute(delete(CareerResumes).where(_owned(user_id, pkid)))
        await session.commit()
    return ResumeAction.DONE
