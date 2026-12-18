# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`mrie` (mikeryan.ie) is a single-user personal site: a private journal
("Notes", with mood/AI analysis) and a link-bookmarking tool ("Links",
with AI summary + screenshot capture). FastAPI + Jinja2 + htmx,
server-rendered — no SPA framework, no build step for the frontend. See
`PROJECT_STATUS.md` for build history and the current roadmap.

## Commands

Dependencies install straight into the container Python — there is no
virtualenv (`pip3 install -r requirements/dev.txt`), and that's
deliberate, not an oversight.

```bash
make install-dev     # pip install requirements/dev.txt (includes prd.txt)
make install-optional  # pip install requirements/optional.txt (selenium, silly, tqdm)
make run-dev          # uvicorn with --reload, port 5000
make test             # pre-commit run -a && pytest -n auto --maxprocesses=8 (parallel; + coverage badge, HTML report in htmlcov/; CI writes coverage.xml only); on a host whose python3 is < 3.14 it runs via `uv run --python 3.14` (PY_RUN in the makefile)
make cleanup          # same as `make ruff`
make ruff             # ruff check --fix, then ruff format, on src/ and tests/
make cache            # clean __pycache__ / .pytest_cache
make alembic-migrate  # alembic upgrade head on the SQLite file DB (see Data layer below)
make db-backup        # consistent snapshot of the prod DB from the running container (deploy/db-backup.sh) into deploy/backups/
make alembic-rev      # alembic revision --autogenerate, prompts for a name
make alembic-downgrade  # alembic downgrade -1
make docker-push      # build (dockerfile, lowercase - needs -f) and push mikeryan56/mikeryanie:<version> (never :latest)
make release          # make test, bumpcalver (pinned dev.txt version via PY_RUN; it reads the build count from the FIRST [[tool.bumpcalver.file]] entry, which must stay the makefile - pyproject/src hold the python-normalised form it can't parse, so it would restart at -001), commit ALL uncommitted changes as "bump to <version>", tag, build, push commit+tag, push image
make help             # list all targets with descriptions
```

Local dev defaults to `DB_DRIVER=sqlite`, a file at
`sqlite_db/mrie.db` (`DB_DIRECTORY`/`DB_NAME`), matching production; the
devcontainer's `postCreateCommand` runs `alembic upgrade head` against it
on container creation. Set `DB_DRIVER=memory` in `.env` instead for a
quick, disposable in-memory DB (this is what the automated test suite
always uses, regardless of `.env` — see `tests/conftest.py`). Each xdist
worker builds the schema and demo data once (`demo_template` fixture), and
every `client` test starts from its own copy of it (SQLite backup API), not
from a fresh `create_tables()` + seed. The test
suite reads no `.env` at all (`MRIE_ENV_FILE=""`, set in conftest): every
setting is its default or a conftest placeholder, as in CI, so local
feature flags like `CAREER_ENABLED` or `CSP_ENFORCE` can't change results.
It also strips every app setting from the shell environment before the app
is imported (`tests/env_isolation.py`; VS Code's `python.terminal.useEnvFile`
exports `.env` into the terminal) and reads no Docker secrets.

Run a single test directly (skips pre-commit and coverage/badge generation):

```bash
PYTHONPATH=. pytest tests/test_main.py::test_read_root -v
```

`make help` shows every active target; a few (flake8, pyright, granian)
are commented out in the `makefile` with a reason each — they're not wired
up (packages not installed), not accidentally broken. The docker targets
(`docker-login`/`docker-build`/`docker-push`) are live: nothing in CI builds
the image, so `make release` (or `make docker-push` without bumping) is the release step.

## Architecture

