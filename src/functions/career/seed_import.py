# -*- coding: utf-8 -*-
"""
Reads a career seed file (`schema_version: "draft-1.0"`, YAML or JSON; see
docs/career/SAMPLE_CAREER_PROFILE_SEED.yaml). The profile and the search
policy each import their own section of it.

The text is user input: yaml.safe_load (no Python objects) and a size cap.
Each importer then validates its section through its own form model, which
bounds every list and string before anything is stored.

Author:
    Mike Ryan
    MIT Licensed
"""

from pydantic import ValidationError

import yaml

MAX_IMPORT_CHARS = 256 * 1024
SUPPORTED_SCHEMA = "draft-1.0"


class SeedImportError(ValueError):
    """A message safe to show the user."""


def load_seed(text: str, section: str) -> tuple[dict, dict]:
    """Returns (the whole document, its `section` mapping)."""
    if len(text) > MAX_IMPORT_CHARS:
        raise SeedImportError("The file is too large (256 KB at most).")
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        raise SeedImportError("That isn't valid YAML or JSON.") from None
    if not isinstance(document, dict):
        raise SeedImportError("Expected a YAML mapping at the top level.")
    if document.get("schema_version") != SUPPORTED_SCHEMA:
        raise SeedImportError(f'Expected schema_version "{SUPPORTED_SCHEMA}".')
    part = document.get(section)
    if not isinstance(part, dict):
        raise SeedImportError(f"The file has no {section} section.")
    return document, part


def describe_errors(error: ValidationError) -> str:
    """A short, user-facing summary of the first few validation errors."""
    parts = []
    for item in error.errors()[:5]:
        where = ".".join(str(p) for p in item["loc"])
        parts.append(f"{where}: {item['msg']}")
    more = len(error.errors()) - 5
    if more > 0:
        parts.append(f"and {more} more")
    return "Some values don't fit: " + "; ".join(parts)


def text_or_none(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def int_or_none(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip().replace(",", "")
    return int(text) if text.isdigit() else None


def tags(values) -> str:
    """A YAML list as a tags input's comma-joined string."""
    if not isinstance(values, list):
        return ""
    return ", ".join(str(v).strip() for v in values if text_or_none(v))
