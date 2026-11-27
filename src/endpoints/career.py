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

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal, Self

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from loguru import logger
from pydantic import model_validator
from pydantic_schemaforms import (
    Field,
    FormModel,
    UploadedFile,
    render_form_html_async,
)

from ..functions.career import (
    opportunity_service,
    policy_forms,
    profile_forms,
    resume_service,
    review_service,
    work_queue,
)
from ..functions.career.forms import form_options
from ..functions.career.job_text import (
    MAX_DESCRIPTION_CHARS,
    build_description,
    text_to_paragraphs,
)
from ..functions.career.job_urls import MAX_URL_CHARS, canonical_url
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
from ..functions.module_access import ModuleUser, require_module
from ..functions.resume_text import ResumeReadError
from ..resources import templates
from ..settings import settings

router = APIRouter()
require_career = require_module("career")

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


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def career_dashboard(
    request: Request, career_user: ModuleUser = Depends(require_career)
):
    documents = [
        (kind, await kind.store.get_state(career_user.user_id))
        for kind in (PROFILE, POLICY)
    ]
    return templates.TemplateResponse(
        request=request,
        name="career/dashboard.html",
        context={
            "ai_enabled": settings.career_ai_enabled,
            "search_enabled": settings.career_search_enabled,
            "documents": documents,
            "opportunities": await opportunity_service.list_opportunities(
                career_user.user_id, limit=5
            ),
            "alerts": await review_service.unread_alerts(career_user.user_id),
            "csrf_token": issue_csrf_token(request),
            "resumes": [
                r
                for r in await resume_service.list_resumes(career_user.user_id)
                if r.approved_at and not r.retired_at
            ],
        },
    )


