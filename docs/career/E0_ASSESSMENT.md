# Career module — E0 assessment

**Date:** 2026-11-26 · **Branch inspected:** `dev` @ `b2166d5` (version 2026.11.21-002)
**Scope:** E0 only: assessment and plan, no implementation code. All checks below used
synthetic data. No production access, no live API calls.

## 1. Baseline

| Check | Result |
|---|---|
| `make test` (pre-commit + pytest -n auto) | **415 passed**, exit 0, 47 s. 10 warnings (SQLite `cache` URI arg, one `utcnow()` deprecation in a test) |
| `alembic upgrade head` + `alembic check` on a fresh file DB | Clean: "No new upgrade operations detected". One revision (`93c7e052d8d6_sqlite_baseline`) |
| Python | 3.14.10 (matches `>=3.14`) |
| Pins checked | fastapi 0.165.0, pydantic 2.14.4, openai 3.57.0, SQLAlchemy 2.1.9, devsetgo-lib 2026.10.24.1 |

## 2. Spec vs. current code

Most of the spec's description of the codebase (section 2.1) is accurate. Differences that matter:

| # | Area | Spec assumes | Actual | Proposed change |
|---|---|---|---|---|
| D1 | **CSRF** | "library or project CSRF token verified server-side" | **No CSRF tokens anywhere.** Mutations rely on POST + `SameSite` (default `Lax` in `settings.py`, `Strict` in `deploy/.env.pre-prd` and `.env.sample`) | Add a small `src/functions/csrf.py` (session token, `hmac.compare_digest`). Use it on `/career` only. Retrofitting Notes/Links is a separate decision |
| D2 | **SchemaForms + CSP** | Works under the nonce CSP | Rendered forms contain **1–2 inline `<script>` blocks with no nonce** (~30 KB JS for a nested form). The library has no nonce option. Under `CSP_ENFORCE=True` they'd be blocked | See section 3 |
| D3 | **SchemaForms HTML comments** | — | `include_html_markers` defaults to `True`, which emits `<!--- Start/End -->` comments. That breaks the repo's "no HTML comments" rule | Adapter always passes `include_html_markers=False` |
| D4 | **Conditional fields** | `show_when` validates | `show_when` is visual only: `mode="url"` with an empty URL **validated successfully** in the spike | Every conditional requirement needs a `@model_validator`. The spec already says "validate conditional fields on server"; it's just a known trap |
| D5 | **Notifications** | Existing in-app notification UI | `Notifications` is **write-only**: notes write rows, and no template or route reads them. Its schema is note-specific (`note_id`) | Option B: a separate `career_notification_outbox` shown on the career dashboard. Leave `Notifications` alone |
| D6 | **Résumé extraction** | Reuse | `resume_text.py` reuses fine, but **silently truncates** to 20,000 chars and the first 15 PDF pages. The spec forbids silent truncation | Career import calls the extractor and records `truncated=True` when the cap is hit, so the draft is marked partial. No change to the About flow |
| D7 | **Encryption** | Authenticated encryption | `encrypt.py` is Fernet (AES-128-CBC + HMAC, so authenticated) keyed from PHRASE/SALT. It's **text only** (`str`), with no key version | Add `encrypt_bytes`/`decrypt_bytes` beside the existing functions, same key. Add a `key_version` column (default 1) on career encrypted columns so a separate key can be introduced later without guessing |
| D8 | **Transactions** | Atomic upserts, leases | `db_ops` methods each commit on their own. `async_db.get_db_session()` is available for explicit multi-statement transactions | Career repository uses `get_db_session()` + `sqlalchemy.dialects.sqlite.insert(...).on_conflict_do_nothing/update` for upserts and conditional `UPDATE ... WHERE lease_expires_at < now` for leases. Simple reads stay on `db_ops` |
| D9 | **Analytics** | "exclude career pages from external analytics" | `base_app.html` loads Plausible on **every** authenticated page when configured | Skip the Plausible tag when the path starts with `/career`. It only ever sees URLs, but job IDs and page names still say "job search" |
| D10 | **Upload size** | 10 MiB proposed | About uploads cap at 5 MB | Use 5 MB for résumés too (a résumé is never 10 MB). One limit, one proxy setting |
| D11 | **AI SDK** | `responses.parse` with Pydantic | Confirmed in openai 3.57: `responses.parse(text_format=Model, store=False, ...)` exists. Existing features use Chat Completions; leave them | Career uses the Responses API in its own module. `CAREER_QUALIFICATION_MODEL` has **no default** (the shared `openai_model` is `gpt-5-nano`, too small for qualification). Web search tool: verify in E5, mocked tests only until then |

## 3. SchemaForms integration

**Package:** `pydantic-schemaforms==26.4.6` (latest on PyPI, MIT). Requires `pydantic>=2.13,<3` ✓ and
`pydantic-extra-types[all]>=2.11`. 2.11.1 is installed, but the `[all]` extra pulls in extra
packages (phonenumbers, pycountry, pendulum, semver, ulid…) into the production image. That's
acceptable but worth knowing.

**Spike results** (installed to a scratch directory, not the container Python):

- Nested sub-forms, repeating lists (`list[Employment]` → `list[Accomplishment]`), wizard with
  `save_steps`, and `csrf_mode="required-provider"` all render.
- Nested validation errors come back correctly shaped:
  `{'jobs': {0: {'title': ..., 'start': ...}}}`.
- No inline event handlers (`onclick=`), no `eval`/`new Function`, no external URLs.
  `<style>` blocks are fine (`style-src 'unsafe-inline'` is already allowed).
- **Blocker for enforced CSP:** un-nonced inline `<script>` (D2).

**Options for D2:**

| Option | Work | Risk |
|---|---|---|
| **A. MRIE adapter adds the nonce** (recommended now): `career/forms.py::render()` calls the library, then rewrites bare `<script>` → `<script nonce="…">` in the library's trusted output. Tested by asserting every `<script` in rendered career pages carries the request nonce | ~20 lines + tests | A library change to `<script type=…>` could slip past. The test catches that |
| **B. Upstream `script_nonce=` option** in pydantic-schemaforms (same devsetgo org) | Small library PR + release | Needs a library release. Swap A for B once it ships |
| C. Move the JS to a static file | Library doesn't expose it separately | Not available without editing the library, which its own rules forbid |

Recommend **A now, B as a follow-up**. Form rendering uses `framework="bootstrap"`. MDB's CSS is
Bootstrap-based and the Bootstrap 5.3.3 JS bundle is already loaded, so no extra assets. The
visual fit gets checked on the first real page in E1.

**Adapter contract** (`src/functions/career/forms.py`): one `RENDER_OPTIONS` builder taking the
request. It sets `framework="bootstrap"`, `include_html_markers=False`, `autosave=False`,
`csrf_mode="required-provider"` with the session token, no framework assets, and the nonce
rewrite. Routes pass the same options to `validate()`/`validate_step()`.

