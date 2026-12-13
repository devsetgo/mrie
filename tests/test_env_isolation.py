# -*- coding: utf-8 -*-
"""tests/env_isolation.py: the developer's shell can't change test results."""

import os

from src.settings import Settings
from tests.env_isolation import SETTINGS_FILE, settings_env_names, strip_app_settings


def test_names_cover_every_settings_field_and_alias():
    names = settings_env_names(SETTINGS_FILE.read_text(encoding="utf-8"))
    assert set(Settings.model_fields) <= names
    # AliasChoices strings count too: the old name still sets the field.
    assert {"career_model_prices", "mailgun_sandbox_domain"} <= names


def test_strip_removes_app_settings_in_any_case_and_keeps_the_rest():
    environ = {
        "CAREER_ENABLED": "True",
        "csp_enforce": "True",
        "CAREER_MODEL_PRICES": "{}",
        "PATH": "/usr/bin",
        "HOME": "/home/someone",
    }
    removed = strip_app_settings(environ)
    assert sorted(removed) == ["CAREER_ENABLED", "CAREER_MODEL_PRICES", "csp_enforce"]
    assert environ == {"PATH": "/usr/bin", "HOME": "/home/someone"}


def test_session_runs_with_defaults_not_the_shell():
    # conftest stripped the shell before src.settings was imported.
    from src.settings import settings

    assert settings.career_enabled is False
    assert settings.csp_enforce is False
    assert os.environ["SECRETS_DIR"].startswith("/nonexistent")