### Request flow / app assembly
`src/main.py` builds the `FastAPI` app and owns the `/` route only —
everything else lives in `src/app_routes.py`/`src/endpoints/`.
`src/app_routes.py::create_routes()` mounts static files, registers the
feature routers (see below), the `/error/{code}` HTML error page,
health endpoints, and — importantly — a global `StarletteHTTPException`
handler. That handler **content-negotiates**: if the request sent
`Accept: application/json` it returns a plain JSON `{"detail": ...}` body
(status preserved), otherwise it redirects to `/error/{code}` with
`303 See Other` specifically (not the default 307 — a 307 would preserve
the original request's method, and since `/error/{code}` is GET-only, a
failed POST would redirect into a 405 into another redirect, forever).
Any new endpoint meant to be called via `fetch()`/htmx from JS should send
that `Accept` header if it wants JSON errors back instead of an HTML
redirect. A 401 specifically is a separate special case even when JSON
isn't requested: `check_login` rejecting a missing/expired/dangling
session (e.g. the session's `user_identifier` no longer exists after the
in-memory dev DB reset) clears the session and redirects to
`/users/login` — landing on a bare "401 Unauthorized" page would
otherwise be a dead end with no way forward. An htmx fragment request
(`HX-Request: true`, e.g. `hx-get="/notes/pagination"`) hitting that same
401 gets an `HX-Redirect` response header instead of the raw 303 — htmx
turns that into a full browser navigation, rather than swapping the
entire login page's HTML into whatever small `hx-target` issued the
request. `src/app_middleware.py` adds `SessionMiddleware` (cookie-based
session, `https_only`/`same_site`/`max_age` from settings) and a
request-logging middleware.

### Two layout roots — don't mix them up
- `templates/base.html` — the public, logged-out landing page
  (`templates/index.html`). No nav, no auth-aware chrome.
- `templates/base_app.html` — the authenticated app shell for everything
  under `/notes` and `/weblinks` (sidebar + top navbar, breadcrumb, footer,
  Material Design via MDB UI Kit + jQuery + Chart.js + htmx). Every page
  under `notes/` and `weblinks/` extends this one, via the same block names
  (`page_title`, `page_head_title`, `page_breadcrumb`, `body`,
  `page_stylesheet`, `page_scripts`) regardless of shell changes.
  **Two JS bundles are loaded deliberately**: MDB core's JS (drives new shell
  markup via `data-mdb-*`) *and* Bootstrap 5.3.3's JS bundle (a bridge —
  every page's body content still uses `data-bs-toggle`/`data-bs-target` for
  tabs/collapses, and MDB's JS does not recognize that attribute namespace at
  all). Don't remove the Bootstrap bundle without first migrating every
  `data-bs-*` in `notes/`/`weblinks/` templates to `data-mdb-*`. MDB's own
  freebie admin template was used only as one-time layout inspiration, never
  vendored — see `PROJECT_STATUS.md` Phase 3 for why (an unversioned upstream
  template, same failure shape as the AdminLTE experience that motivated
  this).

Within `templates/notes/`, some templates are full pages
(`{% extends "base_app.html" %}`, safe to link to directly — e.g.
`dashboard.html`, `list.html`, `issues.html`, `today.html`) and some are
**bare htmx fragments with no wrapper** (`pagination.html`,
`page-controls.html`) meant only to be swapped into a container via
`hx-get`/`hx-target` — hitting one of those directly in a browser renders
without any nav/CSS. When adding a new notes/weblinks view, decide up
front which kind it is; nav links must only ever point at the full-page
kind.

### Routers (`src/endpoints/`)
- `users.py` — WebAuthn/passkey login + registration only. Single admin
  identity (`settings.admin_user`); `registration_open()` vs
  `registration_authorized()` gate whether a new passkey can ever be
  claimed (see `PROJECT_STATUS.md` Auth section for the full bootstrap
  logic and the `REGISTRATION_BOOTSTRAP_TOKEN` requirement).
- `notes.py` — journal CRUD, AI mood/tag/summary analysis (background
  task on create), CSV import (two formats — simple and dsg's full
  export, auto-detected by header; both bulk endpoints read the upload via
  `functions/csv_upload.py::read_csv_upload()`, which strips Excel's BOM
  and turns a missing, empty or non-UTF-8 file into a 400), dashboard/insights.
- `web_links.py` — bookmark CRUD, AI title/summary, Selenium screenshot
  capture, CSV import. Title/summary come from the page itself:
  `functions/link_analysis.py` fetches it (`functions/page_fetch.py`, or
  YouTube's oEmbed metadata for videos) and makes one JSON-mode call
  (`ai.get_link_analysis`), as a background task, so the row holds the
  `WEBLINK_PROCESSING` placeholder meanwhile. Every server-side fetch of a
  user-supplied URL (page text, link status, Selenium) must go through
  `page_fetch.is_safe_public_url()`, per redirect hop — it blocks private,
  loopback, link-local and cluster addresses. Connect to the address it
  validated (`resolve_public_ip()` + `pinned_request()`), never let the
  HTTP client resolve the name again (DNS rebinding). Link URLs are
  validated on every write with `page_fetch.normalize_link_url()` (http/https
  only) and rendered with the `safe_href` filter.
- `about.py` — singleton public About page (`AboutPage` DB row, always
  read/created via `_get_or_create_about()`). `GET /about` is public;
  `GET`/`POST /about/edit` and `POST /about/upload-image` require login.
  `POST /about/generate-from-resume` (login) turns an uploaded résumé
  (`functions/resume_text.py`: PDF via `pypdf`, DOCX via stdlib zip/XML,
  or pasted text) into a draft via `ai.get_about_from_resume()`. The model
  returns structured JSON, which `about/generated.html` renders with
  autoescaping, so it never emits raw HTML. The draft is loaded into the editor and only
  stored when the user saves it.
  Uploaded images are stored one row each in `AboutImages` and served by
  the public `GET /about/images/{id}`; the stored HTML references that URL.
  They are not loose files on disk, so the one SQLite file is the whole
  site's state and a single `make db-backup` captures everything.
  They are also not base64-inlined like `WebLinks`' preview thumbnail,
  which would bloat `content` with every embedded image. Nothing in the app
  may write runtime state to local disk outside the database; it all goes in SQLite. `about/view.html` extends `base.html` (public shell);
  `about/edit.html` extends `base_app.html` (admin shell) — the one place
  in the app where a single feature spans both layout roots.

- `career.py` — Career module (`docs/career/`), in progress. Every route
  depends on `require_module("career")` (`functions/module_access.py`):
  404 while `CAREER_ENABLED` is off or the user lacks access (admin, or
  `users.roles["career"] is True`, read from the DB on every request).
  Career data is **per user, with no admin bypass**: every table has
  `user_id`, every query filters on the `ModuleUser` the dependency
  returns, and another user's row is a 404. POST routes also depend on
  `functions/csrf.py::require_csrf`. Forms are pydantic-schemaforms,
  with options from `functions/career/forms.py::form_options()` passed to
  both render and `validate()`. Two-user tests use `tests/helpers.py`
  (`create_user`, `login_as`). The profile and the search policy are
  "versioned documents" (draft → approved immutable versions): one
  `DocumentKind` each in `career.py`, sharing the routes, the templates
  (`career/document*.html`) and `functions/career/versioned_store.py`.
  Résumés (`functions/career/resume_service.py`) are stored whole in the
  DB, encrypted (`encrypt.encrypt_bytes`); their type comes from the file's
  signature (`resume_text.read_resume`), never the browser, and a résumé's
  content never changes after upload. Job postings are fetched with
  `page_fetch.fetch_html()` (the same per-hop address checks as Links) and
  reduced to plain-text paragraphs (`functions/career/job_text.py`); external
  HTML is never stored or rendered. Sites without JSON-LD on the page go
  through `job_sites.posting_html()`: Oracle recruiting shells
  (`oracle_jobs.py` reads the pod's public JSON API via `feed_fetch`, that one
  `*.oraclecloud.com` host only) and Dayforce (the page's `__NEXT_DATA__`).
  Indeed wrapper links (`apply.indeed.com/...?apiToken=...&next=<job>`) are
  unwrapped in `job_urls.canonical_url()` and never fetched or stored. Indeed
  answers servers with a 401 bot check: its own job links stay leads, by
  design. Dedup is by deterministic identity only
  (`opportunity_service.py` docstring); same title + employer is just a
  "possible duplicate" note. **Every paid model call in the career module
  goes through `functions/career/spend.py`** (`reserve()` before, `settle()`
  or `release()` after): it enforces CAREER_AI_ENABLED, per-user pause and
  cap, and the site's daily/monthly caps. Each career job has its own
  `CAREER_*_MODEL` setting (never falling back to `OPENAI_MODEL`), and a model
  without an `OPENAI_MODEL_PRICES` entry is refused. Fit, eligibility and priority are
  deterministic (`functions/career/scoring.py`); the model only rates evidence.
  Qualification runs through the work queue (`functions/career/work_queue.py`:
  lease-claimed items, fenced writes, retries); the prompt is versioned in
  `functions/career/prompts/` and its hash is stored with each assessment.
  Scheduled work runs only in the worker CLI
  (`python -m src.functions.career.worker`, started by the host timer in
  `deploy/`), never from app startup: two uvicorn workers would both run it.
  Job feeds (`functions/career/source_service.py`, adapters in
  `providers.py`) are fetched with `feed_fetch.fetch_feed()`: HTTPS on the
  provider's allowlisted hosts only, through the same per-hop address
  checks; a new provider is a new adapter there, never a scraper.
  Closure (`source_service._track_misses`) is judged only after a
  complete run, once per opportunity across all its identity rows; a
  failed or partial run must never count as a miss, and it never
  changes an application.
  The metrics page (`functions/career/metrics_service.py`) counts in
  Python over one user's rows; its module docstring defines the cohorts
  and the AC-34 rules (no double counting, missing dates out of the
  sample, a zero denominator is "unavailable").
  Email alerts (`functions/career/email_service.py`, `mailer.py`) are
  opt-in per user with a confirmed address. Mail text stays generic (never
  a job, employer or salary), only the worker sends alerts and digests,
  and the Mailgun API key / SMTP password are the Docker secrets
  `mailgun_api_key` / `career_smtp_password`.
  Web discovery (`functions/career/web_discovery.py`) sends only the
  user's own query text, takes leads only from the tool's url_citation
  annotations, and imports a page as a job only after fetching it and
  finding a posting; everything else is an unverified lead that never
  alerts.
  Forwarded job-alert email (`functions/career/inbound_email.py`) arrives
  at the public `POST /career/inbound/mailgun`; it must stay verified by
  the Mailgun signature, the private recipient and the confirmed-sender
  checks, keep only job links (never the body), and answer bare status
  codes (406 to refuse), never a redirect.
  Fit gaps (`functions/career/gap_service.py`, E9 in
  `docs/career/E9_RESUME_GAPS.md`) are read from each job's newest
  assessment on every page load and never copied out of the encrypted
  results; only the user's triage is stored (`CareerGapThemes`, keyed by a
  per-user hash of the normalized gap text). AI grouping into themes
  (`CAREER_GAP_MODEL`, spend operation `gap_grouping`, prompt in
  `prompts/gap_grouping_v1.txt`) sends only the loose gap texts and theme
  labels, never profile, résumé, job or employer; an answer that breaks a
  rule is rejected, not repaired. "I have this" (E9c,
  `functions/career/gap_facts.py`) adds one owner-confirmed fact to the
  profile draft under an employment record, tagged `source_ref="gap:<theme
  id>"` (the only link back to the theme), refuses while the profile wizard
  is open, and re-assesses only the theme's jobs the owner ticks. The
  résumé worklist (E9d, `functions/career/gap_resume.py`) checks those facts
  against the default résumé's text on every page load (no AI, nothing
  cached); only the owner's "worded differently" override is stored
  (`CareerGapResumeOverrides`, per résumé, so a new default is checked
  afresh). `/career/gaps/learning` lists `real_gap` and `partial` themes
  by job count. "Your answer, reviewed" (E9e,
  `functions/career/gap_coaching.py`) stores the owner's free-text answer
  per theme (encrypted on `CareerGapThemes`) and, on request, makes one
  `CAREER_GAP_COACH_MODEL` call (spend operation `gap_coaching`, prompt
  `prompts/gap_coaching_v1.txt`) that sees the theme, its gap texts and
  posting quotes, the answer, the profile's role labels and the default
  résumé's text, never a posting's title or employer. Its verdict only
  suggests a status, and its facts only prefill E9c's form.
  A new career table must be added to `functions/career/export_service.py`
  (`EXPORTED_TABLES`, or `NOT_EXPORTED` with a reason); a test enforces it.

All of `notes.py`/`web_links.py`/the write endpoints in `about.py` require
`Depends(check_login)`
(`src/functions/login_required.py`) except the login/register ceremony
endpoints themselves. `check_login` only inspects session shape — it's
agnostic to how the session was populated.

### OpenAI calls (`src/functions/openai_api.py`)
Every model call in the app, from any module, goes through
`openai_api.respond()` / `respond_json()` with a task name from `TASKS`;
nothing else builds a client or calls `client.responses`/`chat`. A task
row names its model setting, whether it falls back to `OPENAI_MODEL`
(Notes/Links/About do via `NOTES_MODEL`/`LINKS_MODEL`/`ABOUT_MODEL`; career
tasks never do, so an unset career model never spends) and its timeout.
A new AI feature (e.g. Trips) adds a task row and its `*_MODEL` setting.
Calls use the Responses API with `store=False` and never send
`temperature`: reasoning models reject anything but the default with a 400,
which broke the Notes AI when the model changed. Prices for any model live
in `OPENAI_MODEL_PRICES` (old name `CAREER_MODEL_PRICES` still read).

- `src/db_tables.py` — SQLAlchemy models (`Users`, `Notes`, `NoteMetrics`,
  `WebLinks`, `Categories`, `Notifications`, `WebAuthnCredentials`,
  `AboutPage`, `AboutImages`, and the career tables `CareerProfiles`,
  `CareerProfileVersions`, `CareerPolicies`, `CareerPolicyVersions`,
  `CareerResumes`, `CareerCompanies`, `CareerOpportunities`,
  `CareerOpportunitySources`, `CareerJobSnapshots`, `CareerAccounts`,
  `CareerUsageLedger`, `CareerWorkItems`, `CareerAssessments`, `CareerEvents`,
  `CareerNotificationOutbox`, `CareerApplications`, `CareerSearchSources`,
  `CareerSearchRuns`, `CareerGapThemes`, `CareerGapThemeTexts`,
  `CareerGapGroupingRuns`, `CareerGapResumeOverrides`). Notes'
  `_note`/`_summary` columns are Fernet-encrypted at rest
  (`src/functions/encrypt.py`, key derived from `PHRASE`/`SALT`).
- `src/db_init.py` builds the async engine from `settings.db_driver`
  (`DatabaseDriverEnum` in `src/settings.py`: `sqlite` / `memory` — SQLite
  is the only database; Postgres support was removed, see
  `PROJECT_STATUS.md`). A `connect` event listener applies the performance
  PRAGMAs to every pooled connection: WAL, `synchronous=NORMAL`,
  `busy_timeout`, `foreign_keys=ON`, in-memory temp store, a large page
  cache and mmap (sizes in `SQLITE_*` settings). Don't remove WAL: the
  uvicorn workers share one file, and WAL is what lets reads proceed while
  another worker writes.
- Schema for the SQLite file is managed by Alembic (see `alembic/`,
  `render_as_batch=True` because SQLite can't `ALTER` most column changes)
  — `alembic upgrade head` runs out-of-band (the Docker image's `CMD`
  before uvicorn starts, devcontainer `postCreateCommand`, CI, or
  `make alembic-migrate`), never from app boot, and `startup_event()`
  refuses to start if `alembic_version` is missing. Only the `memory`
  driver gets its schema from `create_tables()` on boot instead. Any model
  change needs an `alembic revision --autogenerate`; CI runs
  `alembic check` and fails if one is missing. Demo data
  (`functions/demo_data.py`) is seeded only when `release_env` is a dev
  value and `users` is empty — production is SQLite too, so the driver
  can't be the gate.
- `NoteMetrics` stores both its plain scalar aggregates (`word_count`,
  `note_count`, …) and the Python-computed `metrics` JSON blob, recomputed
  by `src/functions/notes_metrics.py::update_notes_metrics()`.
- All queries go through `db_ops` (`devsetgo-lib`'s `DatabaseOperations`,
  instantiated once in `src/resources.py`). **Gotcha**:
  `db_ops.count_query(query)` wraps whatever `Select` you pass it in its
  own `SELECT count(*) FROM (<your query>)` — pass a plain
  `Select(SomeTable)...`, never `Select(func.count(SomeTable.pkid))` (the
  latter silently always returns `1`).

### Rendering user content
Never emit a note body with `|safe`. Use the `sanitize_html` filter (nh3)
or `render_markdown` (markdown-it-py, raw HTML escaped, then sanitized);
both live in `src/functions/sanitize.py` and fail closed to escaping if
the package is missing. Anything that acts (re-analysis, AI fix, logout)
is a `POST` with a `303` redirect, never a `GET`: a cross-site top-level
`GET` carries `SameSite=Lax` cookies.
Every `POST` needs the session's CSRF token (`functions/csrf.py`): a form
includes `{{ csrf_field() }}` (career forms use pydantic-schemaforms or the
`csrf_token` context value), and `fetch()`/htmx send the `X-CSRF-Token`
header from `<meta name="csrf-token">` (`base_app.html`; `<body hx-headers>`
covers htmx). Routes depend on `require_csrf` after the login check
(`LOGGED_IN_POST` in notes/web_links/about). `tests/test_csrf_forms.py`
fails for any POST form in a template without the token. Only
`/csp-report` and the Mailgun webhook (signature-checked) are exempt.

### Content-Security-Policy
`src/functions/security_headers.py` sends a CSP with a per-request nonce
(Report-Only until `CSP_ENFORCE=True`; violations are logged via
`POST /csp-report`). Every `<script>` tag, inline or not, needs
`nonce="{{ csp_nonce() }}"`. pydantic-schemaforms gets the same nonce
from the `csp_nonces()` context the middleware opens per request; never
pass it per call or regex it in. Don't set htmx's `inlineScriptNonce`: it
puts the nonce on every script in every swapped fragment, which defeats the
policy. A fragment that needs a script (a SchemaForms form) is rendered as
a full page instead. Never write inline event handlers
(`onclick="..."`): attach listeners from a nonce'd script. Never load a
script, stylesheet or font from a CDN: vendor it under
`static/vendor/<lib>-<version>/` and follow `static/vendor/README.md`
(it records sources and `SHA256SUMS`; pre-commit hooks skip that folder).
A new outside host the browser must reach (an embed, an API called from
JS) needs adding to `build_csp()`. `/docs`, `/redoc` and `/openapi.json`
exist only in a dev `release_env`.
Write template comments as `{# #}`, never `<!-- -->` (HTML comments ship
to every visitor). The middleware also sends `Cache-Control: no-store` on
every non-static response that doesn't set its own, so a route that
should be cacheable must set `Cache-Control` itself.

### Optional-dependency pattern
`selenium`/`webdriver_manager`, `silly` and `tqdm` are pinned in
`requirements/optional.txt`, not `prd.txt`, so neither the production image
nor `make install-dev` installs them (`make install-optional` does). They
used to be commented-out lines in `prd.txt`, but the dependency-update tool
that rewrites these files drops every comment, so keep explanations here and
in `PROJECT_STATUS.md`, never in the requirements files. `openai` and
`nameparser` are in `prd.txt` because note AI analysis and person-name
filtering depend on them. Every module that uses any
of these still guards the import — `src/functions/_optional_deps.py` provides
no-op fallbacks for `tqdm`; `ai.py`, `youtube_helper.py`,
`link_preview.py`, `demo_data.py` each wrap their optional import in `try/except
ImportError` and either no-op or raise a clear `RuntimeError` at
*call time* (for OpenAI, `get_client()`/`require_client()` in `openai_api.py` build the
client lazily and say separately whether the package or `OPENAI_KEY` is
missing). Screenshot capture needs `selenium` *and* a Chrome binary at
`/usr/bin/google-chrome`; the production image has neither, so previews
are simply skipped there (logged once, never an error). The app must
always boot and serve pages with none of these
installed — when adding a new optional integration, follow this same
pattern rather than a hard top-level import.

### Settings
`src/settings.py` (pydantic-settings, reads `.env`). Notable fields:
`db_driver`, `webauthn_rp_id`/`webauthn_origin` (must match how the app is
actually accessed — see gotcha below), `registration_bootstrap_token`,
`https_only`/`same_site`/`max_age` (session cookie behavior),
`admin_user`. `.env.sample` (local dev) documents every var with a
placeholder and must be kept in sync when adding new settings, as must
`deploy/.env.pre-prd` (production template) for anything production needs.
Outside a dev `release_env`, `require_production_secrets` refuses to start
when `session_secret_key` is missing or under 32 characters (uvicorn runs
several workers; a per-process random key would make them reject each
other's cookies) or when any setting still holds the template's
`__FILL_ME__` marker. `hide_input_in_errors` keeps a failed validation
from printing PHRASE/SALT/keys into the startup log. `echo` defaults to off since it logs every bound parameter.

`dev_fake_login_allowed` (a property, not a raw field) is the pattern to
follow for any other dev-only bypass: it requires **both** an explicit
opt-in flag and `release_env` matching an explicit allowlist of known
non-prod values, so a single misconfigured var can't accidentally expose
it — see `GET /users/dev-login` in `src/endpoints/users.py` for the
consuming side (returns 404, not a refusal, when disallowed).

### Deployment
Everything the server needs lives in `deploy/` (`docker-compose.yml`,
`.env.pre-prd`, `common.env.sample`, `db-backup.sh`, and a `README.md` with
the setup steps), which is copied to the server as one folder. Production is
one container on one server behind Traefik, with the SQLite file on the
`mrie-db` volume at `/app/sqlite_db` and logs on `mrie-logs` at `/app/logs`
(volume names pinned with `name:`, so they don't depend on the folder name).
`static/` is baked into the image, not a volume: About-page uploads are
already in the DB, and a volume over `static/img` would keep serving the
first image's files after every later build. The compose file pins
`RELEASE_ENV=prd`, `DEV_FAKE_LOGIN_ENABLED=False` and the DB/log paths in
`environment:`, which beats `.env`. Traefik redirects `www.` to the bare
domain, because WebAuthn verifies a single exact `WEBAUTHN_ORIGIN`. Never scale it past one container, and keep the volume
on local disk: WAL needs shared-memory locking that NFS/SMB don't provide.
The image's `CMD` runs `alembic upgrade head` then `exec`s uvicorn
(`WEB_CONCURRENCY=2` workers sharing the file). uvicorn must trust
Traefik's forwarded headers (`FORWARDED_ALLOW_IPS`, `*` in compose since
port 5000 is unpublished), or `url_for()` emits `http://` asset URLs on the
https site. The image is pinned to a version tag (no `latest`, by the owner's
choice): `make release` updates the `image:` line through bumpcalver's
`regex` file entry, and `pull_policy: missing` pulls it once.
Secrets are Docker secrets, not `.env` values: `phrase`, `salt` and
`openai_key` are mounted from `SHARED_SECRETS_DIR` (default
`/opt/docker/shared/secrets`) at `/run/secrets/<name>`, and
`src/settings.py` reads any file there whose name matches a setting
(`secrets_dir`, only when the directory exists). A real env var or `.env`
value still wins, so local dev is unchanged. Shared non-secret config
(logging, timezone) comes from `SHARED_CONFIG_FILE` (see
`deploy/common.env.sample`) and is overridden by the app's own `.env`. `PHRASE`
and `SALT` must stay identical to what the notes were encrypted with. The
compose file is meant to be copied into a server repo: keep it
self-contained (no relative build context). Back up with `deploy/db-backup.sh` (`make db-backup`), which uses SQLite's online
backup API, never a plain `cp` of a live WAL database.

### Static assets
`src/resources.py::static_version(path)` is a Jinja global that returns a
file's mtime for cache-busting (`?v=...`). Any `<script src="{{
url_for('statics', ...) }}">` should go through it — a stale cached copy
of `static/js/webauthn.js` was the direct cause of a hard-to-diagnose bug
(see `PROJECT_STATUS.md`).
Vendored libraries go through it too
(`path='vendor/...'`), even though their folder names already carry the version.

## Gotchas

- **WebAuthn origin/rp_id matching is exact.** Access the app as
  `http://localhost:5000`, not `127.0.0.1` or a forwarded/tunneled URL,
  unless `WEBAUTHN_RP_ID`/`WEBAUTHN_ORIGIN` are overridden to match.
- **`HTTPS_ONLY=True` in `.env` breaks passkey login over plain HTTP** —
  the session cookie gets marked `Secure` and a browser won't send it
  over `http://`, and the WebAuthn challenge lives in that session between
  the "begin" and "complete" calls.
- **In-memory SQLite resets on every restart**, including `--reload`
  restarts triggered by file edits — don't be surprised by having to
  re-register a passkey mid-session locally.

## Task routing (Claude Code)

Decide where work runs before starting it. Anything in the main session is
re-sent on every later turn; a sub-agent's tokens are paid once and only its
summary comes back.

- **Inline (main session)**, the default: debugging or investigation that
  needs reasoning as you go, design still open, changes coupled to context
  already loaded, small targeted edits.
- **Fresh sub-agent on a cheaper model** (`sonnet`; `haiku` for purely
  mechanical edits): output you won't need again or work that splits into
  independent pieces. Log/CI triage, test runs, broad searches, bulk or
  repetitive edits, scaffolding (including test files once the behaviour is
  decided), migrations from a written spec, independent review passes, and
  reading long library docs for a specific answer.
- **Fork** (inherits the conversation, same model): a side task that needs
  the context so far but whose tool output shouldn't stay in it.

When delegating, decide the approach first and write a spec the sub-agent
can follow without design decisions: exact files, what to change, a pattern
to copy (e.g. `tests/test_career_policy.py` for career route tests),
constraints (synthetic data only, `tests/helpers.py` for second users), and
how to verify. Review the diff and run `make test` yourself before reporting
done. If unsure, do it inline.

Career module slices (`docs/career/E0_ASSESSMENT.md` section 4) are committed
one per slice as soon as `make test` passes. Never push without asking.