def _add_document_routes(kind: DocumentKind) -> None:
    edit_url = f"{kind.url}/edit"
    import_url = f"{kind.url}/import"

    def display(document) -> str:
        return kind.form.render_display(
            kind.to_form(document), framework="bootstrap", layout="wizard"
        )

    def page(request: Request, template: str, **context):
        return templates.TemplateResponse(
            request=request,
            name=f"career/{template}",
            context={"kind": kind, **context},
        )

    def wizard_options(request: Request) -> dict:
        return form_options(request, edit_url, **kind.wizard_options)

    async def show(
        request: Request,
        msg: str | None = None,
        career_user: ModuleUser = Depends(require_career),
    ):
        state = await kind.store.get_state(career_user.user_id)
        return page(
            request,
            "document.html",
            state=state,
            versions=await kind.store.list_versions(career_user.user_id),
            draft_html=display(state.draft) if state.draft else None,
            active_html=display(state.active) if state.active else None,
            message=DOCUMENT_MESSAGES.get(msg or ""),
            csrf_token=issue_csrf_token(request),
        )

    async def edit(request: Request, career_user: ModuleUser = Depends(require_career)):
        state = await kind.store.get_state(career_user.user_id)
        start = state.draft or state.active
        start_data = kind.to_form(start) if start else None
        options = wizard_options(request)
        try:
            form_html = await render_form_html_async(
                kind.form, form_data=start_data, draft=state.wizard_state, **options
            )
        except ValueError:
            # The saved steps no longer fit the form (it changed in a
            # release). Start again from the draft or approved version.
            logger.warning(
                f"career {kind.slug} wizard state discarded: no longer valid"
            )
            await kind.store.clear_wizard_state(career_user.user_id)
            form_html = await render_form_html_async(
                kind.form, form_data=start_data, **options
            )
        return page(request, "document_edit.html", form_html=form_html)

    async def edit_step(
        request: Request, career_user: ModuleUser = Depends(require_career)
    ):
        state = await kind.store.get_state(career_user.user_id)
        start = state.draft or state.active
        options = wizard_options(request)
        try:
            result = kind.form.validate_step(
                await request.form(), draft=state.wizard_state, **options
            )
        except ValueError:
            await kind.store.clear_wizard_state(career_user.user_id)
            return _see_other(edit_url)

        if result.is_complete:
            await kind.store.save_draft(
                career_user.user_id, kind.from_form(result.data, state)
            )
            return _see_other(f"{kind.url}?msg=saved")
        if result.is_valid:
            await kind.store.save_wizard_state(career_user.user_id, result.draft)
        form_html = await result.render_async(
            data=kind.to_form(start) if start else None
        )
        return page(request, "document_edit.html", form_html=form_html)

    async def approve(
        request: Request, career_user: ModuleUser = Depends(require_career)
    ):
        expected = (await request.form()).get("draft_hash")
        outcome, _ = await kind.store.approve_draft(
            career_user.user_id, expected if isinstance(expected, str) else ""
        )
        return _see_other(f"{kind.url}?msg={outcome.value}")

    async def discard(
        request: Request, career_user: ModuleUser = Depends(require_career)
    ):
        await kind.store.discard_draft(career_user.user_id)
        return _see_other(f"{kind.url}?msg=discarded")

    def import_options(request: Request) -> dict:
        return form_options(request, import_url)

    async def import_page(
        request: Request, career_user: ModuleUser = Depends(require_career)
    ):
        form_html = await render_form_html_async(
            SeedImportForm, **import_options(request)
        )
        return page(request, "document_import.html", form_html=form_html)

    async def import_submit(
        request: Request, career_user: ModuleUser = Depends(require_career)
    ):
        options = import_options(request)
        result = SeedImportForm.validate(await request.form(), **options)
        if not result.is_valid:
            form_html = await result.render_with_errors_async()
            return page(request, "document_import.html", form_html=form_html)

        state = await kind.store.get_state(career_user.user_id)
        error = None
        if state.editing and not result.data["replace_draft"]:
            error = "You already have a draft. Tick 'Replace my current draft' to overwrite it."
        else:
            try:
                document = kind.from_seed(result.data["seed_text"], state)
            except SeedImportError as exc:
                error = str(exc)
        if error:
            # Re-render with the pasted text kept, so a fix doesn't mean
            # pasting it again.
            form_html = await render_form_html_async(
                SeedImportForm,
                form_data=result.data,
                errors={"seed_text": error},
                **options,
            )
            return page(request, "document_import.html", form_html=form_html)

        await kind.store.save_draft(career_user.user_id, document)
        return _see_other(f"{kind.url}?msg=imported")

    csrf = [Depends(require_csrf)]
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
    dependencies=[Depends(_refuse_oversized), Depends(require_csrf)],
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


@router.get("/resumes/{resume_id}", response_class=HTMLResponse)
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


@router.get("/resumes/{resume_id}/download")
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


@router.post("/resumes/{resume_id}/{action}", dependencies=[Depends(require_csrf)])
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


async def _list_context(request: Request, user_id: str, **params) -> dict:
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
        request, career_user.user_id,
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
        request, career_user.user_id,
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
    dependencies=[Depends(require_csrf)],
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


@router.get("/opportunities/{opportunity_id}", response_class=HTMLResponse)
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
    if detail.row.completeness != "complete":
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
    )


@router.post(
    "/opportunities/{opportunity_id}/description",
    response_class=HTMLResponse,
    dependencies=[Depends(require_csrf)],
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
    "/opportunities/{opportunity_id}/assess", dependencies=[Depends(require_csrf)]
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
    if status.state == "dead_letter":
        return "The assessment failed after several tries. Try again with Assess."
    try:
        return REFUSAL_MESSAGES[Refusal(status.last_error_code)]
    except ValueError:
        pass
    if status.state == "retry_wait":
        return "The last attempt failed; it will be retried."
    return "Waiting to be assessed."


@router.post(
    "/opportunities/{opportunity_id}/review", dependencies=[Depends(require_csrf)]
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
    return _see_other(f"{OPPORTUNITIES_URL}/{opportunity_id}?msg=r_{result.value}")


@router.post("/alerts/read", dependencies=[Depends(require_csrf)])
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
