# -*- coding: utf-8 -*-
"""
Shared test helpers for more than one user.

`dev-login` (the `logged_in_client` fixture) can only log in as the admin.
Per-user isolation tests (docs/career/E0_ASSESSMENT.md section 7, I9) also
need ordinary users, so `create_user` inserts one and `login_as` signs a
session cookie for any user ID, the same way SessionMiddleware does.
"""

import json
import uuid
from base64 import b64encode
from datetime import datetime, timedelta

import itsdangerous
from sqlalchemy import insert

from src.db_tables import Users
from src.resources import db_ops
from src.settings import settings


def create_user(client, *, roles: dict | None = None, is_admin: bool = False) -> str:
    """Inserts an active user through the app's event loop and returns its pkid."""
    pkid = str(uuid.uuid4())
    client.portal.call(
        db_ops.execute_one,
        insert(Users).values(
            pkid=pkid,
            user_name=f"test-{pkid[:8]}",
            my_timezone="UTC",
            is_active=True,
            is_admin=is_admin,
            roles=roles or {},
        ),
    )
    return pkid


def login_as(
    client, user_id: str, *, is_admin: bool = False, roles: dict | None = None
) -> None:
    """Replaces the client's session cookie with a valid one for user_id."""
    session = {
        "user_identifier": user_id,
        "roles": roles or {},
        "is_admin": is_admin,
        "timezone": "UTC",
        "exp": (datetime.now() + timedelta(seconds=settings.max_age)).timestamp(),
    }
    signer = itsdangerous.TimestampSigner(
        str(settings.session_secret_key.get_secret_value())
    )
    data = signer.sign(b64encode(json.dumps(session).encode("utf-8")))
    # Clear first: setting the cookie on a client that already has one (from
    # dev-login) adds a second "session" cookie, and the server keeps reading
    # the old identity.
    client.cookies.clear()
    client.cookies.set("session", data.decode("utf-8"))
