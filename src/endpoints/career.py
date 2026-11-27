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
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from loguru import logger
from pydantic_schemaforms import Field, FormModel, render_form_html_async

from ..functions.career import policy_forms, profile_forms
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
from ..functions.career.seed_import import MAX_IMPORT_CHARS, SeedImportError
from ..functions.career.versioned_store import DocumentState, VersionedStore
from ..functions.csrf import issue_csrf_token, require_csrf
from ..functions.module_access import ModuleUser, require_module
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
