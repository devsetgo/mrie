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
from typing import Any, Self

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from loguru import logger
from pydantic import model_validator
from pydantic_schemaforms import (
    Field,
    FormModel,
    UploadedFile,
    render_form_html_async,
)

from ..functions.career import policy_forms, profile_forms, resume_service
from ..functions.career.forms import form_options
from ..functions.career.policy_domain import policy_from_form, policy_to_form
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
