# -*- coding: utf-8 -*-
"""Canonical JSON and content hashes for versioned career documents."""

import hashlib
import json

from pydantic import BaseModel


def canonical_json(document: BaseModel) -> str:
    """Stable JSON: the same document always gives the same bytes and hash."""
    return json.dumps(
        document.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def content_hash(document: BaseModel) -> str:
    return hashlib.sha256(canonical_json(document).encode("utf-8")).hexdigest()


def split_tags(value: str | None) -> tuple[str, ...]:
    """'a, b,,a' -> ('a', 'b'): trimmed, blanks dropped, first spelling kept."""
    seen: dict[str, str] = {}
    for part in (value or "").split(","):
        tag = part.strip()
        if tag and tag.casefold() not in seen:
            seen[tag.casefold()] = tag
    return tuple(seen.values())


def join_tags(values) -> str:
    """The inverse of split_tags, for a tags input's single string."""
    return ", ".join(values)