## 4. Plan: E1–E7 as small PRs

Each PR is a vertical slice on a feature branch off `dev`, behind `CAREER_ENABLED=False`, with
synthetic fixtures only. "Done" = tests pass, `alembic check` clean, a manual smoke test under
passkey login with CSP enforced locally.

### Release A (manual MVP)

| PR | Content | Migration | FR / AC |
|---|---|---|---|
| **E1a** Foundation | Settings (`CAREER_ENABLED`, `CAREER_AI_ENABLED`, `CAREER_SEARCH_ENABLED`, all default False; added to `.env.sample` + `deploy/.env.pre-prd`). `src/endpoints/career.py` router with `Depends(check_login)` mounted only when enabled (404 otherwise). `csrf.py`. SchemaForms adapter (nonce, markers, CSRF). Sidebar section in `base_app.html` behind the flag. Plausible skipped on `/career`. Empty dashboard | none | FR-01; AC-01, 02, 04, 07 (adapter), 31 |
| **E1b** Profile ✓ (section 11) | `career_profiles` + `career_profile_versions`. Profile `FormModel` (employment → repeating facts, education, leadership/finance nullable, work authorization statement). Draft saved encrypted server-side (`save_steps` wizard). Approve → immutable version with content hash. Paste-text import into a draft (no AI yet) | 1 | FR-02; AC-05 (manual part), 07, 32 |
| **E1c** Search policy ✓ (section 12) | `career_policies` + versions. Policy form (regions/tiers, work modes, compensation floor nullable, weights validated to 100, exclusions, degree policy). Approve → version | 1 | FR-02 (policy half); AC-18 (weight validation) |
| **E1d** Résumé library ✓ (section 13) | `career_resumes`. `encrypt_bytes`. Upload (PDF/DOCX/paste, 5 MB, type sniffing), extract text with truncation flag, approve/default, private download (`attachment`, `no-store`, safe filename) | 1 | FR-03; AC-06, 32 |
| **E2a** Opportunity import ✓ (section 14) | `career_companies`, `career_opportunities`, `career_opportunity_sources`, `career_job_snapshots`. Manual paste/URL import via `page_fetch` (guarded). Normalization, paragraph evidence IDs, URL canonicalization, identity precedence (a)–(c) with upsert. Incomplete state on fetch failure | 1 | FR-04; AC-08, 09, 10, 13, 21 |
| **E2b** Qualification ✓ (sections 15–16) | `career_work_items`, `career_assessments`. Output Pydantic schema (strict, `extra='forbid'`), prompt v1 in repo, `responses.parse` behind `CAREER_AI_ENABLED`. Evidence-ID validation, deterministic eligibility, fit/coverage formula, priority tiers. Best-effort immediate run after commit; work item stays pending if it fails. **`career_usage_ledger`, `career_accounts` and the `reserve()` spend gate (section 10)**: no paid call without a ledger row. All tests mock the client | 1 | FR-05; AC-15–20, 38, 39 |
| **E2c** Profile AI import | Optional structured extraction of a résumé into a draft (facts tagged `imported`) | none | FR-02; AC-05 |
| **E3a** Review + dashboard ✓ (section 17) | Opportunity list/filters/fragment pagination, detail page with evidence, shortlist/dismiss/reopen with reason, career outbox rows shown on dashboard | 1 (outbox) | FR-06; AC-12, 40 |
| **E3b** Applications ✓ (section 18) | `career_applications`, `career_events`. Record application (exact résumé version), stage transitions with events, follow-up dates | 1 | FR-07; AC-26, 37 |
| **E3c** Export + release A ✓ (section 19) | JSON export (in memory, authenticated, no-store). Docs (`CLAUDE.md` career section, `PROJECT_STATUS.md`). File-DB upgrade test on a copy | none | FR-16 core; AC-33, 35, 36 |

### Release B (automation), planned after A is in use

| PR | Content | FR / AC |
|---|---|---|
| **E4** Worker | `python -m src.functions.career.worker` CLI (`--dry-run`, `--process`, `--max-runtime`, `--max-items`), schema check like `startup_event`, `career_search_sources`/`runs`/`usage_ledger`, leases with fencing token, budget reservation, host timer example in `deploy/` | FR-08; AC-22–24, 27 |
| **E5** Discovery | OpenAI web search adapter (generic queries only), leads stored unverified until fetched; optional Gmail label adapter | FR-09/10; AC-28, 30 |
| **E6** ATS feeds | Company registry; Greenhouse/Lever/Ashby adapters with allowlisted hosts and validated board keys; closure/miss logic | FR-11/13; AC-11, 14, 29 |
| **E7** Alerts + metrics | Outbox delivery, digests, source health, funnel metrics page | FR-12/14; AC-25, 34 |

**Dependencies:** E1a → everything. E1b + E1c → E2b (qualification needs approved versions).
E1d → E3b (application references a résumé version). E2a → E2b → E3a. E4 needs E2b's work items.

## 5. Owner decisions (answered 2026-11-26)

1. **CSP:** adapter nonce rewrite now (option A). The owner adds `script_nonce` to
   pydantic-schemaforms (option B, spec in `SCHEMAFORMS_CHANGES.md`), and MRIE switches to it once released.
2. **CSRF:** career routes first. Notes/Links/About are retrofitted in separate PRs, **before release**.
3. **Encryption:** same rules as Notes (PHRASE/SALT Fernet key), with `key_version` columns.
   The owner must be able to **extract decrypted career data** (FR-16 export, E3c). Note:
   mrie has no Notes export today, only CSV import.
4. **Docs:** this folder (`docs/career/`) is committed. The private profile seed stays in
   the gitignored `career_module/` folder.
5. **Branch:** `feature/career`, created from `dev` after fast-forwarding `dev` to `main`
   (main was one merge commit ahead; no rebase needed).
6. **Dependency:** `pydantic-schemaforms==26.4.6` added to `requirements/prd.txt`.
   Converting the site's other forms to SchemaForms is tracked separately, in other PRs.

Not needed until later: qualification model ID and OpenAI budget (E2b), host scheduler access (E4), mailbox/OAuth (E5), notification channel (E7).

## 6. Risks

- **Scope.** The spec is a large program. Release A alone is ~10 PRs. The job search benefits from
  E2a + E2b + E3b soonest; consider trimming E1b's wizard to a single long form if it slows that down.
- **SchemaForms in MDB shell:** Bootstrap classes under MDB CSS may look slightly off. Cosmetic only.
- **SQLite concurrency** for leases is only provable with a file DB and two processes. E4 tests need that, not the in-memory driver.
- **Model choice/cost** is unverified until the owner picks a model; all CI tests mock the API.

## 7. Per-user isolation (owner requirement, 2026-11-27)

The owner is the only user today, but the module must be usable by other people later, with
each user's data kept apart. The spec lists "multi-tenant SaaS" as a non-goal. That still
holds: there are no organisations, billing or shared workspaces. What's required is that
every career row belongs to exactly one user and no other user can read it.

