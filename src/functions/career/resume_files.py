# -*- coding: utf-8 -*-
"""
Checks and names for résumé uploads, without any database access.

The format comes from the file's own signature (resume_text.read_resume),
never the browser's content type or extension alone, and the MIME type sent
on download is the one detected here. The stored filename is generated from
the uploaded one: path parts removed, ASCII only, the detected extension
forced, so it's safe in a Content-Disposition header and never used as a
path.

Author:
    Mike Ryan
    MIT Licensed
"""

import hashlib
import re
import unicodedata
from dataclasses import dataclass

from ..resume_text import (
    MAX_RESUME_CHARS,
    ExtractedResume,
    ResumeReadError,
    read_resume,
)

MAX_RESUME_BYTES = 5 * 1024 * 1024  # same limit as About uploads
# Refuse a request whose declared body is far over the limit before
# Starlette parses (and spools to a temp file) the upload.
MAX_REQUEST_BYTES = MAX_RESUME_BYTES + 256 * 1024
MAX_PASTED_CHARS = MAX_RESUME_CHARS

MIME_BY_KIND = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text": "text/plain; charset=utf-8",
}
EXTENSION_BY_KIND = {"pdf": ".pdf", "docx": ".docx", "text": ".txt"}
ACCEPT = ".pdf,.docx,.txt,.md"


@dataclass(frozen=True)
class CheckedResume:
    """An upload or paste that passed every check, ready to store."""

    file_bytes: bytes | None  # None for pasted text
    extracted: ExtractedResume
    safe_filename: str
    mime_type: str
    size_bytes: int
    sha256: str


def safe_filename(original: str | None, kind: str) -> str:
    """'C:\\\\Users\\\\x\\\\Jöb Résumé (v2).PDF' -> 'Job-Resume-v2.pdf'."""
    name = re.split(r"[\\\\/]", original or "")[-1]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    ascii_stem = (
        unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode("ascii")
    )
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", ascii_stem).strip("-._")[:80]
    return f"{cleaned or 'resume'}{EXTENSION_BY_KIND[kind]}"


def check_upload(filename: str | None, data: bytes) -> CheckedResume:
    """Raises resume_text.ResumeReadError (a user-safe message) if unusable."""
    if len(data) > MAX_RESUME_BYTES:
        raise ResumeReadError("That file is over 5 MB.")
    extracted = read_resume(filename or "", data)
    return CheckedResume(
        file_bytes=data,
        extracted=extracted,
        safe_filename=safe_filename(filename, extracted.kind),
        mime_type=MIME_BY_KIND[extracted.kind],
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def check_pasted(text: str, label: str) -> CheckedResume:
    """Pasted text is kept as the text itself; it downloads as a .txt."""
    data = text.encode("utf-8")
    extracted = read_resume("pasted.txt", data)
    return CheckedResume(
        file_bytes=None,
        extracted=extracted,
        safe_filename=safe_filename(label, "text"),
        mime_type=MIME_BY_KIND["text"],
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )
