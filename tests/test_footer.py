# -*- coding: utf-8 -*-
from datetime import datetime

from src.resources import display_version
from src.settings import settings


def test_display_version_uses_image_tag_form():
    assert display_version("2026.12.4.6") == "2026.12.04-006"
    assert display_version("2026.1.15.123") == "2026.01.15-123"


def test_display_version_leaves_unexpected_values_alone():
    assert display_version("dev") == "dev"
    assert display_version("1.2.3") == "1.2.3"


def test_public_footer_shows_year_and_version(client):
    response = client.get("/")
    assert f"1995 - {datetime.now().year}" in response.text
    assert f"v{display_version(settings.version)}" in response.text


def test_app_footer_shows_year_and_version(logged_in_client):
    response = logged_in_client.get("/notes")
    assert response.status_code == 200
    assert f"1995-{datetime.now().year}" in response.text
    assert f"v{display_version(settings.version)}" in response.text