| # | Decision | Why |
|---|---|---|
| I1 | **`user_id` on every career table**, including the child tables the spec scopes only through a parent (`*_versions`, `career_opportunity_sources`, `career_job_snapshots`, `career_assessments`, `career_events`, `career_search_runs`). `NOT NULL`, FK to `users.pkid`, indexed. Unique constraints start with `user_id` | Every query can filter on `user_id` directly. A forgotten join can't leak another user's rows |
| I2 | **The user ID comes only from the session.** The router dependency returns a `ModuleUser`; repository functions take `user_id` as a required argument. Nothing reads a row by `pkid` alone. Another user's row returns **404**, the same as a missing row | Doesn't confirm that someone else's ID exists |
| I3 | **No admin bypass.** `web_links.py` lets `is_admin` read any user's link; career must not copy that. Admin means "manages invites and access", not "reads other users' data" | The owner is admin, and invited users need to trust that |
| I4 | **Module access in `users.roles`** (JSON, already on the table): `{"career": true}`. `require_module("career")` reads the user row on every request, so revoking access takes effect at once. The admin always has access. Module disabled or no access → 404 | An invite then only has to set roles. Nothing to migrate |
| I5 | **Nothing shared between users** in Release A, companies and job postings included. No cross-user dedupe of postings | A shared catalogue would show one user which companies another is looking at |
| I6 | **One encryption key for all users** (PHRASE/SALT, as Notes). Isolation is enforced by the app, not by cryptography: whoever runs the server can decrypt everyone's data. Invitees must be told that. `key_version` leaves room for per-user keys later | Per-user keys need key management the site doesn't have |
| I7 | **AI cost and the worker (E4+)**: budgets and `career_usage_ledger` are per user, plus a global cap. The worker takes work fairly across users, and one model call never mixes two users' data | One user can't spend the shared budget or see another's profile in a prompt |
| I8 | **Export and deletion are per user.** Export holds only the requester's rows. Deleting a user purges their career rows explicitly, in one transaction | The spec soft-retires by default, so `CASCADE` alone isn't enough |
| I9 | **Tests**: `tests/helpers.py::login_as(client, user_id)` signs a session for any user. Every career route that takes an ID gets a two-user test: user B gets 404 on user A's IDs, and A's rows never appear in B's lists | Proves I1–I3 on every route, not just once |

## 8. Invites (follow-up, separate PRs)

Not part of the career release. These are the prerequisites in today's code:

- **Login is single-admin.** `users.py` only lets `settings.admin_user` register or log in,
  and every login sets `session["is_admin"] = True`. Invites need login for any active user
  with a passkey (find the user from the credential), with `is_admin` read from the row.
- **The Links admin bypass** (`web_links.py`, the two `not user_info.get("is_admin")` checks) must go,
  and Notes, note metrics, notifications, CSV imports and the AI background tasks need an audit
  that every query filters on `user_id`.
- **The About page** stays a single, admin-only page.
- **Notes access**: gate it with `require_module("notes")` too. The admin keeps access, so
  current behaviour doesn't change.

Sketch: a `user_invites` table (SHA-256 of the token only, never the token; label; modules
granted; `expires_at`; `used_at`; `created_by`). An admin page creates and revokes invites. The
invite link opens passkey registration, which creates a new `users` row with the invite's roles.
Each invite works once, expires soon and is rate-limited. The admin's own
`REGISTRATION_BOOTSTRAP_TOKEN` flow doesn't change.

## 9. Changes since the E0 review

- **pydantic-schemaforms 26.4.7** ships CSP nonces, through a different API from the one
  `SCHEMAFORMS_CHANGES.md` proposed: `csp_nonces(script_nonce=, style_nonce=)` is opened once per request in the
  middleware, and every render or validate call in that request uses it. The library docs say
  not to regex-rewrite output, so option A (adapter rewrite) is **dropped**. `SecurityHeadersMiddleware` opens
  `csp_nonces()`, and the career adapter has no nonce code.
- **No htmx nonce config.** The library docs suggest `htmx.config.inlineScriptNonce` for
  swapped-in forms. With it set, htmx puts the page's nonce on every script in every swapped
  fragment, on Notes and Links pages too, so the CSP no longer blocks an injected script there.
  The library's wizard is full-page-only anyway. Career forms render as full pages. htmx is
  still fine for fragments without scripts (lists, pagination).
- **The usage ledger moves from E4 to E2b**, where the first paid call is made (section 10).
- **The router is always mounted**, not mounted only when enabled. `require_module("career")`
  returns 404 while `CAREER_ENABLED=False`. The behaviour is the same, and tests can turn it on
  without rebuilding the app.

## 10. Admin: usage and pausing users (owner requirement, 2026-11-27)

The owner pays for every user's AI calls, so the admin needs to see usage per user and be able
to stop any user except the admin. The admin must not see what a user is applying to. This fits
I3: the admin reads *usage*, never *content*.

**One spend gate, from the first paid call (E2b).** Every OpenAI call in the module goes through
one function, `career/spend.py::reserve()`, and there's no other route to the client. It checks,
in order: `CAREER_AI_ENABLED`; the user isn't paused; the user's monthly cap; the site-wide daily
and monthly caps. Then it writes a `career_usage_ledger` row and settles it after the call. The
ledger holds only who, when, operation type, model, tokens and cost. It has no free-text column,
so it can't hold job or profile content.

