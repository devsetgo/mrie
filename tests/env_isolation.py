# -*- coding: utf-8 -*-
"""
Keeps the developer's shell out of the test run.

pydantic-settings gives real environment variables priority over everything
else, and VS Code's python.terminal.useEnvFile (or a shell profile that
sources .env) exports .env into the terminal. Then CAREER_ENABLED,
CSP_ENFORCE, SMTP settings and the rest reach the suite even with
MRIE_ENV_FILE="", and ~30 tests fail locally while CI passes.

conftest.py calls strip_app_settings() before anything imports src.settings
(importing it builds the settings object), so the field names are read from
the source with ast instead of importing the class.
"""

import ast
import os
from pathlib import Path
from typing import MutableMapping

SETTINGS_FILE = Path(__file__).resolve().parent.parent / "src" / "settings.py"


def settings_env_names(source: str) -> set[str]:
    """
    Lower-case names of every Settings field and every alias string in its
    AliasChoices(...) calls (e.g. career_model_prices, mailgun_sandbox_domain).
    """
    tree = ast.parse(source)
    cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "Settings"
    )
    names: set[str] = set()
    for node in cls.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id.lower())
    for node in ast.walk(cls):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", None) == "AliasChoices"
        ):
            names.update(
                arg.value.lower()
                for arg in node.args
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            )
    return names


def strip_app_settings(environ: MutableMapping[str, str] = os.environ) -> list[str]:
    """
    Removes every variable that would set an app setting (matched without
    case, as pydantic-settings matches them). Returns the removed names.
    """
    names = settings_env_names(SETTINGS_FILE.read_text(encoding="utf-8"))
    removed = [key for key in environ if key.lower() in names]
    for key in removed:
        del environ[key]
    return removed
