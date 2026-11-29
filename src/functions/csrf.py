# -*- coding: utf-8 -*-
"""
CSRF tokens for state-changing forms (synchronizer-token pattern).

One random token per session, kept in the signed session cookie and sent
back by every form as a hidden `csrf_token` field (pydantic-schemaforms
renders it with `csrf_mode="required-provider"`) or by fetch()/htmx as the
`X-CSRF-Token` header. It's one per session rather than one per render,
which would make the last-rendered tab the only one that can submit.

SameSite already blocks most cross-site POSTs. The token also covers a
`SameSite=None` deployment or a browser that ignores the attribute.

Author:
    Mike Ryan
    MIT Licensed
"""

import hmac
import secrets

from fastapi import HTTPException, Request

CSRF_SESSION_KEY = "csrf_token"
CSRF_FIELD_NAME = "csrf_token"
CSRF_HEADER_NAME = "x-csrf-token"


def issue_csrf_token(request: Request) -> str:
    """Returns the session's CSRF token, creating it on first use."""
    token = request.session.get(CSRF_SESSION_KEY)
    if not isinstance(token, str) or not token:
        token = secrets.token_urlsafe(32)
        request.session[CSRF_SESSION_KEY] = token
    return token


def csrf_token_is_valid(request: Request, submitted: object) -> bool:
    """Constant-time check of a submitted token against the session's."""
    expected = request.session.get(CSRF_SESSION_KEY)
    if not isinstance(expected, str) or not expected:
        return False
    if not isinstance(submitted, str) or not submitted:
        return False
    return hmac.compare_digest(expected, submitted)


async def require_csrf(request: Request) -> None:
    """
    FastAPI dependency for POST routes: 403 unless the request carries the
    session's token in the X-CSRF-Token header or the csrf_token form field.

    Starlette caches the parsed form on the request, so the route can still
    call `await request.form()` afterwards.
    """
    submitted = request.headers.get(CSRF_HEADER_NAME)
    if not submitted:
        content_type = request.headers.get("content-type", "")
        if content_type.startswith(
            ("application/x-www-form-urlencoded", "multipart/form-data")
        ):
            form = await request.form()
            submitted = form.get(CSRF_FIELD_NAME)
    if not csrf_token_is_valid(request, submitted):
        raise HTTPException(
            status_code=403, detail="Invalid or expired form. Reload the page."
        )
