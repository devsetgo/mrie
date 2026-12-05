# -*- coding: utf-8 -*-
"""
The one place career routes get their pydantic-schemaforms options.

Pass the same options to the render call and to validate()/validate_step(),
or a re-rendered form comes back in a different style (library docs,
"Troubleshooting"). CSP nonces aren't set here: SecurityHeadersMiddleware
opens csp_nonces() for the whole request.

The CSRF token is checked by `functions.csrf.require_csrf` on the POST route,
before validate(). The library only renders the hidden field.

Author:
    Mike Ryan
    MIT Licensed
"""

from typing import Any

from fastapi import Request

from ..csrf import CSRF_FIELD_NAME, issue_csrf_token


def form_options(request: Request, submit_url: str, **extra: Any) -> dict[str, Any]:
    """Render/validate options for a career form posting to submit_url."""
    options: dict[str, Any] = {
        "submit_url": submit_url,
        # MDB's CSS is a Bootstrap superset and base_app.html already loads
        # it and Bootstrap's JS, so the library adds no framework assets.
        "framework": "bootstrap",
        "include_framework_assets": False,
        # Its default writes <!-- --> markers, and HTML comments ship to
        # every visitor (CLAUDE.md).
        "include_html_markers": False,
        # Career drafts are stored encrypted server-side, never in the browser.
        "autosave": False,
        "csrf_mode": "required-provider",
        "csrf_token_provider": issue_csrf_token(request),
        "csrf_field_name": CSRF_FIELD_NAME,
    }
    options.update(extra)
    return options
