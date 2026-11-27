# -*- coding: utf-8 -*-
"""
Career module (docs/career/CAREER_MODULE_DESIGN.md).

Every route depends on `require_career`, which returns 404 while
CAREER_ENABLED is off or the user has no career access, and otherwise gives
the ModuleUser the route runs as. Career data is per user, with no admin
bypass. Every query filters on `career_user.user_id` and nothing else
identifies the user (E0_ASSESSMENT.md section 7).

POST routes also depend on `functions.csrf.require_csrf`, and answer with a
303 to a GET page (never a 307: see app_routes' exception handler).

Author:
    Mike Ryan
    MIT Licensed
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from loguru import logger
from pydantic_schemaforms import Field, FormModel, render_form_html_async

from ..functions.career import profile_service
from ..functions.career.forms import form_options
from ..functions.career.profile_domain import (
    known_fact_ids,
    profile_from_form,
    profile_to_form,
)
from ..functions.career.profile_forms import WIZARD_OPTIONS, ProfileForm
from ..functions.career.profile_import import (
    MAX_IMPORT_CHARS,
    ProfileImportError,
    import_profile,
)
from ..functions.csrf import issue_csrf_token, require_csrf
from ..functions.module_access import ModuleUser, require_module
from ..resources import templates
from ..settings import settings

router = APIRouter()
require_career = require_module("career")

PROFILE_URL = "/career/profile"
PROFILE_EDIT_URL = "/career/profile/edit"
PROFILE_IMPORT_URL = "/career/profile/import"

# ?msg= values the profile page knows. Anything else shows nothing, so the
# query string can't put arbitrary text on the page.
PROFILE_MESSAGES = {
    "saved": ("success", "Draft saved. Review it below, then approve it."),
    "imported": ("success", "Imported into a draft. Check it, then approve it."),
    "approved": ("success", "Approved as a new version."),
    "unchanged": ("info", "Nothing changed since the last approved version."),
    "stale": ("warning", "The draft changed after you opened this page. Review it again."),
    "no_draft": ("warning", "There's no draft to approve."),
    "discarded": ("info", "Draft discarded."),
}


def _see_other(url: str) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=303)


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def career_dashboard(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    state = await profile_service.get_state(career_user.user_id)
    return templates.TemplateResponse(
        request=request,
        name="career/dashboard.html",
        context={
            "ai_enabled": settings.career_ai_enabled,
            "search_enabled": settings.career_search_enabled,
            "profile_version": state.active_version_no,
            "profile_has_draft": state.draft is not None
            or state.wizard_state is not None,
        },
    )


# --- profile -----------------------------------------------------------------


def _display(profile) -> str:
    return ProfileForm.render_display(
        profile_to_form(profile), framework="bootstrap", layout="wizard"
    )


@router.get("/profile", response_class=HTMLResponse)
async def profile_page(
    request: Request,
    msg: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    state = await profile_service.get_state(career_user.user_id)
    return templates.TemplateResponse(
        request=request,
        name="career/profile.html",
        context={
            "state": state,
            "versions": await profile_service.list_versions(career_user.user_id),
            "draft_html": _display(state.draft) if state.draft else None,
            "active_html": _display(state.active) if state.active else None,
            "message": PROFILE_MESSAGES.get(msg or ""),
            "csrf_token": issue_csrf_token(request),
        },
    )


def _wizard_options(request: Request) -> dict:
    return form_options(request, PROFILE_EDIT_URL, **WIZARD_OPTIONS)


async def _edit_base(user_id: str) -> tuple[dict | None, dict | None]:
    """(starting values, saved wizard steps) for the edit wizard."""
    state = await profile_service.get_state(user_id)
    start = state.draft or state.active
    return (profile_to_form(start) if start else None), state.wizard_state


def _edit_page(request: Request, form_html: str):
    return templates.TemplateResponse(
        request=request,
        name="career/profile_edit.html",
        context={"form_html": form_html},
    )


@router.get("/profile/edit", response_class=HTMLResponse)
async def profile_edit(request: Request, career_user: ModuleUser = Depends(require_career)):
    start, wizard_state = await _edit_base(career_user.user_id)
    options = _wizard_options(request)
    try:
        form_html = await render_form_html_async(
            ProfileForm, form_data=start, draft=wizard_state, **options
        )
    except ValueError:
        # The saved steps no longer fit the form (it changed in a release).
        # Start the wizard again from the draft or approved profile.
        logger.warning("career profile wizard state discarded: no longer valid")
        await profile_service.clear_wizard_state(career_user.user_id)
        form_html = await render_form_html_async(ProfileForm, form_data=start, **options)
    return _edit_page(request, form_html)


@router.post(
    "/profile/edit", response_class=HTMLResponse, dependencies=[Depends(require_csrf)]
)
async def profile_edit_step(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    start, wizard_state = await _edit_base(career_user.user_id)
    options = _wizard_options(request)
    try:
        result = ProfileForm.validate_step(
            await request.form(), draft=wizard_state, **options
        )
    except ValueError:
        await profile_service.clear_wizard_state(career_user.user_id)
        return _see_other(PROFILE_EDIT_URL)

    if result.is_complete:
        state = await profile_service.get_state(career_user.user_id)
        profile = profile_from_form(
            result.data, known_fact_ids(state.draft, state.active)
        )
        await profile_service.save_draft(career_user.user_id, profile)
        return _see_other(f"{PROFILE_URL}?msg=saved")
    if result.is_valid:
        await profile_service.save_wizard_state(career_user.user_id, result.draft)
    return _edit_page(request, await result.render_async(data=start))


@router.post("/profile/approve", dependencies=[Depends(require_csrf)])
async def profile_approve(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    expected = (await request.form()).get("draft_hash")
    outcome, _ = await profile_service.approve_draft(
        career_user.user_id, expected if isinstance(expected, str) else ""
    )
    return _see_other(f"{PROFILE_URL}?msg={outcome.value}")


@router.post("/profile/discard", dependencies=[Depends(require_csrf)])
async def profile_discard(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    await profile_service.discard_draft(career_user.user_id)
    return _see_other(f"{PROFILE_URL}?msg=discarded")


class ProfileImportForm(FormModel):
    profile_text: str = Field(
        title="Profile file (YAML or JSON)",
        min_length=1,
        max_length=MAX_IMPORT_CHARS,
        ui_element="textarea",
        ui_options={"rows": 16},
        ui_help_text='Paste a file with schema_version "draft-1.0". Only its profile '
        "section is read. Nothing is approved until you approve it.",
    )
    replace_draft: bool = Field(
        False,
        title="Replace my current draft",
        ui_help_text="Needed when a draft or an unfinished edit already exists.",
    )


def _import_page(request: Request, form_html: str):
    return templates.TemplateResponse(
        request=request,
        name="career/profile_import.html",
        context={"form_html": form_html},
    )


@router.get("/profile/import", response_class=HTMLResponse)
async def profile_import_page(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    form_html = await render_form_html_async(
        ProfileImportForm, **form_options(request, PROFILE_IMPORT_URL)
    )
    return _import_page(request, form_html)


@router.post(
    "/profile/import", response_class=HTMLResponse, dependencies=[Depends(require_csrf)]
)
async def profile_import_submit(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    options = form_options(request, PROFILE_IMPORT_URL)
    result = ProfileImportForm.validate(await request.form(), **options)
    if not result.is_valid:
        return _import_page(request, await result.render_with_errors_async())

    state = await profile_service.get_state(career_user.user_id)
    has_draft = state.draft is not None or state.wizard_state is not None
    error = None
    if has_draft and not result.data["replace_draft"]:
        error = "You already have a draft. Tick 'Replace my current draft' to overwrite it."
    else:
        try:
            imported = import_profile(
                result.data["profile_text"], known_fact_ids(state.draft, state.active)
            )
        except ProfileImportError as exc:
            error = str(exc)
    if error:
        # Re-render with the pasted text kept, so a fix doesn't mean pasting again.
        form_html = await render_form_html_async(
            ProfileImportForm,
            form_data=result.data,
            errors={"profile_text": error},
            **options,
        )
        return _import_page(request, form_html)

    await profile_service.save_draft(career_user.user_id, imported.profile)
    return _see_other(f"{PROFILE_URL}?msg=imported")
