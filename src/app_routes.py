# -*- coding: utf-8 -*-
import json
import time
from typing import Any, Dict, NoReturn

from dsg_lib.fastapi_functions import http_codes, system_health_endpoints
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from loguru import logger
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.endpoints import about, career, notes, users, web_links
from src.functions.security_headers import (
    CSP_REPORT_MAX_BYTES,
    CSP_REPORT_PATH,
    summarize_csp_reports,
)
from src.resources import templates
from src.settings import settings


async def csp_report(request: Request) -> Response:
    """
    Logs Content-Security-Policy violation reports the browser sends
    (see src/functions/security_headers.py). Public, because the
    logged-out pages report too. Always 204: the browser never reads the
    reply, and an error here would only make it retry.
    """
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > CSP_REPORT_MAX_BYTES:
            logger.warning("CSP report over size limit, ignored")
            return Response(status_code=204)
    try:
        payload = json.loads(body or b"null")
    except ValueError:
        return Response(status_code=204)
    for report in summarize_csp_reports(payload):
        # !r quotes the values, so a newline in attacker-supplied text
        # can't forge a separate log line.
        logger.warning(
            "CSP violation: directive={directive!r} blocked={blocked!r} "
            "page={page!r} source={source!r} line={line!r}",
            **report,
        )
    return Response(status_code=204)


def create_routes(app: FastAPI) -> NoReturn:
    logger.info("creating routes")
    app.mount("/statics", StaticFiles(directory="static"), name="statics")

    app.include_router(
        users.router, prefix="/users", tags=["users"], include_in_schema=False
    )
    app.include_router(
        notes.router, prefix="/notes", tags=["notes"], include_in_schema=False
    )
    app.include_router(
        web_links.router, prefix="/weblinks", tags=["weblinks"], include_in_schema=False
    )
    app.include_router(
        about.router, prefix="/about", tags=["about"], include_in_schema=False
    )
    # Always mounted: require_module("career") answers 404 while
    # CAREER_ENABLED is off, so tests can switch it on without a new app.
    app.include_router(
        career.router, prefix="/career", tags=["career"], include_in_schema=False
    )

    t0 = time.time()
    site_error_routing_codes: list = [
        400,
        401,
        402,
        403,
        404,
        405,
        406,
        407,
        408,
        409,
        410,
        411,
        412,
        413,
        414,
        415,
        416,
        417,
        418,
        421,
        422,
        423,
        424,
        425,
        426,
        428,
        429,
        431,
        451,
        500,
        501,
        502,
        503,
        504,
        505,
        506,
        507,
        508,
        510,
        511,
    ]
    # Generate a dictionary of all HTTP codes
    ALL_HTTP_CODES: Dict[int, Dict[str, Any]] = http_codes.generate_code_dict(
        site_error_routing_codes
    )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ) -> Response:
        """
        Handles HTTP exceptions by redirecting to an error page for browser page
        navigations, or returning a plain JSON body for API/fetch calls (e.g. the
        WebAuthn endpoints in src/endpoints/users.py) - those callers check
        `response.ok`/`response.status`, and `fetch()` follows redirects
        transparently, which would otherwise turn a failed API call into a
        false-positive 200 with an HTML body.

        A 401 during a page navigation (check_login rejecting a missing,
        expired, or dangling session - e.g. the session's user_identifier no
        longer exists after the in-memory dev DB reset on restart) is a
        special case: landing on a bare "401 Unauthorized" page with no way
        forward is a dead end. Clear the broken session and send the browser
        to the login page instead, so the fix is just "log back in."

        Args:
            request (Request): The request that caused the exception.
            exc (StarletteHTTPException): The exception that was raised.

        Returns:
            Response: A JSON error body for API calls, a redirect to the login
                page for a 401 page navigation, or a redirect to the HTML
                error page for everything else.
        """
        # Log the error
        logger.error(f"{exc.status_code} error: {exc}")

        accept_header = request.headers.get("accept", "")
        wants_json = "application/json" in accept_header
        is_htmx_request = request.headers.get("hx-request", "").lower() == "true"
        logger.debug(
            f"http_exception_handler: path={request.url.path!r} "
            f"accept={accept_header!r} wants_json={wants_json} "
            f"is_htmx_request={is_htmx_request}"
        )

        if wants_json:
            return JSONResponse(
                status_code=exc.status_code, content={"detail": exc.detail}
            )

        if exc.status_code == 401:
            request.session.clear()
            if is_htmx_request:
                # A raw 303 here would have htmx swap the entire login page's
                # HTML into whatever small hx-target issued the request.
                # HX-Redirect instead tells htmx to do a full browser
                # navigation (window.location), like a top-level page load.
                return Response(
                    status_code=200, headers={"HX-Redirect": "/users/login"}
                )
            return RedirectResponse(url="/users/login", status_code=303)

        # Get the status code of the exception
        error_code = exc.status_code

        # If the status code is not in the dictionary of all HTTP codes, default to 500
        if error_code not in ALL_HTTP_CODES:
            error_code = 500  # default to Internal Server Error

        # Redirect to the error page for the status code. status_code=303 forces
        # the browser to GET the error page regardless of the original request's
        # method - the default 307 would instead resubmit e.g. a failed POST,
        # which /error/{code} (GET-only) would reject with 405, which would
        # redirect back here again via 307, looping forever
        # (net::ERR_TOO_MANY_REDIRECTS).
        return RedirectResponse(url=f"/error/{error_code}", status_code=303)

    @app.get("/error/{error_code}", include_in_schema=False)
    async def error_page(request: Request, error_code: int) -> Dict[str, Any]:
        """
        Returns an error page for the specified error code.

        Args:
            request (Request): The request that caused the error.
            error_code (int): The error code.

        Returns:
            Dict[str, Any]: A dictionary that represents the context of the error page.
        """
        # A hand-typed or stale URL like /error/999 isn't a real error code -
        # show "not found" rather than crashing with a KeyError (a 500).
        if error_code not in ALL_HTTP_CODES:
            error_code = 404

        # Create the context for the error page
        context = {
            "request": request,
            "error_code": error_code,
            "description": ALL_HTTP_CODES[error_code]["description"],
            "extended_description": ALL_HTTP_CODES[error_code]["extended_description"],
            "link": ALL_HTTP_CODES[error_code]["link"],
        }

        # Return a template response with the error page and the context
        return templates.TemplateResponse(
            request=request, name="error/error-page.html", context=context
        )

    app.add_api_route(
        CSP_REPORT_PATH,
        csp_report,
        methods=["POST"],
        include_in_schema=False,
        status_code=204,
    )

    # This should always be the last route added to keep it at the bottom of the OpenAPI docs
    config_health = {
        "enable_status_endpoint": True,
        "enable_uptime_endpoint": True,
        # Public (no login) and expensive to build - a cheap way to load the
        # server, and it exposes memory-allocation details. Dev only.
        "enable_heapdump_endpoint": settings.is_dev_environment,
    }

    app.include_router(
        system_health_endpoints.create_health_router(config=config_health),
        prefix="/api/health",
        tags=["system-health"],
        include_in_schema=True,
    )
    # Log the time it took to create the routes
    logger.info(f"Routes created in {time.time() - t0:.4f} seconds")
    return None