**`career_accounts`**, one row per user (no row = defaults), created in E2b with the ledger:
`user_id` (unique), `ai_paused`, `search_paused`, `monthly_ai_budget_minor` (null = the site
default), `paused_at`, `paused_reason` (the admin's own note).

**Three levels of stopping a user**, each reversible, none of them deleting data:

| Level | Effect | How |
|---|---|---|
| Pause spending | The user keeps the module and all their data. Manual import and tracking still work. No paid calls, no scheduled search | `career_accounts.ai_paused` / `search_paused`, or a cap of 0. Checked in `reserve()` and by the worker |
| Suspend the module | `/career` is a 404 for them | Remove `"career"` from `users.roles` (already works, E1a) |
| Lock the account | They can't use the site at all | `users.is_locked`. **Gap today:** `check_login` doesn't look at `is_locked` or `is_active`, so a locked user's existing session still reaches Notes and Links. Fix with the invite work |

**The admin can't be stopped.** Every pause, suspend or lock action refuses a target with
`is_admin`, and `reserve()` skips the pause and per-user cap for the admin. The site-wide caps
still apply to the admin: they're the protection against a runaway loop.

**Admin usage page** (built with invites, when there's a second user to show). Per user: name,
status, last login, AI calls, tokens and cost this month and in total, scheduled searches run,
**counts** of opportunities and applications (owner decision, 2026-11-27), and the pause
controls. Not shown: companies, job titles, application details, scores, résumés, profile. The
page reads rows only from `users`, `career_accounts` and `career_usage_ledger`. From every other
career table it runs `COUNT(*) ... GROUP BY user_id` and nothing else, and a test asserts that.
Invited users are told the admin can see their usage, cost and these counts, and can pause them.

**Deleting a user** stays separate from pausing: export offered first, then the purge in I8.

## 11. E1b as built (2026-11-27)

- **Tables:** `career_profiles` (one per user: encrypted wizard state between steps, encrypted
  complete draft) and `career_profile_versions` (immutable, `unique(user_id, version_no)`,
  `content_hash`). Both carry `user_id` (I1) and `key_version`. Migration `e81473420ad4`, tested
  upgrade → downgrade → upgrade on a file DB; `alembic check` clean.
- **No `active_version_id` pointer.** The active version is the highest `version_no`, so there's
  no cyclic foreign key to keep in sync. Add a pointer only if rollback to an older version is needed.
- **Stored contract** `profile_domain.py::CareerProfileV1` (frozen, `extra="forbid"`), separate
  from the wizard forms. Money is in minor units. Unknown is `None`.
- **Fact IDs** (`f-` + 8 hex) are stable. A fact keeps its hidden-field ID if well formed and
  unused, otherwise reuses the ID of the same statement under the same employer in the current draft
  or approved version, otherwise gets a new one. So re-importing the same file approves as
  "unchanged". Removing a fact retires it; old versions keep it.
- **Approve** posts the hash of the draft the page showed; a draft changed since is refused
  ("stale"). One transaction: read draft, insert version, clear draft.
- **Import:** instead of the planned paste-text import (useless without AI), the seed format
  (`schema_version: "draft-1.0"`, YAML or JSON) is imported into a draft, facts marked `imported`.
  Only the `profile` section is read. Citizenship isn't stored: `us_citizen: true` only sets
  "authorized to work" to yes. Adds **PyYAML 6.0.4** to `prd.txt` (`safe_load`, 256 KB cap).
- **Library notes:** a wizard step whose sub-form has no default fails with "Field required"
  when nothing on it is filled in, so every step has a `default_factory`. `render_async` runs in a
  thread and keeps the CSP nonce (contextvars are copied).

## 12. E1c as built (2026-11-27)

- **Shared "versioned document"**: the profile's storage and routes became generic.
  `versioned_store.py::VersionedStore` (draft row + immutable versions, approve-what-you-reviewed,
  one transaction) and `career.py::DocumentKind` (six routes, one set of templates). The profile
  and the policy are one `DocumentKind` each, so a fix applies to both.
- **Tables** `career_policies` + `career_policy_versions`, same shape as the profile's, with
  `user_id` (I1). Migration `8ca9683606e2`, upgrade → downgrade → upgrade tested; `alembic check` clean.
- **SearchPolicyV1**: regions with tiers (`preferred`, `selective`, `lower_priority`, `excluded`:
  only `excluded` rules a job out, AC-38), work modes, relocation, travel limit, role aliases and
  responsibility keywords, excluded employers, degree policy (five rule types →
  proceed / proceed if experience matches / review / deprioritize / exclude), compensation
  (minor units; minimums are a hard rule only when ticked, and an unstated salary is always a
  review), the six fit weights (**validated to total 100**, AC-18 part) and the priority
  thresholds. No demographic fields.
- **Not yet in the policy**: desirability weights (section 11.3) and notification rules (E7).
  They'll be added as fields with defaults, so older versions still load.
- **Import**: the seed's `search_policy` section. `proposed_defaults_not_approved` thresholds
  are imported into the draft (it still needs approval); its budgets and polling intervals are
  deployment settings, not policy, and are reported as ignored. Seed loading is shared in
  `seed_import.py`.
- **Library note**: a `checkbox_group` sends nothing when no box is ticked, so a field default
  would turn "none ticked" into the default. `work_modes` has no field default (posting the step
  without one is an error); the step's own default covers a step not posted at all.

## 13. E1d as built (2026-11-27)

- **Table** `career_resumes`, one row per version, with `user_id`. It holds the encrypted
  original file (none for pasted text), the encrypted extracted text, `text_truncated`, a
  generated ASCII filename, the detected MIME type, size, SHA-256, `approved_at`, `retired_at`
  and `is_default`. **One default per user is enforced by the database**: a partial unique index
  `WHERE is_default = 1`. Migration `834dc169157b`, upgrade → downgrade → upgrade tested.
- **Lifecycle**: uploaded → approved (the first approved one becomes the default) → retired.
  Content never changes. Only a never-approved résumé can be deleted; an approved one is
  retired, because applications (E3b) will reference it.
- **Uploads**: 5 MB, the same as About. A request whose `Content-Length` is far over that is
  refused with 413 before Starlette parses (and spools) it. The library's `accept` check names
  the allowed extensions. The real type comes from the file's signature (`%PDF`, a DOCX zip with
  `word/document.xml` under the existing zip-bomb limit, or a text extension), and the stored MIME
  type is the detected one. Identical content to a résumé in use is refused.
- **Truncation (D6)**: `resume_text.read_resume()` returns the text plus a `truncated` flag (PDF
  pages over 15, or text over 20,000 characters), shown as "partial text". `extract_resume_text()`
  is now a wrapper, so the About page behaves exactly as before.
- **Download**: `attachment; filename="<generated>"`, `nosniff`, `no-store`. Pasted text
  downloads as `.txt`.
- **`encrypt_bytes` / `decrypt_bytes`** sit beside the text functions (D7), with the same key.
  A changed token raises `DecryptionError`.

## 14. E2a as built (2026-11-27)

- **Tables** (all with `user_id`): `career_companies` (`unique(user_id, normalized_name)`),
  `career_opportunities`, `career_opportunity_sources` (`unique(user_id, identity_key)`) and
  `career_job_snapshots` (`unique(opportunity_id, content_hash)`). There is no
  `current_snapshot_id` pointer: the latest `captured_at` is current. Migration `1d3543d79fb7`.
- **Identity** (spec 9.2), strongest first: `provider:` (Greenhouse, Lever, Ashby, LinkedIn
  posting IDs, Greenhouse `gh_jid`), `req:` (employer + requisition ID), `url:` (canonical URL),
  and `paste:` (only an exact repeat of employer, title and text). An import is matched on every key
  it has, and each key gets a source row, so a later import sharing any one finds the same
  opportunity. Concurrent imports of the same posting: the unique key conflicts and the import
  retries once, which then finds the other's rows. Same employer + title is only a "possibly the
  same job" note (AC-10). Dedup and companies are per user (I5).
- **URLs**: lowercase scheme and host; fragment, default port and userinfo dropped; only known
  tracking or session parameters removed (`utm_*`, `gclid`, `token`, `;jsessionid`, `gh_src`, ...);
  unknown parameters kept.
- **Fetching**: `page_fetch.fetch_html()` (split out of `fetch_page()`, behaviour unchanged) does
  the per-hop address check and pinned connection. `job_text.py` keeps paragraphs (block
  elements) and reads JSON-LD `JobPosting`. Its description is preferred over the page body, and
  its `datePosted` is the only page date used, never `dateModified` or `validThrough` (AC-13).
  Limits: 60,000 characters, 400 paragraphs, 2,000 characters each, flagged `truncated`.
- **Completeness**: complete = title + employer (or a listing that hides it) + at least 300
  characters of description. Otherwise the reason lists every missing piece, with the fetch hint
  ("often a sign-in wall") in place of "no description". The detail page's form fills only the
  unknown fields (title, employer, description).
- **Not yet**: the assessment queue (E2b), filters, pagination and review actions (E3a), editing
  known fields, salary parsing, and fuzzy-match merge.

## 15. E2b decisions and E2b-1 as built (2026-11-27)

**Owner decisions:** about $30/month for career AI. Models are chosen per job, separately from
Notes (`OPENAI_MODEL` stays as it is). Suggested from the owner's model list, to confirm against
prices: qualification and extraction **gpt-6.2-sol**, triage **gpt-6-luna**, discovery decided
in E5 (it needs the web-search tool), gpt-6.2-astra only for on-demand research.

E2b is split into two commits. **E2b-1** (this one):

- **Settings**: `CAREER_QUALIFICATION_MODEL`, `CAREER_EXTRACTION_MODEL`, `CAREER_TRIAGE_MODEL`
  and `CAREER_DISCOVERY_MODEL` (blank = unset; no defaults); `CAREER_MODEL_PRICES` (JSON, USD per
  million tokens per model, which the owner fills in from the pricing page); `CAREER_MONTHLY_AI_BUDGET_USD=30`,
  `CAREER_DAILY_AI_BUDGET_USD=3`, `CAREER_MAX_OUTPUT_TOKENS=4000`.
- **Spend gate** `spend.py` (section 10): refuses without writing when AI is off, there's no model
  or price, or the user is paused (never the admin). Otherwise one `INSERT … SELECT … WHERE`
  reserves only if the user's monthly cap and the site's daily and monthly caps all hold. A single
  write statement runs under SQLite's write lock, so concurrent calls can't overspend. A
  reservation assumes the full output limit; `settle()` records the actual cost and `release()`
  frees it. Amounts are **micro-dollars**, not cents: one call costs a fraction of a cent.
- **Tables** `career_accounts` (pause flags, a per-user cap, the admin's note) and
  `career_usage_ledger` (usage only, no free text). Migration `9ec6273af91e`.
- **Output schema** `qualification_schema.py` (spec 10.3): strict, bounded, six dimensions.
  `evidence_problems()` rejects any answer citing an ID it wasn't given, rating without
  evidence, or suggesting an unapproved résumé. Deviation: `education.candidate_meets`.
- **Scoring** `scoring.py` (spec 11): fit/coverage with half-up rounding (reproduces the spec
  example: 95 fit, 80 coverage); eligibility, where only explicit policy rules are barriers
  (excluded employer, a work mode ruled out, a degree rule set to exclude, sponsorship needed
  where it isn't offered); the model's "not met" and every unknown are a review. Priority tiers
  are high / high_investigate / review / low / excluded. **Not yet applied:** geography and
  compensation (they need location and salary parsing).

**E2b-2** (next): work items, assessments, the prompt v1 file, the qualification run through
`spend.reserve()` (mocked in tests; `CAREER_AI_ENABLED` stays off), and assessments on the
opportunity page.

## 16. E2b-2 as built (2026-11-27)

- **Tables** `career_work_items` (`unique(user_id, kind, idempotency_key)`, IDs-only payload,
  lease token and expiry) and `career_assessments` (`unique(user_id, evaluation_key)`; the model's
  answer and the eligibility reasons encrypted; deterministic fit, coverage, eligibility and
  priority in the clear for sorting). Migration `0d6a4d718af2`.
- **Queueing**: a complete opportunity is queued when an approved profile and policy exist, on
  import, on added details, or on an explicit **Assess**. The idempotency key is snapshot +
  profile version + policy version + prompt, schema and formula versions, so the same evaluation is
  never queued twice; a new profile or policy version queues anew. Assess also re-opens an item
  that gave up, and makes a waiting one due now.
- **Running**: claim by conditional `UPDATE` with a 5-minute lease (an expired lease can be
  retaken); every later write checks the lease token (fencing). The model call is outside any
  transaction. Refusals by the spend gate put the item back for an hour without counting the
  attempt. API errors release the reservation and retry with backoff, up to `dead_letter` after 3
  attempts. Answers that don't parse, or cite evidence they weren't given, are billed (settled)
  but never stored. Items run as a FastAPI background task after the request that queued them,
  so the page may say "Waiting" until it's reloaded. The E4 worker CLI will take over scheduling.
- **The model sees**: job fields (no URL) and paragraphs; profile employment facts (`f-…`) plus
  context items as citable facts (`c1…`: responsibilities, leadership numbers, education, skills,
  clearance); the role titles, responsibilities and industry being searched; the approved résumé
  labels. **It never sees**: compensation, excluded employers, home base, citizenship, contact
  details, or anything from Notes. Prompt v1 is
  `functions/career/prompts/qualification_v1.txt`: the spec's prompt plus the input format. Its
  SHA-256 is stored per assessment.
- **Request**: Responses API, `store=False`, no tools, strict `json_schema`. The schema sent omits
  `maxLength` (not every model accepts it in strict mode); the answer is validated against the
  full schema, limits included. **Not verified against the live API** (AI stays off until the
  owner sets models and prices).
- **Page**: priority badge, fit and coverage (with a note that fit isn't a hiring probability),
  the reasons to check or the policy barrier, the dimension table with evidence links to the
  cited paragraphs, requirements, strengths, concerns, questions to ask, and a note when the
  assessment predates the current profile, policy or posting text. The list shows priority and
  fit.

## 17. E3a as built (2026-11-27)

- **Tables** `career_events` (append-only history with `event_at` separate from when it was
  recorded, details encrypted; E3b adds `application_id` rows) and `career_notification_outbox`
  (`unique(user_id, channel, dedupe_key)`, no text column). Migration `b822973b43e1`.
- **Review decisions**: shortlist, mark reviewed, dismiss (a reason is required; it helps tune the
  search) and reopen. Each change is one transaction: the state change plus an event. The decision
  is separate from availability and from the assessment. Re-importing or re-assessing never
  changes it (AC-40).
- **List**: tabs Active / New / High priority / To review / Shortlisted / Incomplete / Dismissed.
  Filters: work mode, minimum fit, and an employer picked by opaque ID. **No free-text filter**:
  the access log records full URLs, so an employer name or search words would end up in the logs.
  Sorted by priority (high, high-investigate, review, not yet assessed, low, excluded), then first
  seen, then ID. 25 per page, with htmx paging through `/career/opportunities/fragment` (a bare
  fragment, never linked directly). Nothing is hidden for being old.
- **Alerts** (in-app only): a job assessed high or high-investigate gets one alert per posting
  text (dedupe opportunity + snapshot), created in the same transaction as the assessment, and
  none while it's dismissed. The dashboard lists unread ones, with Mark read and Mark all read.
  External delivery, digests and quiet hours are E7.
- **Not yet**: merge/unmerge, availability (open/closed) tracking (needs E6 feeds), salary display.

## 18. E3b as built (2026-11-27)

- **Table** `career_applications`: opportunity, `attempt_no` (`unique(user_id, opportunity_id,
  attempt_no)`), the exact résumé sent, `submitted_at` (None = not submitted yet), stage, channel,
  confirmation and notes encrypted, `next_followup_at`, `closed_at`, and `revision`. Migration
  `c39dd8c032a6`.
- **Recording**: from a job's page ("Record application"). The résumé picker lists the user's
  approved, unretired résumés with the default preselected; the form class is built per request
  (the library's runtime-fields recipe), and the server re-checks the choice is the user's own and
  approved. One application per job; a second needs "a new, separate application" plus a
  reason. The follow-up date defaults to 7 days. Nothing is submitted or sent (AC-37).
- **Stages**: draft, submitted, recruiter screen, interviewing, offer, accepted, declined,
  rejected, withdrawn, no response. Any move is allowed (nonlinear hiring, corrections), each an
  event with an optional note, in one transaction with the change (AC-26). The `revision` check
  stops a stale tab overwriting a newer stage. A closed stage sets `closed_at`; moving out clears
  it. Dismissing the job or a vacancy closing never changes an application.
- **Timeline**: interviews, calls, follow-ups and notes, encrypted in `career_events` with
  `application_id`; an entry can set or clear the next follow-up.
- **Derived "applied"** on the opportunities list: there is a submitted application, never a
  stored flag (spec 6.4). The dashboard lists follow-ups due by tomorrow.
- **Not yet**: contacts (`career_contacts`), calendar export, offer comparison (P2).

## 19. E3c as built (2026-11-27): Release A complete

- **Export** (FR-16 core, AC-36): `GET /career/export` explains it, and `POST /career/export`
  (CSRF plus a "yes, export" tick) returns one decrypted JSON document built in memory, never
  stored, sent as an attachment with `no-store` and `nosniff`. It's generic: every table in
  `export_service.EXPORTED_TABLES` is read filtered on the user, and every `encrypted_*` column
  is decrypted (JSON parsed where it holds JSON). `user_id` and `key_version` are left out.
  Original résumé files are included as base64 only when asked. Left out on purpose: the work
  queue, the alert outbox, and `career_accounts` (the admin's notes about the user). A test fails
  if a new `career_*` table is in neither list. A field that won't decrypt is marked, not fatal.
- **Upgrade test** (AC-33): a file DB at the pre-career baseline with Notes, Links and About rows
  is upgraded to head and downgraded again; counts and IDs are unchanged, and `alembic check`
  passes.
- **Docs**: a Career section in `PROJECT_STATUS.md` (slices, commits, rules, what's unverified,
  next), and the enable steps in `deploy/README.md`.

## 20. E4a as built (2026-11-28): the worker

- **CLI** `python -m src.functions.career.worker` with `--process due|work|all`, `--dry-run`,
  `--max-runtime` (240), `--max-items` (20) and `--source`. Exit codes: 0 ran, nothing to do,
  or the module off; 1 systemic failure; 2 refused (the database isn't at the code's single
  Alembic head, or bad arguments). It never seeds data or starts the web server. It logs one
  summary line of counts to stderr.
- **Fair and bounded**: due items across all users are interleaved one per user per round. Users
  without career access are skipped. No new item starts when less than the model timeout plus a
  margin remains before `--max-runtime`. One item's error doesn't stop the pass.
- **Crash recovery fix**: selecting due items now uses the same condition as claiming them
  (`work_queue.due_condition`), so an item left `leased` by a crashed worker is picked up once its
  lease expires. Before this, nothing selected it again.
- **Timeouts** (spec 12.2): each model call has `CAREER_MODEL_TIMEOUT_SECONDS` (120, at most
  240, under the 5-minute lease). A timed-out call may have been billed, so its reservation becomes
  `uncertain` and keeps counting at its reserved amount, and the item retries within the usual limit.
- **Backoff** after attempts 1, 2 and 3: 1, 5 and 15 minutes, ±20% jitter, then dead-letter.
- **Host timer**: `deploy/mrie-career-worker.service` and `.timer` (every 5 minutes, `flock`,
  `TimeoutStartSec=280`), plus a cron line, in `deploy/README.md`. Examples only; nothing
  installs them. Correctness doesn't rely on the lock: database leases make overlapping runs safe.

## 21. E4b as built (2026-11-28): job sources, starting with Greenhouse

- **Tables** `career_search_sources` (one per user, provider and board key; a lease like work
  items; status, failures, backoff, next due) and `career_search_runs` (when, outcome, counts and
  error code only; no job text). Both are in the export. Migration `84502d2ad755`.
- **Fetching** `feed_fetch.fetch_feed()`: HTTPS on the provider's allowlisted host only (every
  redirect hop too), the per-hop public-address check and pinned connection from `page_fetch`,
  JSON only, 15 MB and 20 seconds at most. It returns the status and Retry-After so errors can be
  told apart.
- **Greenhouse adapter** (`providers.py`): the public Job Board API, read-only. The board key is
  validated as a path component. HTML-escaped content becomes plain paragraphs. `first_published`
  is the posted date; `updated_at` never is (AC-13). A malformed record is quarantined
  (`parse_errors`) and the rest kept. Its identity key equals the one a pasted
  `boards.greenhouse.io/<board>/jobs/<id>` URL gets, so the same job from both routes is one
  opportunity.
- **A run**: claim with a 10-minute lease, record a run, fetch outside any transaction, then
  triage. A job is imported only if its title *or* description mentions one of the approved
  policy's role titles or responsibilities **as whole words** (never title-only; without keywords
  everything passes). Whole words matter: a plain substring made the seed's "CTO" match inside
  "director", so nearly every leadership job passed and cost an assessment.
  At most 25 new imports a run; the rest are deferred to later runs. Each import is queued for
  assessment; an unchanged posting isn't re-assessed (same evaluation key). Finishing is fenced on
  the lease token.
- **Baseline**: jobs already on a board when it's added are assessed without raising alerts
  (`alert: false` in the work item; spec 8.5). The baseline lasts until a successful run defers
  nothing (`baseline_done`), so a big board taken in over several capped runs doesn't flood the
  dashboard later either. Jobs that appear after that alert as usual.
- **Errors**: 404 / 401 / 403 / an unsafe host disable the source with a visible status ("Board
  not found", "Board isn't public"), since retrying won't help. 429 waits for Retry-After (30
  minutes if absent). Network, server or bad data back off 5, 15, 60, 240 minutes, then a day.
  Success resets the count.
- **Gates** (AC-27): nothing is fetched while `CAREER_SEARCH_ENABLED` is off (the pass notes
  "search off") or for a user whose search is paused or who has no career access. Manual imports
  and assessments are unaffected.
- **Page** Career → Sources: add (provider, board key, employer, interval of at least 30 minutes),
  Run now (due immediately, then run in the background within the same gates), Check (a dry fetch
  reporting counts only, nothing stored), disable or enable, remove (the jobs found stay).
- **Next (E6)**: Lever and Ashby adapters, and closure detection. Built, see section 22.

## 22. E6 as built (2026-11-28): Lever, Ashby and closure detection

- **Lever adapter** (`providers.py`): the public Postings API (`/v0/postings/<site>?mode=json`),
  as two providers, `lever` (api.lever.co) and `lever_eu` (api.eu.lever.co), each allowed only
  its own host. Both use one identity namespace, `provider:lever:<site>:<id>`, the same one a
  pasted `jobs.lever.co` or `jobs.eu.lever.co` URL gets. The description, the headed lists and
  "additional" become paragraphs. `createdAt` is when the posting was made in Lever, not
  published, so Lever jobs have no posted date (AC-13).
- **Ashby adapter**: the public job-board API (`/posting-api/job-board/<board>`). `publishedAt`
  is the posted date. A job with `isListed: false` is skipped: it isn't public on the
  employer's own board. Identity `provider:ashby:<board>:<id>` matches a pasted
  `jobs.ashbyhq.com` URL. The UUID in a pasted Lever or Ashby URL matches in any case.
- **Work mode**: `FeedJob.work_mode` is onsite, hybrid or remote only when the feed says so
  (Lever and Ashby `workplaceType`, Ashby `isRemote`), else unknown. Never guessed from text.
- **Board keys**: letters, digits, `.`, `_` and `-`, at most 100 characters, starting with a
  letter or digit (Lever site names can contain dots).
- **Closure detection** (spec 9.3, AC-14), `source_service._track_misses`, after a complete run
  only. A failed run, a partial one (any quarantined record) or a feed of the wrong shape proves
  nothing and changes no misses. Each identity row a feed created records the feed
  (`career_opportunity_sources.search_source_id`) and `consecutive_misses`; migration
  `1f3229569bcd`. An opportunity is judged once per run across all its identity rows, because the
  feed is compared on the provider ID while the opportunity also has URL rows. If any row is
  listed, every row resets to 0 and the opportunity is `open`. Otherwise every row adds a miss,
  and it becomes `possibly_closed` after 2 misses with at least the source's interval since it
  was last seen. Listed again, it is `open` again. Run counts gain `possibly_closed` and
  `confirmed_open` when the state changes.
- **Never judged**: a job imported by hand that no feed lists stays `unverified`. If a feed later
  lists it, the feed adopts its rows. Applications are never changed by closure: the list shows
  a "may have closed" badge, and the detail page says the board stopped listing the job.
- **Removing a source** unlinks its rows. A job no other feed links goes back to `unverified`
  instead of keeping a stale "listed" or "may have closed". The jobs stay.
- **Not in E6**: a company registry beyond the per-source employer name; "confirmed closed"
  (only the employer saying so would confirm it, and the feeds don't).


## 23. E7 plan and E7a as built (2026-11-29): metrics

E7 is split. **E7a** (this) is the metrics page. **E7b** is the daily digest, quiet hours
and email delivery. Owner decision 2026-11-29: alerts go by email to the owner's own address.
The address is entered and verified with a one-time code in the app, never stored in the repo or
config. The message stays generic ("New item in MRIE — sign in to review"). The SMTP account
is still to be chosen.

- **Page** Career → Metrics (`/career/metrics?days=30|90|365|0`, default 90; anything else
  falls back to 90), `functions/career/metrics_service.py`. No new tables, so nothing to export.
- **Two cohorts, named on the page.** The funnel counts unique opportunities first seen in the
  window, each once at every step it reached: found, assessed, high priority (the latest
  assessment), shortlisted or applied, applied, employer responded, interview, offer.
  Conversion and timings count applications submitted in the window, which are attempts.
- **Stages reached** are the current stage plus every stage the history moved through. The
  history comes from the encrypted stage events, decrypted for the count. A logged interview
  counts as an interview. "Rejected" is a response. "Closed with no response" is not, and is
  shown apart from rejections.
- **AC-34**: no double counting. A missing date drops the item from a timing's sample, and a
  negative span (dates out of order) is dropped as a data error; the page shows both counts.
  A zero denominator shows "unavailable", never 0%. "Posted to found" uses only dates from the
  posting itself, with coverage shown. Medians use the middle two for an even sample; the 90th
  percentile is nearest-rank.
- **Sources**: first-source attribution ("found first" adds up to the total) beside an
  all-source "listed" count (it can add up to more). Run outcomes, jobs read, new, unreadable and
  deferred, median run time, last success. A source is stale when it hasn't succeeded in three
  of its intervals. Jobs with no feed are one "pasted by hand or a removed source" row.
  A pasted job a feed later adopts counts for the feed: adoption rewrites the link.
- **AI usage** per job and model, counted the way `spend.py` counts against the caps (reserved,
  settled, uncertain). Cost per source isn't shown: the ledger isn't linked to sources.
- **Not in E7a**: charts beyond the funnel bars; breakdowns by location, industry, role family
  or résumé variant (the opportunity data doesn't classify those yet); a false-positive alert
  measure (it needs feedback on alerts).

## 24. E7b as built (2026-11-29): email alerts and the daily digest

- **Opt-in, per user**: Career → Email alerts. The user enters an address. It is stored
  encrypted, and a 6-digit code is emailed to it. Only a hash of the code is stored. The code
  expires after 15 minutes, and 5 wrong tries lock it. One code or test email a minute at most.
  Nothing is queued before the address is confirmed, so earlier alerts are never sent later.
  Added 2026-11-30 after the first live test: **Resend code** (a new code; earlier ones stop
  working; still one email a minute, and the page says how many seconds are left), **Start
  over** (clears an unconfirmed address), and a status panel showing the From address in use,
  whether the mail service accepted the last email or why it failed (`last_send_result`,
  migration `43a1aac3da73`), when the code was sent and expires, and how many tries are left.
  Changing or removing the address cancels queued mail. Table `career_email_settings` and
  outbox retry columns, migration `05657a5b12d5`. The settings are left out of the export
  (switches and a code hash).
- **Text is generic** (spec 13.1): "New item in MRIE. Sign in to review" with the dashboard
  link, and the same for the digest. With "include counts" on, it gives numbers only. No
  employer, title, salary or résumé detail, and no direct link to a job.
- **What's sent**: an email when a job is assessed high priority. It is queued in the same
  transaction as the in-app alert, with the same dedupe key, so there is one per posting text.
  Several pending alerts go as one message. A daily digest at the user's local hour covers new
  high-priority matches, jobs found and follow-ups due in the last 24 hours. It is sent only when
  there's something in it, starting the day after the address is confirmed.
- **Quiet hours** (local, may wrap midnight) hold mail until they end. High-priority alerts may
  break them if the user opts in; the digest never does.
- **Delivery** happens only in the worker (`--process email`, part of `all`, after sources and
  work so this pass's alerts go out). The web app sends only the code and a requested test.
  `mailer.py` sends through Mailgun's HTTP API (`messages.mime`, Mailgun's US or EU host only,
  key from the `mailgun_api_key` secret) when `MAILGUN_DOMAIN` and the key are set. Otherwise it
  uses SMTP (stdlib smtplib, always STARTTLS or TLS with certificate checks, in a thread with a
  timeout). Owner decision 2026-11-29: Mailgun's API. Errors become fixed codes (auth, refused, connect, timeout, rate_limited, other), never
  server text, and the address is never logged.
- **At-least-once**: a row is leased while sending. A crash after the server accepted it can
  send it twice. Retries come after 5, 15, 60 and 240 minutes, then the row is "failed" and
  shown with Retry. Unsent alerts expire after 48 hours and digests after 24.
- **Gates**: `CAREER_EMAIL_ENABLED` (off by default) and a complete transport: Mailgun (key and
  domain) or SMTP (password in the Docker secret `career_smtp_password`). A user who loses career access gets no mail.
  Search pause doesn't stop email: alerts come from assessments, which a pause doesn't stop
  either.
- **Owner setup**: Mailgun, sending from `no-reply@` on a verified domain. See
  `deploy/README.md` "Email alerts".

## 25. E5a as built (2026-11-29): web discovery

E5 is split. **E5a** (this) is web discovery. **E5b** is forwarded job-alert email (section 26).

- **A web search is a source** (`provider = "web"`), added on the Sources page with a name, a
  query the user writes, a scope and an interval of at least 6 hours. The query is stored
  encrypted (`encrypted_query`) and shown on the page. It is the only text sent to the search
  engine: nothing from the profile, policy or résumé (spec 8.1). It shares the feed machinery:
  lease, run record, backoff, Run now, metrics. There is no "Check": a check would cost money.
  Migration `ab3cd346432b`.
- **One Responses call per run** (`web_discovery.call_search`): OpenAI's `web_search` tool with
  `search_context_size: low`, at most 3 searches (`max_tool_calls`), `store=False`. The scope
  "job boards" restricts the tool to an allowlist of public ATS hosts (Greenhouse, Lever, Ashby,
  Workday, SmartRecruiters, ...); "web" searches everything.
- **Cost**: `spend.reserve` gained `extra_input_tokens` (search results can't be counted up
  front: 20k tokens per search reserved) and `extra_micros` (the per-search fee,
  `CAREER_WEB_SEARCH_CALL_USD`). `settle` charges the actual tokens plus the fee for each
  `web_search_call` in the answer. With no fee price, or AI off, or a cap reached, the run
  is refused before any call. The source shows "Waiting" and retries in an hour without
  counting a failure.
- **Leads only from citations** (AC-30): `read_response` takes `url_citation` annotations
  only. A URL that appears only in the model's text is ignored, so it can't invent a link. At
  most 10 cited pages are checked a run; the rest count as deferred.
- **Verification**: each page is fetched with `page_fetch.fetch_html`, with every redirect
  hop checked. It is a verified job only if it is a posting (JSON-LD JobPosting, or a known
  job board's posting URL) with a usable description. It then gets the same import, dedup,
  triage and assessment as a feed job, and alerts like one. Anything else becomes a
  `career_leads` row (fetch failed, not a posting, no description). A lead isn't a job and
  never alerts. It is listed on Career → Leads, where Import runs the normal manual URL import
  and Dismiss stops it being suggested again (AC-40). A lead that later verifies is marked
  imported. Leads are exported; removing the search keeps its leads, unlinked.
- **Owner setup**: `CAREER_AI_ENABLED=True`, `CAREER_DISCOVERY_MODEL` (a model that supports the
  web search tool) with a `CAREER_MODEL_PRICES` entry, `CAREER_WEB_SEARCH_CALL_USD`, and
  `CAREER_SEARCH_ENABLED=True`. A live smoke test is required before production use (spec 18):
  one search, then check the run counts, the usage row and the leads by hand.

## 26. E5b as built (2026-11-29): forwarded job-alert email

Owner decisions 2026-11-29: no mailbox access. Career mail uses only the owner's professional
address, never the personal one, so the Gmail API option is out. Alerts are forwarded from
the confirmed address through Mailgun inbound. mikeryan.ie had no MX records, so its MX now
points at Mailgun. There is one route for every user: `match_recipient("jobs-.*@<domain>")`.

- **Per-user private address** `jobs-<20 random chars>@CAREER_INBOUND_DOMAIN`, the board key of
  the user's single `provider = "email"` source (Career → Sources). It shares the run
  machinery, health and metrics. It isn't polled: a received message makes it due, and a run
  takes whole messages up to 25 links (it stays due while more wait).
- **Webhook** `POST /career/inbound/mailgun` is public, with no session or CSRF. It answers
  bare codes: 200, 406 (refused, Mailgun doesn't retry) or 413 (over 10 MB). It is never a
  redirect. A message is accepted only if all of these hold:
  - Mailgun's HMAC-SHA256 signature of timestamp + token verifies with
    `mailgun_webhook_signing_key`, and the timestamp is within 15 minutes;
  - the recipient is an enabled user address;
  - the sender or From is that user's confirmed email address;
  - Mailgun's own SPF or DKIM verdict is Pass, so a forged From line isn't enough;
  - it has at least one job link.

  A refusal reason (codes only) is shown on the source. The Message-Id dedupes retries and
  re-forwards (`career_inbound_messages`, migration `10d2c8c921eb`).
- **Only job links are kept**, encrypted: no subject, body or headers. Tracking wrappers are
  rewritten before anything fetches them (LinkedIn `/comm/jobs/view/<id>` becomes
  `/jobs/view/<id>/`, Indeed `rc/clk?jk=` becomes `viewjob?jk=`). Unsubscribe, sign-in,
  settings, privacy and mailto links are never kept, so nothing clicks them (spec 8.3).
- **Checking** is `web_discovery.check_links`, shared with web discovery: a posting with a
  usable description is imported, triaged, assessed and alerts. Anything else is a lead.
  LinkedIn job pages mostly need a sign-in, so they usually end up as leads to import by hand.
- **AC-28 mapping**: "only configured label consumed" is met because only mail sent to the
  private address is seen. Duplicates come from the Message-Id. Multi-job alerts give one link
  per job, at most 25 per message. There is no pagination or expired token, because nothing is
  polled. Malformed MIME or HTML is refused or parsed as far as possible. No write access
  exists at all.

