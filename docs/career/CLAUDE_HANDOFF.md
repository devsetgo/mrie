# Claude Code handoff — MRIE Career module

**Read first:** `CAREER_MODULE_DESIGN.md` is the implementation baseline. Existing repository instructions (`CLAUDE.md`, `PROJECT_STATUS.md`, tests and current source) govern repository conventions. This handoff does not authorize changing production, pushing commits, or using actual personal information.

## Suggested initial prompt for Claude Code

```text
We are extending the existing devsetgo/mrie application with a private Career
Intelligence module. Read CAREER_MODULE_DESIGN.md in full and the repository's
current CLAUDE.md and PROJECT_STATUS.md. The design is the product and
architecture baseline; verify it against current source before writing code.

Pydantic-SchemaForms is required as the default form framework. Review the
installed release's documentation and version-specific Agent Skills before
choosing rendering and validation APIs. Preserve the current FastAPI / HTMX /
Jinja2 / SQLite / Alembic / WebAuthn / Docker architecture. Do not implement a
separate app or multi-agent framework. Existing journal/link/about behavior
must remain unchanged.

First deliver E0 only: a repository-specific implementation assessment and
sequenced plan for E1-E7 with concrete file changes, migration dependencies,
SchemaForms integration options, CSP/CSRF verification, and test coverage.
Identify any differences between the design and current code, and propose
minimal changes where necessary. Run the existing test baseline if the local
environment permits. State failures and blockers accurately. Do not start
large-scale implementation before I review this assessment.

After approval, implement one vertical slice at a time. Manual MVP first,
then durable scheduled discovery. Use synthetic fixtures only: this is a
public repository. Never include actual owner profile, resume, job search
preferences, employer circumstances, private notes, real alerts, tokens or
application records in files, tests, commits, issues or PRs. Never modify the
public About page or read journal contents for this module. Use local private
runtime configuration only when explicitly requested.

No auto-application, no recruiter outreach, no unauthorized scraping. No
public endpoint for cron, no scheduler per Uvicorn worker. Model outputs are
advisory structured data, with evidence validation and deterministic scoring.
No per-job resume rewriting. Preserve human approval and existing data.
Do not deploy, push, publish, or migrate production without my approval.

For each increment report files changed, decisions, requirement/acceptance IDs,
tests run and results, remaining risks, and next smallest useful slice. Update
generic repository docs as appropriate without overwriting current guidance.
```

## E0 review checklist

- [ ] Inspect git status and current branch; preserve unrelated changes.
- [ ] Read repository instructions, current router/auth/session handling, security headers, templating and assets, data models, migrations, AI client, resume extractor, page fetcher, notifications, deployment and tests.
- [ ] Establish baseline test and migration check results; identify environment dependencies rather than silently skipping failures.
- [ ] Verify actual SchemaForms released version, package pins and local asset integration. Prototype one nested/conditional form with synthetic data under existing CSP, including validation errors, HTMX and CSRF. No broad refactor.
- [ ] Verify OpenAI SDK compatibility for strict Pydantic output and web-search tool. Keep production calls disabled; use mocks by default.
- [ ] Confirm DB transaction API suitable for idempotent upserts, atomic leases and outbox. Document concurrency approach.
- [ ] Confirm current notification schema and rendering; recommend minimal compatible extension or separate career outbox.
- [ ] Confirm actual host scheduling approach with owner; no production changes.
- [ ] Map FR/AC IDs from design to small PRs and tests; identify dependencies and any deferred features.
- [ ] Return findings and ask owner to approve engineering changes before E1.

## Implementation review template

```text
Epic / PR:
Requirements and acceptance criteria:
Files changed:
Migrations and backward compatibility:
Security/privacy considerations:
SchemaForms conventions / integration:
Tests run (exact commands and results):
Unverified behavior / blockers:
Decisions or deviations from design:
Deployment considerations (no deployment performed):
Next smallest useful increment:
```

## Confidential configuration boundary

The owner will populate the approved profile and search policy through the private application after development. Any separate private seed file supplied directly by the owner is a local reference only, not a repository artifact. Do not put it in the checkout or use it as test data; do not read it unless the owner explicitly requests private data setup. The generic specification is intentionally independent of the actual candidate.
