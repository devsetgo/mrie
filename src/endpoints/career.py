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

The profile and the search policy are both "versioned documents": edited
in a save_steps wizard or imported from a seed file into a draft, then
approved into immutable versions. `_add_document_routes()` registers the
same six routes for each, from a DocumentKind.

Author:
    Mike Ryan
    MIT Licensed
"""

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, Self

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from loguru import logger
from pydantic import create_model, model_validator
from pydantic_schemaforms import (
    Field,
    FormModel,
    UploadedFile,
    render_form_html_async,
)

from ..functions.career import (
    application_service,
    email_service,
    export_service,
    gap_coaching,
    gap_facts,
    gap_resume,
    gap_service,
    inbound_email,
    metrics_service,
    opportunity_service,
    policy_forms,
    profile_forms,
    resume_service,
    review_service,
    source_service,
    web_discovery,
    work_queue,
)
from ..functions.career.forms import form_options
from ..functions.career.job_text import (
    MAX_DESCRIPTION_CHARS,
    build_description,
    text_to_paragraphs,
)
from ..functions.career.job_urls import MAX_URL_CHARS, canonical_url
from ..functions.career.mailer import ERROR_LABELS as MAIL_ERROR_LABELS
from ..functions.career.opportunity_import import prepare_import
from ..functions.career.policy_domain import (
    FIT_DIMENSIONS,
    policy_from_form,
    policy_to_form,
)
from ..functions.career.policy_import import import_policy
from ..functions.career.policy_service import policy_store
from ..functions.career.profile_domain import (
    known_fact_ids,
    profile_from_form,
    profile_to_form,
)
from ..functions.career.profile_import import import_profile
from ..functions.career.profile_service import profile_store
from ..functions.career.resume_files import ACCEPT as RESUME_ACCEPT
from ..functions.career.resume_files import (
    MAX_PASTED_CHARS,
    MAX_REQUEST_BYTES,
    MAX_RESUME_BYTES,
    check_pasted,
    check_upload,
)
from ..functions.career.resume_service import ResumeAction
from ..functions.career.seed_import import MAX_IMPORT_CHARS, SeedImportError
from ..functions.career.spend import REFUSAL_MESSAGES, Refusal
from ..functions.career.versioned_store import DocumentState, VersionedStore
from ..functions.csrf import issue_csrf_token, require_csrf
from ..functions.module_access import ModuleUser, module_enabled, require_module
from ..functions.resume_text import ResumeReadError
from ..resources import templates
from ..settings import settings

router = APIRouter()
DOCUMENT_IMPORT_TEMPLATE = "document_import.html"
# OpenAPI responses for routes that 404 (another user's or a missing id is
# a 404, never a 403) or reject an unknown action with a 400.
NOT_FOUND = {404: {"description": "Not found, or not this user's"}}
NOT_FOUND_OR_BAD = NOT_FOUND | {400: {"description": "Unknown action or value"}}
require_career = require_module("career")
# Every career POST: the module/access check first, then CSRF. In the other
# order a POST without a token would get "403 invalid form" while the module
# is off or the user has no access, which tells them the route exists; the
# rule is a 404 for them. FastAPI caches require_career per request, so the
# route's own Depends(require_career) reuses this result.
CAREER_POST = [Depends(require_career), Depends(require_csrf)]

# ?msg= values a document page knows. Anything else shows nothing, so the
# query string can't put arbitrary text on the page.
DOCUMENT_MESSAGES = {
    "saved": ("success", "Draft saved. Review it below, then approve it."),
    "imported": ("success", "Imported into a draft. Check it, then approve it."),
    "approved": ("success", "Approved as a new version."),
    "unchanged": ("info", "Nothing changed since the last approved version."),
    "stale": (
        "warning",
        "The draft changed after you opened this page. Review it again.",
    ),
    "no_draft": ("warning", "There's no draft to approve."),
    "discarded": ("info", "Draft discarded."),
}


def _see_other(url: str) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=303)


@dataclass(frozen=True)
class DocumentKind:
    slug: str  # URL segment: /career/<slug>
    noun: str  # "profile", "search policy"
    title: str  # page heading
    intro: str  # shown when nothing is approved yet
    store: VersionedStore
    form: type[FormModel]
    wizard_options: dict
    # (validated form data, current state) -> document
    from_form: Callable[[dict, DocumentState], Any]
    to_form: Callable[[Any], dict]
    # (seed file text, current state) -> document; raises SeedImportError
    from_seed: Callable[[str, DocumentState], Any]

    @property
    def url(self) -> str:
        return f"/career/{self.slug}"


PROFILE = DocumentKind(
    slug="profile",
    noun="profile",
    title="Career profile",
    intro="Edit or import a profile, then approve it. Job assessments use the "
    "approved version only.",
    store=profile_store,
    form=profile_forms.ProfileForm,
    wizard_options=profile_forms.WIZARD_OPTIONS,
    # Reuse fact IDs from the current draft and approved version, so
    # re-adding or re-importing a fact keeps its ID (profile_domain.py).
    from_form=lambda data, state: profile_from_form(
        data, known_fact_ids(state.draft, state.active)
    ),
    to_form=profile_to_form,
    from_seed=lambda text, state: (
        import_profile(text, known_fact_ids(state.draft, state.active)).profile
    ),
)

POLICY = DocumentKind(
    slug="policy",
    noun="search policy",
    title="Search policy",
    intro="Set where and what to look for, your hard rules and how matches are "
    "weighted, then approve it. Assessments use the approved version only.",
    store=policy_store,
    form=policy_forms.PolicyForm,
    wizard_options=policy_forms.WIZARD_OPTIONS,
    from_form=lambda data, state: policy_from_form(data),
    to_form=policy_to_form,
    from_seed=lambda text, state: import_policy(text).policy,
)


class SeedImportForm(FormModel):
    seed_text: str = Field(
        title="Career seed file (YAML or JSON)",
        min_length=1,
        max_length=MAX_IMPORT_CHARS,
        ui_element="textarea",
        ui_options={"rows": 16},
        ui_help_text='Paste a file with schema_version "draft-1.0". Only the section '
        "for this page is read. Nothing is approved until you approve it.",
    )
    replace_draft: bool = Field(
        False,
        title="Replace my current draft",
        ui_help_text="Needed when a draft or an unfinished edit already exists.",
    )


# Everything new is listed on the dashboard, up to this many (a big board's
# first run can import hundreds); the rest are one click away.
DASHBOARD_NEW_LIMIT = 100
# Source statuses that need the user to look (source_service.STATUS_LABELS).
SOURCE_ATTENTION = ("error", "rate_limited", "invalid", "auth", "waiting")


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def career_dashboard(
    request: Request,
    msg: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    """The daily starting page: what's new, what to act on, what's broken."""
    uid = career_user.user_id
    documents = [(kind, await kind.store.get_state(uid)) for kind in (PROFILE, POLICY)]
    new = await opportunity_service.list_page(
        uid, opportunity_service.ListFilters(view="new"), DASHBOARD_NEW_LIMIT
    )
    shortlisted = await opportunity_service.list_page(
        uid,
        opportunity_service.ListFilters(view="shortlisted"),
        DASHBOARD_NEW_LIMIT,
    )
    to_apply = [o for o in shortlisted.rows if not o.applied]
    sources = await source_service.list_sources(uid)
    followups = await application_service.followups_due(
        uid, datetime.now() + timedelta(days=1)
    )
    return templates.TemplateResponse(
        request=request,
        name="career/dashboard.html",
        context={
            "message": OPPORTUNITY_MESSAGES.get(msg or ""),
            "ai_enabled": settings.career_ai_enabled,
            "search_enabled": settings.career_search_enabled,
            "documents": documents,
            "new": new,
            "high_new": sum(
                o.priority in review_service.HIGH_PRIORITY_TIERS for o in new.rows
            ),
            "found_by": await opportunity_service.found_by(
                uid, [o.pkid for o in new.rows + to_apply]
            ),
            "to_apply": to_apply,
            "new_leads": await web_discovery.count_new_leads(uid),
            "sources": sources,
            "attention": [s for s in sources if s.status in SOURCE_ATTENTION],
            "status_labels": source_service.STATUS_LABELS,
            "alerts": await review_service.unread_alerts(uid),
            "followups": followups,
            "csrf_token": issue_csrf_token(request),
            # first_seen_at is naive UTC (opportunity_service._now)
            "recent_since": datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1),
            "resumes": [
                r
                for r in await resume_service.list_resumes(uid)
                if r.approved_at and not r.retired_at
            ],
        },
    )


def _doc_display(kind: DocumentKind, document) -> str:
    return kind.form.render_display(
        kind.to_form(document), framework="bootstrap", layout="wizard"
    )


def _doc_page(kind: DocumentKind, request: Request, template: str, **context):
    return templates.TemplateResponse(
        request=request,
        name=f"career/{template}",
        context={"kind": kind, **context},
    )


def _doc_wizard_options(kind: DocumentKind, request: Request) -> dict:
    return form_options(request, f"{kind.url}/edit", **kind.wizard_options)


def _doc_import_options(kind: DocumentKind, request: Request) -> dict:
    return form_options(request, f"{kind.url}/import")


async def _doc_show(
    kind: DocumentKind, request: Request, msg: str | None, career_user: ModuleUser
):
    state = await kind.store.get_state(career_user.user_id)
    return _doc_page(
        kind,
        request,
        "document.html",
        state=state,
        versions=await kind.store.list_versions(career_user.user_id),
        draft_html=_doc_display(kind, state.draft) if state.draft else None,
        active_html=_doc_display(kind, state.active) if state.active else None,
        message=DOCUMENT_MESSAGES.get(msg or ""),
        csrf_token=issue_csrf_token(request),
    )


async def _doc_edit(kind: DocumentKind, request: Request, career_user: ModuleUser):
    state = await kind.store.get_state(career_user.user_id)
    start = state.draft or state.active
    start_data = kind.to_form(start) if start else None
    options = _doc_wizard_options(kind, request)
    try:
        form_html = await render_form_html_async(
            kind.form, form_data=start_data, draft=state.wizard_state, **options
        )
    except ValueError:
        # The saved steps no longer fit the form (it changed in a
        # release). Start again from the draft or approved version.
        logger.warning(f"career {kind.slug} wizard state discarded: no longer valid")
        await kind.store.clear_wizard_state(career_user.user_id)
        form_html = await render_form_html_async(
            kind.form, form_data=start_data, **options
        )
    return _doc_page(kind, request, "document_edit.html", form_html=form_html)


async def _doc_edit_step(kind: DocumentKind, request: Request, career_user: ModuleUser):
    state = await kind.store.get_state(career_user.user_id)
    start = state.draft or state.active
    options = _doc_wizard_options(kind, request)
    try:
        result = kind.form.validate_step(
            await request.form(), draft=state.wizard_state, **options
        )
    except ValueError:
        await kind.store.clear_wizard_state(career_user.user_id)
        return _see_other(f"{kind.url}/edit")

    if result.is_complete:
        await kind.store.save_draft(
            career_user.user_id, kind.from_form(result.data, state)
        )
        return _see_other(f"{kind.url}?msg=saved")
    if result.is_valid:
        await kind.store.save_wizard_state(career_user.user_id, result.draft)
    form_html = await result.render_async(data=kind.to_form(start) if start else None)
    return _doc_page(kind, request, "document_edit.html", form_html=form_html)


async def _doc_approve(kind: DocumentKind, request: Request, career_user: ModuleUser):
    expected = (await request.form()).get("draft_hash")
    outcome, _ = await kind.store.approve_draft(
        career_user.user_id, expected if isinstance(expected, str) else ""
    )
    return _see_other(f"{kind.url}?msg={outcome.value}")


async def _doc_discard(kind: DocumentKind, career_user: ModuleUser):
    await kind.store.discard_draft(career_user.user_id)
    return _see_other(f"{kind.url}?msg=discarded")


async def _doc_import_page(kind: DocumentKind, request: Request):
    form_html = await render_form_html_async(
        SeedImportForm, **_doc_import_options(kind, request)
    )
    return _doc_page(kind, request, DOCUMENT_IMPORT_TEMPLATE, form_html=form_html)


def _seed_document(kind: DocumentKind, result, state) -> tuple[Any, str | None]:
    """The imported document, or (None, the reason it can't be imported)."""
    if state.editing and not result.data["replace_draft"]:
        return (
            None,
            "You already have a draft. Tick 'Replace my current draft' to overwrite it.",
        )
    try:
        return kind.from_seed(result.data["seed_text"], state), None
    except SeedImportError as exc:
        return None, str(exc)


async def _doc_import_submit(
    kind: DocumentKind, request: Request, career_user: ModuleUser
):
    options = _doc_import_options(kind, request)
    result = SeedImportForm.validate(await request.form(), **options)
    if not result.is_valid:
        form_html = await result.render_with_errors_async()
        return _doc_page(kind, request, DOCUMENT_IMPORT_TEMPLATE, form_html=form_html)

    state = await kind.store.get_state(career_user.user_id)
    document, error = _seed_document(kind, result, state)
    if error:
        # Re-render with the pasted text kept, so a fix doesn't mean
        # pasting it again.
        form_html = await render_form_html_async(
            SeedImportForm,
            form_data=result.data,
            errors={"seed_text": error},
            **options,
        )
        return _doc_page(kind, request, DOCUMENT_IMPORT_TEMPLATE, form_html=form_html)

    await kind.store.save_draft(career_user.user_id, document)
    return _see_other(f"{kind.url}?msg=imported")


def _add_document_routes(kind: DocumentKind) -> None:
    # Thin route functions: the work is in the module-level _doc_* helpers.
    async def show(
        request: Request,
        msg: str | None = None,
        career_user: ModuleUser = Depends(require_career),
    ):
        return await _doc_show(kind, request, msg, career_user)

    async def edit(request: Request, career_user: ModuleUser = Depends(require_career)):
        return await _doc_edit(kind, request, career_user)

    async def edit_step(
        request: Request, career_user: ModuleUser = Depends(require_career)
    ):
        return await _doc_edit_step(kind, request, career_user)

    async def approve(
        request: Request, career_user: ModuleUser = Depends(require_career)
    ):
        return await _doc_approve(kind, request, career_user)

    async def discard(
        request: Request, career_user: ModuleUser = Depends(require_career)
    ):
        return await _doc_discard(kind, career_user)

    async def import_page(request: Request):
        return await _doc_import_page(kind, request)

    async def import_submit(
        request: Request, career_user: ModuleUser = Depends(require_career)
    ):
        return await _doc_import_submit(kind, request, career_user)

    csrf = CAREER_POST
    router.add_api_route(
        kind.url.removeprefix("/career"),
        show,
        methods=["GET"],
        response_class=HTMLResponse,
    )
    router.add_api_route(
        f"/{kind.slug}/edit", edit, methods=["GET"], response_class=HTMLResponse
    )
    router.add_api_route(
        f"/{kind.slug}/edit",
        edit_step,
        methods=["POST"],
        response_class=HTMLResponse,
        dependencies=csrf,
    )
    router.add_api_route(
        f"/{kind.slug}/approve", approve, methods=["POST"], dependencies=csrf
    )
    router.add_api_route(
        f"/{kind.slug}/discard", discard, methods=["POST"], dependencies=csrf
    )
    router.add_api_route(
        f"/{kind.slug}/import",
        import_page,
        methods=["GET"],
        response_class=HTMLResponse,
        # Access check only: the page needs no user data.
        dependencies=[Depends(require_career)],
    )
    router.add_api_route(
        f"/{kind.slug}/import",
        import_submit,
        methods=["POST"],
        response_class=HTMLResponse,
        dependencies=csrf,
    )


for _kind in (PROFILE, POLICY):
    _add_document_routes(_kind)


# --- résumé library ----------------------------------------------------------

RESUMES_URL = "/career/resumes"
RESUME_MESSAGES = {
    "added": ("success", "Added. Check the extracted text, then approve it."),
    "approved": ("success", "Approved."),
    "default": ("success", "This is now your default résumé."),
    "retired": ("info", "Retired. It stays on record for past applications."),
    "deleted": ("info", "Deleted."),
    "not_allowed": (
        "warning",
        "That can't be done to this résumé in its current state.",
    ),
}


class ResumeUploadForm(FormModel):
    version_label: str = Field(
        title="Version label",
        min_length=1,
        max_length=100,
        examples=["General 2026"],
        ui_help_text="How you'll recognise this version when recording an application.",
    )
    resume_file: UploadedFile | None = Field(
        None,
        title="File (PDF, DOCX or text, up to 5 MB)",
        ui_max_size=MAX_RESUME_BYTES,
        ui_options={"accept": RESUME_ACCEPT},
    )
    pasted_text: str | None = Field(
        None,
        title="Or paste the text",
        max_length=MAX_PASTED_CHARS,
        ui_element="textarea",
        ui_options={"rows": 8},
    )

    @model_validator(mode="after")
    def file_or_text(self) -> Self:
        has_text = bool(self.pasted_text and self.pasted_text.strip())
        if (self.resume_file is None) == (not has_text):
            raise ValueError("Upload a file or paste the text (one of them).")
        return self


def _resume_page(request: Request, template: str, **context):
    return templates.TemplateResponse(
        request=request, name=f"career/{template}", context=context
    )


async def _resumes_page(request: Request, user_id: str, form_html: str, msg=None):
    return _resume_page(
        request,
        "resumes.html",
        resumes=await resume_service.list_resumes(user_id),
        form_html=form_html,
        message=RESUME_MESSAGES.get(msg or ""),
    )


@router.get("/resumes", response_class=HTMLResponse)
async def resumes_list(
    request: Request,
    msg: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    form_html = await render_form_html_async(
        ResumeUploadForm, **form_options(request, RESUMES_URL)
    )
    return await _resumes_page(request, career_user.user_id, form_html, msg)


def _refuse_oversized(request: Request) -> None:
    # Checked before request.form(), which would otherwise read (and spool
    # to a temp file) the whole body first. A missing or bogus header falls
    # through to the size check on the parsed file.
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
        raise HTTPException(status_code=413, detail="That file is over 5 MB.")


@router.post(
    "/resumes",
    response_class=HTMLResponse,
    dependencies=[
        Depends(require_career),
        Depends(_refuse_oversized),
        Depends(require_csrf),
    ],
)
async def resumes_upload(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    options = form_options(request, RESUMES_URL)
    form = await request.form()
    result = ResumeUploadForm.validate(form, **options)
    if not result.is_valid:
        form_html = await result.render_with_errors_async()
        return await _resumes_page(request, career_user.user_id, form_html)

    label = result.data["version_label"].strip()
    upload = result.data.get("resume_file")
    error = None
    try:
        if upload is not None:
            checked = check_upload(upload.filename, upload.read())
        else:
            checked = check_pasted(result.data["pasted_text"], label)
    except ResumeReadError as exc:
        error = str(exc)
    else:
        duplicate = await resume_service.find_duplicate(
            career_user.user_id, checked.sha256
        )
        if duplicate is not None:
            error = f"This exact résumé is already in your library as “{duplicate}”."
    if error:
        form_html = await render_form_html_async(
            ResumeUploadForm,
            form_data={
                "version_label": label,
                "pasted_text": result.data.get("pasted_text"),
            },
            errors={"resume_file" if upload is not None else "pasted_text": error},
            **options,
        )
        return await _resumes_page(request, career_user.user_id, form_html)

    pkid = await resume_service.add_resume(career_user.user_id, label, checked)
    return _see_other(f"{RESUMES_URL}/{pkid}?msg=added")


async def _owned_resume(career_user: ModuleUser, resume_id: str):
    resume = await resume_service.get_resume(career_user.user_id, resume_id)
    if resume is None:
        raise HTTPException(status_code=404)
    return resume


@router.get("/resumes/{resume_id}", response_class=HTMLResponse, responses=NOT_FOUND)
async def resume_detail(
    request: Request,
    resume_id: str,
    msg: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    resume = await _owned_resume(career_user, resume_id)
    return _resume_page(
        request,
        "resume.html",
        resume=resume,
        message=RESUME_MESSAGES.get(msg or ""),
        csrf_token=issue_csrf_token(request),
    )


@router.get("/resumes/{resume_id}/download", responses=NOT_FOUND)
async def resume_download(
    resume_id: str, career_user: ModuleUser = Depends(require_career)
):
    found = await resume_service.get_download(career_user.user_id, resume_id)
    if found is None:
        raise HTTPException(status_code=404)
    data, filename, mime_type = found
    return Response(
        content=data,
        media_type=mime_type,
        headers={
            # safe_filename is generated ASCII ([A-Za-z0-9._-]), so it needs
            # no quoting beyond the plain form.
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


_RESUME_ACTIONS = {
    "approve": (resume_service.approve, "approved"),
    "default": (resume_service.set_default, "default"),
    "retire": (resume_service.retire, "retired"),
    "delete": (resume_service.delete_unapproved, "deleted"),
}


@router.post(
    "/resumes/{resume_id}/{action}", dependencies=CAREER_POST, responses=NOT_FOUND
)
async def resume_action(
    resume_id: str, action: str, career_user: ModuleUser = Depends(require_career)
):
    if action not in _RESUME_ACTIONS:
        raise HTTPException(status_code=404)
    run, done_msg = _RESUME_ACTIONS[action]
    outcome = await run(career_user.user_id, resume_id)
    if outcome is ResumeAction.NOT_FOUND:
        raise HTTPException(status_code=404)
    if outcome is ResumeAction.NOT_ALLOWED:
        return _see_other(f"{RESUMES_URL}/{resume_id}?msg=not_allowed")
    if action == "delete":
        return _see_other(f"{RESUMES_URL}?msg=deleted")
    return _see_other(f"{RESUMES_URL}/{resume_id}?msg={done_msg}")


# --- opportunities -------------------------------------------------------------

OPPORTUNITIES_URL = "/career/opportunities"
OPPORTUNITY_MESSAGES = {
    "added": ("success", "Saved."),
    "r_done": ("success", "Decision saved."),
    "r_unchanged": ("info", "It was already in that state."),
    "r_reason_required": (
        "warning",
        "Give a reason to dismiss it: it helps tune the search.",
    ),
    **{
        f"q_{result.value}": ("info", text)
        for result, text in work_queue.QUEUE_MESSAGES.items()
    },
    "existing": (
        "info",
        "You already had this posting. It's been updated, not duplicated.",
    ),
    "described": ("success", "Details added."),
}


class OpportunityImportForm(FormModel):
    url: str | None = Field(
        None,
        title="Posting URL",
        max_length=MAX_URL_CHARS,
        ui_element="url",
        ui_help_text="On its own, the page is read for you. A page behind a sign-in "
        "can't be read: paste the description too.",
    )
    title: str | None = Field(None, title="Job title", max_length=300)
    company: str | None = Field(None, title="Employer", max_length=200)
    company_confidential: bool = Field(
        False, title="The listing hides the employer (confidential search)"
    )
    description: str | None = Field(
        None,
        title="Job description",
        max_length=MAX_DESCRIPTION_CHARS,
        ui_element="textarea",
        ui_options={"rows": 12},
    )
    source_label: str = Field(
        "Company site",
        title="Where you found it",
        min_length=1,
        max_length=100,
        examples=["Company site", "LinkedIn", "Recruiter email"],
    )
    requisition_id: str | None = Field(None, title="Requisition ID", max_length=100)
    location: str | None = Field(None, title="Location", max_length=300)
    work_mode: Literal["unknown", "onsite", "hybrid", "remote"] = Field(
        "unknown",
        title="Work mode",
        ui_help_text="As the posting states it. 'Unknown' is fine.",
    )
    posted_date: date | None = Field(
        None,
        title="Date posted (if the posting says)",
        ui_help_text="Not the date you found it; that's recorded separately.",
    )

    @model_validator(mode="after")
    def enough_to_save(self) -> Self:
        url = (self.url or "").strip()
        text = (self.description or "").strip()
        if url and canonical_url(url) is None:
            raise ValueError("The URL must be a full http(s) address.")
        if not url and not text:
            raise ValueError("Give a posting URL or paste the description.")
        if not url:
            if not (self.title or "").strip():
                raise ValueError("Without a URL, the job title is needed.")
            if not (self.company or "").strip() and not self.company_confidential:
                raise ValueError(
                    "Without a URL, the employer is needed (or tick that the "
                    "listing hides it)."
                )
        return self


class OpportunityDetailsForm(FormModel):
    """Completes an incomplete opportunity. Only unknown fields are filled."""

    title: str | None = Field(None, title="Job title (if unknown)", max_length=300)
    company: str | None = Field(None, title="Employer (if unknown)", max_length=200)
    company_confidential: bool = Field(False, title="The listing hides the employer")
    description: str | None = Field(
        None,
        title="Job description",
        max_length=MAX_DESCRIPTION_CHARS,
        ui_element="textarea",
        ui_options={"rows": 12},
    )

    @model_validator(mode="after")
    def something_given(self) -> Self:
        given = (self.title, self.company, self.description)
        if not any((v or "").strip() for v in given) and not self.company_confidential:
            raise ValueError("Fill in at least one of the fields.")
        return self


def _opportunity_page(request: Request, template: str, **context):
    return templates.TemplateResponse(
        request=request, name=f"career/{template}", context=context
    )


async def _list_context(user_id: str, **params) -> dict:
    filters = opportunity_service.ListFilters.parse(**params)
    return {
        "page": await opportunity_service.list_page(user_id, filters),
        "views": opportunity_service.VIEWS,
        "work_modes": opportunity_service.WORK_MODES,
        "companies": await opportunity_service.companies(user_id),
        "review_labels": review_service.STATE_LABELS,
    }


@router.get("/opportunities", response_class=HTMLResponse)
async def opportunities_list(
    request: Request,
    view: str | None = None,
    mode: str | None = None,
    min_fit: str | None = None,
    company: str | None = None,
    page: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    # Filters are GET parameters with no free text (opaque IDs and fixed
    # values only): the access log records full URLs.
    context = await _list_context(
        career_user.user_id,
        view=view, mode=mode, min_fit=min_fit, company=company, page=page,
    )  # fmt: skip
    return _opportunity_page(request, "opportunities.html", **context)


@router.get("/opportunities/fragment", response_class=HTMLResponse)
async def opportunities_fragment(
    request: Request,
    view: str | None = None,
    mode: str | None = None,
    min_fit: str | None = None,
    company: str | None = None,
    page: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    """The table and pager only, swapped in by htmx. Never linked to directly."""
    context = await _list_context(
        career_user.user_id,
        view=view, mode=mode, min_fit=min_fit, company=company, page=page,
    )  # fmt: skip
    return _opportunity_page(request, "_opportunity_rows.html", **context)


NEW_OPPORTUNITY_URL = f"{OPPORTUNITIES_URL}/new"


@router.get("/opportunities/new", response_class=HTMLResponse)
async def opportunity_new(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    form_html = await render_form_html_async(
        OpportunityImportForm, **form_options(request, NEW_OPPORTUNITY_URL)
    )
    return _opportunity_page(request, "opportunity_new.html", form_html=form_html)


@router.post(
    "/opportunities/new",
    response_class=HTMLResponse,
    dependencies=CAREER_POST,
)
async def opportunity_create(
    request: Request,
    background: BackgroundTasks,
    career_user: ModuleUser = Depends(require_career),
):
    options = form_options(request, NEW_OPPORTUNITY_URL)
    result = OpportunityImportForm.validate(await request.form(), **options)
    if not result.is_valid:
        form_html = await result.render_with_errors_async()
        return _opportunity_page(request, "opportunity_new.html", form_html=form_html)
    # The page fetch happens here, before any database transaction.
    item = await prepare_import(result.data)
    outcome = await opportunity_service.import_opportunity(career_user.user_id, item)
    await _queue_assessment(career_user, outcome.opportunity_id, background)
    msg = "added" if outcome.created else "existing"
    return _see_other(f"{OPPORTUNITIES_URL}/{outcome.opportunity_id}?msg={msg}")


@router.get(
    "/opportunities/{opportunity_id}", response_class=HTMLResponse, responses=NOT_FOUND
)
async def opportunity_detail(
    request: Request,
    opportunity_id: str,
    msg: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    detail = await opportunity_service.get_opportunity(
        career_user.user_id, opportunity_id
    )
    if detail is None:
        raise HTTPException(status_code=404)
    describe_html = None
    # A cut-off posting (older imports cut long paragraphs) can be re-pasted:
    # the full text becomes a new snapshot and is assessed again.
    if detail.row.completeness != "complete" or detail.snapshot_truncated:
        describe_html = await render_form_html_async(
            OpportunityDetailsForm,
            **form_options(
                request, f"{OPPORTUNITIES_URL}/{opportunity_id}/description"
            ),
        )
    return _opportunity_page(
        request,
        "opportunity.html",
        detail=detail,
        describe_html=describe_html,
        message=OPPORTUNITY_MESSAGES.get(msg or ""),
        assessment=await work_queue.latest_assessment(
            career_user.user_id, opportunity_id
        ),
        waiting=_waiting_reason(
            await work_queue.queue_status(career_user.user_id, opportunity_id)
        ),
        csrf_token=issue_csrf_token(request),
        dimension_labels={k: v[0] for k, v in FIT_DIMENSIONS.items()},
        review_labels=review_service.STATE_LABELS,
        history=await review_service.review_history(
            career_user.user_id, opportunity_id
        ),
        applications=await application_service.for_opportunity(
            career_user.user_id, opportunity_id
        ),
        stages=application_service.STAGES,
    )


@router.post(
    "/opportunities/{opportunity_id}/description",
    response_class=HTMLResponse,
    dependencies=CAREER_POST,
    responses=NOT_FOUND,
)
async def opportunity_add_description(
    request: Request,
    opportunity_id: str,
    background: BackgroundTasks,
    career_user: ModuleUser = Depends(require_career),
):
    detail = await opportunity_service.get_opportunity(
        career_user.user_id, opportunity_id
    )
    if detail is None:
        raise HTTPException(status_code=404)
    submit_url = f"{OPPORTUNITIES_URL}/{opportunity_id}/description"
    result = OpportunityDetailsForm.validate(
        await request.form(), **form_options(request, submit_url)
    )
    if not result.is_valid:
        return _opportunity_page(
            request,
            "opportunity.html",
            detail=detail,
            describe_html=await result.render_with_errors_async(),
            message=None,
            assessment=None,
            waiting=None,
            csrf_token=issue_csrf_token(request),
            dimension_labels={},
            review_labels=review_service.STATE_LABELS,
            history=[],
            applications=[],
            stages=application_service.STAGES,
        )
    data = result.data
    text = (data.get("description") or "").strip()
    await opportunity_service.add_details(
        career_user.user_id,
        opportunity_id,
        build_description(text_to_paragraphs(text)) if text else None,
        title=(data.get("title") or "").strip() or None,
        company=(data.get("company") or "").strip() or None,
        company_confidential=bool(data.get("company_confidential")),
    )
    await _queue_assessment(career_user, opportunity_id, background)
    return _see_other(f"{OPPORTUNITIES_URL}/{opportunity_id}?msg=described")


async def _queue_assessment(
    career_user: ModuleUser,
    opportunity_id: str,
    background: BackgroundTasks,
    *,
    retry_failed: bool = False,
) -> work_queue.QueueResult:
    """
    Queues the assessment if the opportunity is ready, and runs due items
    after the response is sent. Nothing is called while AI is off: the item
    waits, and the page says why.
    """
    result, _ = await work_queue.enqueue_qualification(
        career_user.user_id, opportunity_id, retry_failed=retry_failed
    )
    if result in (work_queue.QueueResult.QUEUED, work_queue.QueueResult.ALREADY_QUEUED):
        background.add_task(work_queue.run_due_items, career_user)
    return result


@router.post(
    "/opportunities/{opportunity_id}/assess",
    dependencies=CAREER_POST,
    responses=NOT_FOUND,
)
async def opportunity_assess(
    opportunity_id: str,
    background: BackgroundTasks,
    career_user: ModuleUser = Depends(require_career),
):
    result = await _queue_assessment(
        career_user, opportunity_id, background, retry_failed=True
    )
    if result is work_queue.QueueResult.NOT_FOUND:
        raise HTTPException(status_code=404)
    return _see_other(f"{OPPORTUNITIES_URL}/{opportunity_id}?msg=q_{result.value}")


def _waiting_reason(status) -> str | None:
    """Why a queued assessment hasn't happened yet, in plain words."""
    if status is None or status.state == "completed":
        return None
    if status.last_error_code == "output_limit":
        return (
            "The model's answer was cut off at its output limit, so it wasn't "
            "retried. Raise CAREER_MAX_OUTPUT_TOKENS, then try again with Assess."
        )
    if status.last_error_code == "api_rejected":
        return (
            "The AI service rejected the request, so it wasn't retried. The "
            "server log has the reason ('career qualification call failed')."
        )
    if status.state == "leased":
        return "Being assessed now. Reload in a minute."
    cause = _FAILURE_CAUSES.get(status.last_error_code, "")
    if status.state == "dead_letter":
        return (
            f"The assessment failed after several tries{cause}. Try again with Assess."
        )
    try:
        return REFUSAL_MESSAGES[Refusal(status.last_error_code)]
    except ValueError:
        pass
    if status.state == "retry_wait":
        return f"The last attempt failed{cause}; it will be retried."
    return "Waiting to be assessed."


# Why the last try failed, so the owner knows what to look for in the log.
_FAILURE_CAUSES = {
    "api_error": " (the AI service returned an error)",
    "timeout": " (the AI service timed out)",
    "invalid_output": " (the answer didn't match the expected format)",
    "invalid_evidence": " (the answer cited evidence it wasn't given)",
}


@router.post(
    "/opportunities/{opportunity_id}/review",
    dependencies=CAREER_POST,
    responses=NOT_FOUND_OR_BAD,
)
async def opportunity_review(
    request: Request,
    opportunity_id: str,
    career_user: ModuleUser = Depends(require_career),
):
    """Shortlist, mark reviewed, dismiss (reason required) or reopen."""
    form = await request.form()
    action, reason = form.get("action"), form.get("reason")
    result = await review_service.set_review(
        career_user.user_id,
        opportunity_id,
        action if isinstance(action, str) else "",
        reason if isinstance(reason, str) else None,
    )
    if result is review_service.ReviewResult.NOT_FOUND:
        raise HTTPException(status_code=404)
    if result is review_service.ReviewResult.BAD_ACTION:
        raise HTTPException(status_code=400, detail="Unknown review action.")
    # A fixed value, never a URL: the dashboard's quick actions come back to it.
    if form.get("return_to") == "dashboard":
        return _see_other(f"/career?msg=r_{result.value}#new")
    return _see_other(f"{OPPORTUNITIES_URL}/{opportunity_id}?msg=r_{result.value}")


@router.post("/alerts/read", dependencies=CAREER_POST)
async def alerts_read(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    """Marks one alert read (alert_id in the form), or all of them."""
    alert_id = (await request.form()).get("alert_id")
    await review_service.mark_alert_read(
        career_user.user_id,
        alert_id if isinstance(alert_id, str) and alert_id else None,
    )
    return _see_other("/career")


# --- applications --------------------------------------------------------------

APPLICATIONS_URL = "/career/applications"
APPLICATION_MESSAGES = {
    "recorded": ("success", "Application recorded."),
    "s_done": ("success", "Stage updated."),
    "s_unchanged": ("info", "It was already at that stage."),
    "s_stale": ("warning", "It changed in another tab. Check the stage and try again."),
    "event": ("success", "Added to the timeline."),
}
FOLLOW_UP_DAYS = 7


def _midnight(value: date | None) -> datetime | None:
    return None if value is None else datetime.combine(value, datetime.min.time())


class ApplicationFormBase(FormModel):
    """The fixed fields; build_application_form adds the résumé choice."""

    submitted_on: date | None = Field(
        default_factory=date.today,
        title="Date you applied",
        ui_help_text="Leave empty if you haven't submitted it yet.",
    )
    channel: Literal["direct", "referral", "recruiter", "other"] = Field(
        "direct", title="How"
    )
    confirmation: str | None = Field(
        None, title="Confirmation or reference (optional)", max_length=200
    )
    follow_up_on: date | None = Field(
        default_factory=lambda: date.today() + timedelta(days=FOLLOW_UP_DAYS),
        title="Follow up on",
        ui_help_text="A reminder for you. Nothing is sent to anyone.",
    )
    notes: str | None = Field(
        None, title="Notes (optional)", max_length=2000, ui_element="textarea"
    )
    another_attempt: bool = Field(
        False,
        title="This is a new, separate application to a job I already applied to",
    )
    attempt_reason: str | None = Field(
        None, title="Why a new application", max_length=500
    )

    @model_validator(mode="after")
    def reason_for_another(self) -> Self:
        if self.another_attempt and not (self.attempt_reason or "").strip():
            raise ValueError("Say why this is a new application.")
        return self


def build_application_form(resumes: list[tuple[str, str, bool]]) -> type[FormModel]:
    """
    The form with this user's approved résumés as choices (the library's
    runtime-fields recipe). The route still checks the chosen one is the
    user's and approved: a browser can post any value.
    """
    choices = [{"value": pkid, "label": label} for pkid, label, _ in resumes]
    choices.append({"value": "", "label": "No résumé recorded"})
    default = next((pkid for pkid, _, is_default in resumes if is_default), "")
    return create_model(
        "ApplicationForm",
        __base__=ApplicationFormBase,
        resume_id=(
            str,
            Field(
                default,
                title="Résumé you sent",
                ui_element="select",
                ui_options={"choices": choices},
                max_length=36,
            ),
        ),
    )


class ApplicationEventForm(FormModel):
    kind: Literal["interview", "call", "follow_up", "note"] = Field(
        "interview", title="What happened"
    )
    event_on: date = Field(default_factory=date.today, title="When")
    with_whom: str | None = Field(None, title="With (optional)", max_length=200)
    summary: str | None = Field(
        None, title="Notes", max_length=2000, ui_element="textarea"
    )
    next_follow_up: date | None = Field(None, title="Next follow-up (optional)")
    clear_follow_up: bool = Field(False, title="No more follow-up needed")


def _application_page(request: Request, template: str, **context):
    return templates.TemplateResponse(
        request=request,
        name=f"career/{template}",
        context={
            "stages": application_service.STAGES,
            "channels": application_service.CHANNELS,
            "event_kinds": application_service.EVENT_KINDS,
            "closed_stages": application_service.CLOSED_STAGES,
            **context,
        },
    )


@router.get("/applications", response_class=HTMLResponse)
async def applications_list(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    return _application_page(
        request,
        "applications.html",
        applications=await application_service.list_applications(career_user.user_id),
    )


async def _owned_opportunity(user_id: str, opportunity_id: str | None):
    detail = (
        await opportunity_service.get_opportunity(user_id, opportunity_id)
        if opportunity_id
        else None
    )
    if detail is None:
        raise HTTPException(status_code=404)
    return detail


@router.get("/applications/new", response_class=HTMLResponse, responses=NOT_FOUND)
async def application_new(
    request: Request,
    opportunity: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    detail = await _owned_opportunity(career_user.user_id, opportunity)
    resumes = await application_service.approved_resumes(career_user.user_id)
    form = build_application_form(resumes)
    form_html = await render_form_html_async(
        form,
        **form_options(
            request, f"{APPLICATIONS_URL}/new?opportunity={detail.row.pkid}"
        ),
    )
    return _application_page(
        request,
        "application_new.html",
        detail=detail,
        form_html=form_html,
        has_resumes=bool(resumes),
        existing=await application_service.for_opportunity(
            career_user.user_id, detail.row.pkid
        ),
    )


@router.post(
    "/applications/new",
    response_class=HTMLResponse,
    dependencies=CAREER_POST,
    responses=NOT_FOUND,
)
async def application_create(
    request: Request,
    opportunity: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    detail = await _owned_opportunity(career_user.user_id, opportunity)
    resumes = await application_service.approved_resumes(career_user.user_id)
    form = build_application_form(resumes)
    options = form_options(
        request, f"{APPLICATIONS_URL}/new?opportunity={detail.row.pkid}"
    )
    result = form.validate(await request.form(), **options)

    async def again(form_html):
        return _application_page(
            request,
            "application_new.html",
            detail=detail,
            form_html=form_html,
            has_resumes=bool(resumes),
            existing=await application_service.for_opportunity(
                career_user.user_id, detail.row.pkid
            ),
        )

    if not result.is_valid:
        return await again(await result.render_with_errors_async())
    data = result.data
    outcome, application_id = await application_service.record_application(
        career_user.user_id,
        detail.row.pkid,
        application_service.NewApplication(
            resume_id=data.get("resume_id") or None,
            submitted_at=_midnight(data.get("submitted_on")),
            channel=data["channel"],
            confirmation=data.get("confirmation"),
            notes=data.get("notes"),
            next_followup_at=_midnight(data.get("follow_up_on")),
            another_attempt=bool(data.get("another_attempt")),
            attempt_reason=data.get("attempt_reason"),
        ),
    )
    messages = {
        application_service.RecordResult.RESUME_NOT_APPROVED: (
            "resume_id",
            "Choose one of your approved résumés.",
        ),
        application_service.RecordResult.ALREADY_APPLIED: (
            "another_attempt",
            "You already recorded an application to this job. Tick this box only "
            "for a genuinely new application.",
        ),
        application_service.RecordResult.REASON_REQUIRED: (
            "attempt_reason",
            "Say why this is a new application.",
        ),
    }
    if outcome in messages:
        field, text = messages[outcome]
        form_html = await render_form_html_async(
            form, form_data=data, errors={field: text}, **options
        )
        return await again(form_html)
    return _see_other(f"{APPLICATIONS_URL}/{application_id}?msg=recorded")


@router.get(
    "/applications/{application_id}", response_class=HTMLResponse, responses=NOT_FOUND
)
async def application_detail(
    request: Request,
    application_id: str,
    msg: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    detail = await application_service.get_application(
        career_user.user_id, application_id
    )
    if detail is None:
        raise HTTPException(status_code=404)
    event_html = await render_form_html_async(
        ApplicationEventForm,
        **form_options(request, f"{APPLICATIONS_URL}/{application_id}/events"),
    )
    return _application_page(
        request,
        "application.html",
        app=detail,
        event_html=event_html,
        message=APPLICATION_MESSAGES.get(msg or ""),
        csrf_token=issue_csrf_token(request),
    )


@router.post(
    "/applications/{application_id}/stage",
    dependencies=CAREER_POST,
    responses=NOT_FOUND_OR_BAD,
)
async def application_stage(
    request: Request,
    application_id: str,
    career_user: ModuleUser = Depends(require_career),
):
    form = await request.form()
    stage, note, revision = form.get("stage"), form.get("note"), form.get("revision")
    try:
        expected = int(revision) if isinstance(revision, str) else -1
    except ValueError:
        expected = -1
    result = await application_service.set_stage(
        career_user.user_id,
        application_id,
        stage if isinstance(stage, str) else "",
        expected,
        note if isinstance(note, str) else None,
    )
    if result is application_service.StageResult.NOT_FOUND:
        raise HTTPException(status_code=404)
    if result is application_service.StageResult.BAD_STAGE:
        raise HTTPException(status_code=400, detail="Unknown stage.")
    return _see_other(f"{APPLICATIONS_URL}/{application_id}?msg=s_{result.value}")


@router.post(
    "/applications/{application_id}/events",
    response_class=HTMLResponse,
    dependencies=CAREER_POST,
    responses=NOT_FOUND,
)
async def application_event(
    request: Request,
    application_id: str,
    career_user: ModuleUser = Depends(require_career),
):
    detail = await application_service.get_application(
        career_user.user_id, application_id
    )
    if detail is None:
        raise HTTPException(status_code=404)
    options = form_options(request, f"{APPLICATIONS_URL}/{application_id}/events")
    result = ApplicationEventForm.validate(await request.form(), **options)
    if not result.is_valid:
        return _application_page(
            request,
            "application.html",
            app=detail,
            event_html=await result.render_with_errors_async(),
            message=None,
            csrf_token=issue_csrf_token(request),
        )
    data = result.data
    await application_service.add_event(
        career_user.user_id,
        application_id,
        data["kind"],
        _midnight(data["event_on"]),
        data.get("summary"),
        with_whom=data.get("with_whom"),
        next_followup_at=_midnight(data.get("next_follow_up")),
        clear_followup=bool(data.get("clear_follow_up")),
    )
    return _see_other(f"{APPLICATIONS_URL}/{application_id}?msg=event")


# --- export ----------------------------------------------------------------------

EXPORT_URL = "/career/export"


class ExportForm(FormModel):
    confirm: Literal[True] = Field(
        title="I understand the file holds my private career data, decrypted",
        unchecked_message="Tick this to export.",
    )
    include_resume_files: bool = Field(
        False,
        title="Include my original résumé files (makes the file much larger)",
    )


@router.get("/export", response_class=HTMLResponse)
async def export_page(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    form_html = await render_form_html_async(
        ExportForm, **form_options(request, EXPORT_URL)
    )
    return templates.TemplateResponse(
        request=request, name="career/export.html", context={"form_html": form_html}
    )


@router.post("/export", dependencies=CAREER_POST)
async def export_download(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    """The download itself: built in memory, never stored, never cached."""
    options = form_options(request, EXPORT_URL)
    result = ExportForm.validate(await request.form(), **options)
    if not result.is_valid:
        return templates.TemplateResponse(
            request=request,
            name="career/export.html",
            context={"form_html": await result.render_with_errors_async()},
        )
    document = await export_service.build_export(
        career_user.user_id,
        include_files=bool(result.data.get("include_resume_files")),
    )
    logger.info("career export downloaded")  # no counts or contents in the log
    return Response(
        content=json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8"),
        media_type="application/json",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{export_service.export_filename()}"'
            ),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


# --- job sources ---------------------------------------------------------------

SOURCES_URL = "/career/sources"
SOURCE_MESSAGES = {
    "added": ("success", "Added. It runs on the next worker pass, or press Run now."),
    "duplicate": ("info", "You already follow that board."),
    "bad_key": ("warning", "That board key isn't valid for this job board."),
    "bad_provider": ("warning", "That job board isn't supported."),
    "enabled": ("success", "Enabled."),
    "disabled": ("info", "Disabled. It won't run until you enable it."),
    "run": ("success", "Running now. Reload in a minute to see what it found."),
    "run_off": (
        "warning",
        "Scheduled search is switched off on this site, so it can't run.",
    ),
    "run_paused": ("warning", "Search is paused for your account."),
    "deleted": ("info", "Removed. The jobs it found are kept."),
    "check_failed": ("warning", "The board couldn't be read: {error}."),
    "checked": (
        "info",
        "The board has {jobs} jobs; {matched} match your policy's keywords.",
    ),
    "web_added": (
        "success",
        "Web search added. It runs on the next worker pass, or press Run now.",
    ),
    "bad_query": ("warning", "Write a search of up to 300 characters."),
    "email_added": (
        "success",
        "Forwarding address created. Forward job-alert emails to it from your "
        "confirmed address.",
    ),
    "inbound_off": ("warning", "Receiving email isn't set up on this site."),
}


class WebSearchForm(FormModel):
    name: str = Field(title="Name", min_length=1, max_length=200)
    query: str = Field(
        title="Search",
        min_length=3,
        max_length=web_discovery.MAX_QUERY_CHARS,
        ui_help_text='Generic words only, e.g. "VP of engineering, platform '
        'modernization, Boston or remote". This text is sent to the search '
        "engine; nothing from your profile or résumé is.",
    )
    scope: Literal["job_boards", "web"] = Field(
        "job_boards",
        title="Where",
        ui_help_text="Job boards give pages that can be checked automatically; "
        "other pages become leads for you to review.",
    )
    interval_hours: int = Field(6, title="Run every (hours)", ge=6, le=168)


class SourceForm(FormModel):
    provider: Literal["greenhouse", "lever", "lever_eu", "ashby"] = Field(
        "greenhouse", title="Job board"
    )
    board_key: str = Field(
        title="Board key",
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$",
        ui_help_text="The name in the employer's job board address: "
        "boards.greenhouse.io/<key>, jobs.lever.co/<key> or jobs.ashbyhq.com/<key>.",
    )
    company_name: str = Field(title="Employer", min_length=1, max_length=200)
    interval_minutes: int = Field(60, title="Check every (minutes)", ge=30, le=1440)


async def _search_blocked(user: ModuleUser) -> str | None:
    if not settings.career_search_enabled:
        return "run_off"
    if user.user_id in await source_service.search_paused_users({user.user_id}):
        return "run_paused"
    return None


@router.get("/metrics", response_class=HTMLResponse)
async def metrics_page(
    request: Request,
    days: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    """The funnel, conversion, timings, sources and usage (spec section 16)."""
    # A hand-edited ?days= falls back to the default window, never a 422.
    window = int(days) if days and days.isdigit() else metrics_service.DEFAULT_WINDOW
    metrics = await metrics_service.compute(career_user.user_id, window)
    return templates.TemplateResponse(
        request=request,
        name="career/metrics.html",
        context={
            "m": metrics,
            "windows": metrics_service.WINDOWS,
            "monthly_budget": settings.career_monthly_ai_budget_usd,
            "ai_enabled": settings.career_ai_enabled,
        },
    )


@router.get("/sources", response_class=HTMLResponse)
async def sources_page(
    request: Request,
    msg: str | None = None,
    jobs: int | None = None,
    matched: int | None = None,
    error: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    message = SOURCE_MESSAGES.get(msg or "")
    if message and "{" in message[1]:
        # Only numbers and a fixed error code reach the text.
        safe_error = error if error in source_service.CHECK_ERRORS else "unknown"
        message = (
            message[0],
            message[1].format(jobs=jobs or 0, matched=matched or 0, error=safe_error),
        )
    return await _sources_page(request, career_user, message)


async def _sources_page(
    request: Request,
    career_user: ModuleUser,
    message=None,
    form_html: str | None = None,
    web_form_html: str | None = None,
):
    if form_html is None:
        form_html = await render_form_html_async(
            SourceForm, **form_options(request, SOURCES_URL)
        )
    if web_form_html is None:
        web_form_html = await render_form_html_async(
            WebSearchForm, **form_options(request, f"{SOURCES_URL}/web")
        )
    return templates.TemplateResponse(
        request=request,
        name="career/sources.html",
        context={
            "sources": await source_service.list_sources(career_user.user_id),
            "status_labels": source_service.STATUS_LABELS,
            "blocked": await _search_blocked(career_user),
            "form_html": form_html,
            "web_form_html": web_form_html,
            "scopes": web_discovery.SCOPES,
            "inbound_on": inbound_email.configured(),
            "inbound_domain": settings.career_inbound_domain,
            "inbound_prefix": inbound_email.ADDRESS_PREFIX,
            "reject_labels": {
                f"inbound_{k}": v for k, v in inbound_email.REJECT_LABELS.items()
            },
            "confirmed_email": (
                await email_service.get_status(career_user.user_id)
            ).verified,
            "new_leads": await web_discovery.count_new_leads(career_user.user_id),
            "message": message,
            "csrf_token": issue_csrf_token(request),
        },
    )


@router.post("/sources", response_class=HTMLResponse, dependencies=CAREER_POST)
async def sources_add(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    options = form_options(request, SOURCES_URL)
    result = SourceForm.validate(await request.form(), **options)
    if not result.is_valid:
        return await _sources_page(
            request, career_user, form_html=await result.render_with_errors_async()
        )
    data = result.data
    outcome, _ = await source_service.add_source(
        career_user.user_id,
        data["provider"],
        data["board_key"],
        data["company_name"],
        data["interval_minutes"],
    )
    return _see_other(f"{SOURCES_URL}?msg={outcome.value}")


async def _run_in_background(user: ModuleUser, source_id: str) -> None:
    """Run now, then assess what it queued. Errors are logged, never raised."""
    try:
        await source_service.run_source(user, source_id, trigger="manual")
        await work_queue.run_due_items(user, limit=5)
    except Exception:
        logger.exception("career source manual run failed")


@router.post("/sources/web", response_class=HTMLResponse, dependencies=CAREER_POST)
async def sources_add_web(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    result = WebSearchForm.validate(
        await request.form(), **form_options(request, f"{SOURCES_URL}/web")
    )
    if not result.is_valid:
        return await _sources_page(
            request, career_user, web_form_html=await result.render_with_errors_async()
        )
    data = result.data
    outcome, _ = await source_service.add_web_search(
        career_user.user_id,
        data["name"],
        data["query"],
        data["scope"],
        data["interval_hours"] * 60,
    )
    msg = "web_added" if outcome == source_service.AddResult.ADDED else outcome.value
    return _see_other(f"{SOURCES_URL}?msg={msg}")


@router.post("/sources/email", dependencies=CAREER_POST)
async def sources_add_email(career_user: ModuleUser = Depends(require_career)):
    if not inbound_email.configured():
        return _see_other(f"{SOURCES_URL}?msg=inbound_off")
    await inbound_email.create_source(career_user.user_id)
    return _see_other(f"{SOURCES_URL}?msg=email_added")


# Mailgun's route posts here. Public (Mailgun has no session), so it's
# authenticated by the signature, the private address and the sender check
# (inbound_email.receive). Answers are bare status codes, never redirects:
# 200 accepted, 406 refused (Mailgun doesn't retry a 406), 413 too large.
MAX_INBOUND_BYTES = 10 * 1024 * 1024


@router.post("/inbound/mailgun", include_in_schema=False)
async def inbound_mailgun(request: Request):
    if not module_enabled("career"):
        return Response(status_code=406)
    length = request.headers.get("content-length")
    if length is None or not length.isdigit() or int(length) > MAX_INBOUND_BYTES:
        return Response(status_code=413)
    try:
        form = await request.form(max_files=20, max_fields=200)
    except Exception:  # malformed multipart: nothing to retry
        return Response(status_code=406)
    received = await inbound_email.receive(form)
    if not received.accepted:
        # Reason codes only: no addresses or message content in the log.
        logger.info(f"career inbound email refused: {received.reason}")
        return Response(status_code=406)
    return Response(status_code=200)


LEADS_URL = "/career/leads"
LEAD_MESSAGES = {
    "dismissed": ("info", "Dismissed. That page won't be suggested again."),
}


@router.get("/leads", response_class=HTMLResponse)
async def leads_page(
    request: Request,
    msg: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    return templates.TemplateResponse(
        request=request,
        name="career/leads.html",
        context={
            "leads": await web_discovery.list_leads(career_user.user_id),
            "reasons": web_discovery.LEAD_REASONS,
            "message": LEAD_MESSAGES.get(msg or ""),
            "csrf_token": issue_csrf_token(request),
        },
    )


@router.post("/leads/{lead_id}/{action}", dependencies=CAREER_POST, responses=NOT_FOUND)
async def lead_action(
    lead_id: str,
    action: str,
    background: BackgroundTasks,
    career_user: ModuleUser = Depends(require_career),
):
    uid = career_user.user_id
    if action == "dismiss":
        if not await web_discovery.set_lead_state(uid, lead_id, "dismissed"):
            raise HTTPException(status_code=404)
        return _see_other(f"{LEADS_URL}?msg=dismissed")
    if action == "import":
        url = await web_discovery.lead_url(uid, lead_id)
        if url is None:
            raise HTTPException(status_code=404)
        # The same path as pasting the URL by hand: the page is fetched again
        # (with the per-hop checks) and an unreadable one is "incomplete".
        item = await prepare_import({"url": url, "source_label": "Web search lead"})
        outcome = await opportunity_service.import_opportunity(uid, item)
        await web_discovery.set_lead_state(
            uid, lead_id, "imported", outcome.opportunity_id
        )
        await _queue_assessment(career_user, outcome.opportunity_id, background)
        msg = "added" if outcome.created else "existing"
        return _see_other(f"{OPPORTUNITIES_URL}/{outcome.opportunity_id}?msg={msg}")
    raise HTTPException(status_code=404)


async def _source_set_enabled(uid: str, source_id: str, enable: bool) -> Response:
    if not await source_service.set_enabled(uid, source_id, enable):
        raise HTTPException(status_code=404)
    return _see_other(f"{SOURCES_URL}?msg={'enabled' if enable else 'disabled'}")


async def _source_enable(career_user, source_id, background) -> Response:
    return await _source_set_enabled(career_user.user_id, source_id, True)


async def _source_disable(career_user, source_id, background) -> Response:
    return await _source_set_enabled(career_user.user_id, source_id, False)


async def _source_delete(career_user, source_id, background) -> Response:
    if not await source_service.delete_source(career_user.user_id, source_id):
        raise HTTPException(status_code=404)
    return _see_other(f"{SOURCES_URL}?msg=deleted")


async def _source_run(career_user, source_id, background) -> Response:
    blocked = await _search_blocked(career_user)
    if blocked:
        return _see_other(f"{SOURCES_URL}?msg={blocked}")
    if not await source_service.make_due_now(career_user.user_id, source_id):
        raise HTTPException(status_code=404)
    background.add_task(_run_in_background, career_user, source_id)
    return _see_other(f"{SOURCES_URL}?msg=run")


async def _source_check(career_user, source_id, background) -> Response:
    blocked = await _search_blocked(career_user)
    if blocked:
        return _see_other(f"{SOURCES_URL}?msg={blocked}")
    result = await source_service.check_source(career_user.user_id, source_id)
    if not result["found"]:
        raise HTTPException(status_code=404)
    if not result["ok"]:
        return _see_other(f"{SOURCES_URL}?msg=check_failed&error={result['error']}")
    return _see_other(
        f"{SOURCES_URL}?msg=checked&jobs={result['jobs']}&matched={result['matched']}"
    )


_SOURCE_ACTIONS = {
    "enable": _source_enable,
    "disable": _source_disable,
    "delete": _source_delete,
    "run": _source_run,
    "check": _source_check,
}


@router.post(
    "/sources/{source_id}/{action}", dependencies=CAREER_POST, responses=NOT_FOUND
)
async def sources_action(
    source_id: str,
    action: str,
    background: BackgroundTasks,
    career_user: ModuleUser = Depends(require_career),
):
    handler = _SOURCE_ACTIONS.get(action)
    if handler is None:
        raise HTTPException(status_code=404)
    return await handler(career_user, source_id, background)


# --- email alerts (E7b) -----------------------------------------------------------

EMAIL_URL = "/career/email"
EMAIL_MESSAGES = {
    "code_sent": (
        "success",
        "We sent a new 6-digit code. Enter the code from the newest email: "
        "earlier codes no longer work.",
    ),
    "bad_address": ("warning", "That doesn't look like an email address."),
    "too_soon": (
        "info",
        "Nothing was sent: one email a minute. Try again in {wait} seconds.",
    ),
    "nothing_to_resend": ("info", "There's no address waiting to be confirmed."),
    "email_off": (
        "warning",
        "Email is switched off on this site (CAREER_EMAIL_ENABLED).",
    ),
    "send_failed": ("danger", "The email couldn't be sent: {error}."),
    "verified": ("success", "Address confirmed. Choose what to receive below."),
    "wrong_code": ("warning", "That code isn't right. Check it and try again."),
    "code_expired": ("warning", "That code has expired. Ask for a new one."),
    "code_locked": ("warning", "Too many wrong codes. Ask for a new one."),
    "no_code": ("info", "Enter your address first; we'll send it a code."),
    "saved": ("success", "Saved."),
    "not_verified": ("info", "Confirm your address first."),
    "test_sent": ("success", "Test email sent. Check your inbox (and spam folder)."),
    "removed": (
        "info",
        "Cleared. Enter an address to start again; no email will be sent until "
        "one is confirmed.",
    ),
    "retried": ("success", "Failed email will be tried again on the next worker pass."),
}


class EmailAddressForm(FormModel):
    address: str = Field(
        title="Email address",
        min_length=3,
        max_length=email_service.MAX_ADDRESS,
        ui_help_text="We'll send a code to confirm it. Alerts never include job details.",
    )


class EmailCodeForm(FormModel):
    code: str = Field(title="Confirmation code", min_length=6, max_length=12)


class EmailPreferencesForm(FormModel):
    alerts_enabled: bool = Field(
        True, title="Email me when there's a new high-priority match"
    )
    digest_enabled: bool = Field(False, title="Send a daily summary")
    digest_hour: int = Field(
        7, title="Daily summary hour (0-23, your time zone)", ge=0, le=23
    )
    quiet_start_hour: int | None = Field(
        None,
        title="Quiet hours start (0-23, blank for none)",
        ge=0,
        le=23,
    )
    quiet_end_hour: int | None = Field(
        None, title="Quiet hours end (0-23)", ge=0, le=23
    )
    alerts_break_quiet: bool = Field(
        False, title="High-priority alerts may arrive during quiet hours"
    )
    include_counts: bool = Field(
        False,
        title="Include counts in the email (numbers only, never job details)",
    )

    @model_validator(mode="after")
    def quiet_hours_need_both(self) -> Self:
        if (self.quiet_start_hour is None) != (self.quiet_end_hour is None):
            raise ValueError("Set both quiet hours, or neither.")
        return self


def _email_message(msg: str | None, error: str | None, wait: str | None = None):
    message = EMAIL_MESSAGES.get(msg or "")
    if message and "{error}" in message[1]:
        label = MAIL_ERROR_LABELS.get(error or "", MAIL_ERROR_LABELS["other"])
        message = (message[0], message[1].format(error=label.lower()))
    if message and "{wait}" in message[1]:
        # Only a number reaches the text.
        seconds = wait if wait and wait.isdigit() and int(wait) <= 60 else "60"
        message = (message[0], message[1].format(wait=seconds))
    return message


def _email_redirect(outcome, detail: str | None):
    """?msg= plus the wait (seconds) for too_soon or the error code otherwise."""
    if detail is None:
        return _see_other(f"{EMAIL_URL}?msg={outcome.value}")
    key = "wait" if outcome.value == "too_soon" else "error"
    return _see_other(f"{EMAIL_URL}?msg={outcome.value}&{key}={detail}")


async def _email_page(
    request: Request,
    career_user: ModuleUser,
    message=None,
    address_html: str | None = None,
    code_html: str | None = None,
    prefs_html: str | None = None,
):
    uid = career_user.user_id
    status = await email_service.get_status(uid)
    if address_html is None:
        address_html = await render_form_html_async(
            EmailAddressForm,
            form_data={"address": status.address or ""},
            **form_options(request, f"{EMAIL_URL}/address"),
        )
    if code_html is None and status.code_pending:
        code_html = await render_form_html_async(
            EmailCodeForm, **form_options(request, f"{EMAIL_URL}/verify")
        )
    if prefs_html is None and status.verified:
        prefs_html = await render_form_html_async(
            EmailPreferencesForm,
            form_data={
                "alerts_enabled": status.alerts_enabled,
                "digest_enabled": status.digest_enabled,
                "digest_hour": status.digest_hour,
                "quiet_start_hour": status.quiet_start_hour,
                "quiet_end_hour": status.quiet_end_hour,
                "alerts_break_quiet": status.alerts_break_quiet,
                "include_counts": status.include_counts,
            },
            **form_options(request, f"{EMAIL_URL}/preferences"),
        )
    return templates.TemplateResponse(
        request=request,
        name="career/email.html",
        context={
            "status": status,
            "message": message,
            "address_html": address_html,
            "code_html": code_html,
            "prefs_html": prefs_html,
            "deliveries": await email_service.recent_deliveries(uid),
            "state_labels": email_service.STATE_LABELS,
            "event_labels": email_service.EVENT_LABELS,
            "error_labels": MAIL_ERROR_LABELS,
            "email_on": settings.career_email_enabled,
            "timezone": career_user.timezone or "UTC",
            "csrf_token": issue_csrf_token(request),
        },
    )


@router.get("/email", response_class=HTMLResponse)
async def email_page(
    request: Request,
    msg: str | None = None,
    error: str | None = None,
    wait: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    return await _email_page(request, career_user, _email_message(msg, error, wait))


@router.post("/email/address", response_class=HTMLResponse, dependencies=CAREER_POST)
async def email_address(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    result = EmailAddressForm.validate(
        await request.form(), **form_options(request, f"{EMAIL_URL}/address")
    )
    if not result.is_valid:
        return await _email_page(
            request,
            career_user,
            address_html=await result.render_with_errors_async(),
        )
    outcome, error = await email_service.set_address(
        career_user.user_id, result.data["address"]
    )
    return _email_redirect(outcome, error)


@router.post("/email/verify", response_class=HTMLResponse, dependencies=CAREER_POST)
async def email_verify(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    result = EmailCodeForm.validate(
        await request.form(), **form_options(request, f"{EMAIL_URL}/verify")
    )
    if not result.is_valid:
        return await _email_page(
            request, career_user, code_html=await result.render_with_errors_async()
        )
    outcome = await email_service.verify_code(
        career_user.user_id, result.data["code"], career_user.timezone
    )
    return _see_other(f"{EMAIL_URL}?msg={outcome.value}")


@router.post(
    "/email/preferences", response_class=HTMLResponse, dependencies=CAREER_POST
)
async def email_preferences(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    result = EmailPreferencesForm.validate(
        await request.form(), **form_options(request, f"{EMAIL_URL}/preferences")
    )
    if not result.is_valid:
        return await _email_page(
            request, career_user, prefs_html=await result.render_with_errors_async()
        )
    saved = await email_service.save_preferences(
        career_user.user_id, email_service.Preferences(**result.data)
    )
    return _see_other(f"{EMAIL_URL}?msg={'saved' if saved else 'not_verified'}")


@router.post("/email/{action}", dependencies=CAREER_POST, responses=NOT_FOUND)
async def email_action(action: str, career_user: ModuleUser = Depends(require_career)):
    uid = career_user.user_id
    if action == "test":
        return _email_redirect(*await email_service.send_test(uid))
    if action == "resend":
        return _email_redirect(*await email_service.resend_code(uid))
    if action == "remove":
        await email_service.remove_address(uid)
        return _see_other(f"{EMAIL_URL}?msg=removed")
    if action == "retry":
        await email_service.retry_failed(uid)
        return _see_other(f"{EMAIL_URL}?msg=retried")
    raise HTTPException(status_code=404)


# --- fit gaps (E9a-E9e, docs/career/E9_RESUME_GAPS.md) ---------------------------

GAPS_URL = "/career/gaps"
GAP_KEY = re.compile(r"^[0-9a-f]{64}$")
GAP_MESSAGES = {
    "have_it": (
        "success",
        "Marked as experience you have. Add it to your profile below, so "
        "assessments can credit it.",
    ),
    "fact_added": (
        "success",
        "Added to your profile draft. Approve the draft on the Profile page, "
        "then re-assess the jobs here.",
    ),
    "fact_no_profile": (
        "warning",
        "Add an employment record to your profile first: the fact goes under one.",
    ),
    "fact_wizard_open": (
        "warning",
        "Your profile is being edited. Finish or discard that edit first, so "
        "this doesn't overwrite it.",
    ),
    "fact_bad_role": ("warning", "Pick one of your employment records."),
    "fact_empty": ("warning", "Write what you did."),
    "fact_duplicate": ("info", "That fact is already under this role."),
    "reassess_none": ("info", "No jobs picked, or none could be queued."),
    "partial": (
        "info",
        "Marked as partly there. Add what you have to your profile below; it "
        "also stays on your learning list.",
    ),
    "answer_empty": ("warning", "Write your answer first."),
    "answer_saved": ("success", "Answer saved."),
    "answer_analyzed": ("success", "Reviewed. The suggestions are under your answer."),
    "answer_invalid": (
        "warning",
        "The AI's review didn't follow the rules, so it was thrown away. Your "
        "answer is saved; try again.",
    ),
    "answer_api_error": (
        "warning",
        "The AI service failed. Your answer is saved; try again later.",
    ),
    "answer_timeout": (
        "warning",
        "The review timed out (it may still have been billed). Your answer is saved.",
    ),
    "real_gap": ("info", "Moved to your learning list."),
    "not_relevant": (
        "info",
        "Hidden. It comes back if a newer assessment still finds it.",
    ),
    "open": ("info", "Moved back to open."),
    "merge": ("success", "Merged."),
    "ungroup": ("info", "Taken out of the theme."),
    "rename": ("success", "Renamed."),
    "group_started": (
        "info",
        "Grouping started. Reload this page in a minute to see the themes.",
    ),
    "group_busy": ("warning", "A grouping run is already going."),
    "group_nothing": ("info", "No loose gaps to group."),
}
GAP_STATUS_LABELS = {
    "have_it": "I have this",
    "partial": "Partly",
    "real_gap": "Real gap",
    "not_relevant": "Not relevant",
    "open": "Reopen",
}
GAP_RUN_LABELS = {
    "running": "running",
    "succeeded": "done",
    "refused": "refused by the AI budget or settings",
    "invalid_output": "the model's answer didn't follow the rules, nothing changed",
    "api_error": "the AI service failed",
    "timeout": "timed out (may have been billed)",
    "failed": "failed",
}


@router.get("/gaps", response_class=HTMLResponse)
async def gaps_page(
    request: Request,
    msg: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    uid = career_user.user_id
    report = await gap_service.gap_report(uid)
    given = gap_service.grouping_input(report)
    estimate = gap_service.estimate_micros(len(given.payload))
    run = await gap_service.last_run(uid)
    state = await profile_store.get_state(uid)
    assess = await gap_facts.estimate_micros(uid)
    resume = await gap_resume.default_resume(uid)
    coach = gap_coaching.estimate_micros(len(resume.extracted_text) if resume else 0)
    message = GAP_MESSAGES.get(msg or "")
    refused = msg[8:] if msg and msg.startswith("refused_") else ""
    if refused in {r.value for r in Refusal}:
        message = ("warning", f"Not reviewed: {REFUSAL_MESSAGES[Refusal(refused)]}")
    if msg and msg.startswith("reassess_") and msg[9:].isdigit():
        count = int(msg[9:])
        message = (
            "success",
            f"Queued {count} job{'s' if count != 1 else ''} for assessment. "
            "Reload this page when they're done.",
        )
    return templates.TemplateResponse(
        request=request,
        name="career/gaps.html",
        context={
            "report": report,
            "have_it": await gap_facts.have_it_views(uid, report),
            "roles": gap_facts.roles(state.draft or state.active),
            "profile_editing": state.wizard_state is not None,
            "assess_usd": None if assess is None else assess / 1_000_000,
            "loose": len(given.gaps),
            "estimate_usd": None if estimate is None else estimate / 1_000_000,
            "ai_on": settings.career_ai_enabled,
            "coach_usd": None if coach is None else coach / 1_000_000,
            "resume_label": resume.version_label if resume else None,
            "answer_max": gap_coaching.ANSWER_MAX,
            "verdict_status": gap_coaching.VERDICTS,
            "answer_hash": gap_coaching.answer_hash,
            "last_run": run,
            "run_labels": GAP_RUN_LABELS,
            "status_labels": GAP_STATUS_LABELS,
            "message": message,
            "csrf_token": issue_csrf_token(request),
        },
    )


def _float_or_none(value) -> float | None:
    try:
        number = float(value) if isinstance(value, str) and value.strip() else None
    except ValueError:
        return None
    return number if number is not None and math.isfinite(number) else None


@router.post("/gaps/{key}/fact", dependencies=CAREER_POST, responses=NOT_FOUND)
async def gap_add_fact(
    request: Request,
    key: str,
    career_user: ModuleUser = Depends(require_career),
):
    """I have this: one owner-confirmed fact into the profile draft (E9c)."""
    uid = career_user.user_id
    if not GAP_KEY.fullmatch(key):
        raise HTTPException(status_code=404)
    form = await request.form()
    role, statement, unit = (form.get(n) for n in ("role", "statement", "metric_unit"))
    outcome = await gap_facts.add_fact(
        uid,
        await gap_service.gap_report(uid),
        key,
        int(role) if isinstance(role, str) and role.isdigit() else -1,
        statement if isinstance(statement, str) else "",
        _float_or_none(form.get("metric_value")),
        unit if isinstance(unit, str) else None,
    )
    if outcome is gap_facts.AddOutcome.NOT_FOUND:
        raise HTTPException(status_code=404)
    return _see_other(f"{GAPS_URL}?msg={outcome.value}")


@router.post("/gaps/{key}/reassess", dependencies=CAREER_POST, responses=NOT_FOUND)
async def gap_reassess(
    request: Request,
    key: str,
    background: BackgroundTasks,
    career_user: ModuleUser = Depends(require_career),
):
    """Re-assess the jobs the owner picked from a have_it theme (E9c)."""
    uid = career_user.user_id
    if not GAP_KEY.fullmatch(key):
        raise HTTPException(status_code=404)
    form = await request.form()
    picked = [v for v in form.getlist("job") if isinstance(v, str)]
    queued = await gap_facts.reassess(
        uid, await gap_service.gap_report(uid), key, picked
    )
    if queued is None:
        raise HTTPException(status_code=404)
    if not queued:
        return _see_other(f"{GAPS_URL}?msg=reassess_none")
    background.add_task(work_queue.run_due_items, career_user)
    return _see_other(f"{GAPS_URL}?msg=reassess_{queued}")


FACT_ID = re.compile(r"^f-[0-9a-f]{8}$")
RESUME_CHECK_MESSAGES = {
    "on": ("success", "Marked as on your résumé."),
    "off": ("info", "Back on the worklist."),
}


@router.get("/gaps/resume", response_class=HTMLResponse)
async def gaps_resume_page(
    request: Request,
    msg: str | None = None,
    career_user: ModuleUser = Depends(require_career),
):
    """Facts from gap review that the default résumé doesn't show yet (E9d)."""
    uid = career_user.user_id
    report = await gap_service.gap_report(uid)
    return templates.TemplateResponse(
        request=request,
        name="career/gaps_resume.html",
        context={
            "worklist": await gap_resume.worklist(uid, report),
            "message": RESUME_CHECK_MESSAGES.get(msg or ""),
            "csrf_token": issue_csrf_token(request),
        },
    )


@router.post(
    "/gaps/resume/{fact_id}/{action}", dependencies=CAREER_POST, responses=NOT_FOUND
)
async def gaps_resume_override(
    fact_id: str,
    action: str,
    career_user: ModuleUser = Depends(require_career),
):
    """on: "it's there, worded differently"; off: undo that."""
    if not FACT_ID.fullmatch(fact_id) or action not in ("on", "off"):
        raise HTTPException(status_code=404)
    if not await gap_resume.set_override(career_user.user_id, fact_id, action == "on"):
        raise HTTPException(status_code=404)
    return _see_other(f"{GAPS_URL}/resume?msg={action}")


@router.get("/gaps/learning", response_class=HTMLResponse)
async def gaps_learning_page(
    request: Request,
    career_user: ModuleUser = Depends(require_career),
):
    """Real gaps, most-asked-for first (E9d)."""
    report = await gap_service.gap_report(career_user.user_id)
    return templates.TemplateResponse(
        request=request,
        name="career/gaps_learning.html",
        context={"gaps": report.with_status(*gap_service.TO_LEARN)},
    )


@router.post("/gaps/group", dependencies=CAREER_POST)
async def gaps_group(
    background: BackgroundTasks,
    career_user: ModuleUser = Depends(require_career),
):
    uid = career_user.user_id
    if not gap_service.grouping_input(await gap_service.gap_report(uid)).gaps:
        return _see_other(f"{GAPS_URL}?msg=group_nothing")
    run_id = await gap_service.start_run(uid)
    if run_id is None:
        return _see_other(f"{GAPS_URL}?msg=group_busy")
    background.add_task(gap_service.run_grouping, career_user, run_id)
    return _see_other(f"{GAPS_URL}?msg=group_started")


@router.post("/gaps/{key}/answer", dependencies=CAREER_POST, responses=NOT_FOUND)
async def gap_answer(
    request: Request,
    key: str,
    career_user: ModuleUser = Depends(require_career),
):
    """Saves the owner's own answer on a gap and, if asked, has it reviewed (E9e)."""
    if not GAP_KEY.fullmatch(key):
        raise HTTPException(status_code=404)
    form = await request.form()
    answer = form.get("answer")
    outcome = await gap_coaching.submit(
        career_user,
        key,
        answer if isinstance(answer, str) else None,
        analyze=form.get("do") == "analyze",
    )
    if outcome == gap_coaching.Outcome.NOT_FOUND:
        raise HTTPException(status_code=404)
    return _see_other(f"{GAPS_URL}?msg={outcome}#gap-{key[:16]}")


async def _gap_edit(uid: str, key: str, action: str, form) -> bool:
    """merge / ungroup / rename; False when there is no such gap or theme."""
    if action == "ungroup":
        return await gap_service.ungroup(uid, key)
    value = form.get("target" if action == "merge" else "label")
    if not isinstance(value, str):
        return False
    if action == "merge":
        return GAP_KEY.fullmatch(value) is not None and await gap_service.merge(
            uid, key, value
        )
    return await gap_service.rename(uid, key, value)


@router.post("/gaps/{key}/{action}", dependencies=CAREER_POST, responses=NOT_FOUND)
async def gap_action(
    request: Request,
    key: str,
    action: str,
    career_user: ModuleUser = Depends(require_career),
):
    uid = career_user.user_id
    edits = ("merge", "ungroup", "rename")
    if not GAP_KEY.fullmatch(key) or action not in (*gap_service.STATUSES, *edits):
        raise HTTPException(status_code=404)
    form = await request.form()
    if action in edits:
        done = await _gap_edit(uid, key, action, form)
    else:
        note = form.get("note")
        done = await gap_service.set_status(
            uid, key, action, note if isinstance(note, str) else None
        )
    if not done:
        raise HTTPException(status_code=404)
    return _see_other(f"{GAPS_URL}?msg={action}")
