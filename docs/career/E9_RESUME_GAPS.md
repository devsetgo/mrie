# E9 — Gap review and résumé improvement

Status: E9a–E9d built (merged to dev 2026-12-15). E9e decided and built 2026-12-18 (section "E9e" below).

## Why

Many "not met" results in fit assessments come from experience that the
owner has but that isn't written down anywhere the assessment can see.
Assessments read the structured **career profile** (`_profile_facts()` in
`functions/career/qualification.py`). They never read the résumé file;
résumés appear in the prompt only as labels. So there are two separate
problems:

1. **Missing from the profile.** The assessment can't credit it, so fit
   scores are too low.
2. **Missing from the résumé.** An employer can't see it, even after the
   profile is fixed.

E9 finds recurring gaps across assessments and lets the owner explain each
one. Explained gaps become profile facts, and facts the résumé lacks go on
a résumé worklist. Gaps the owner really has go on a learning list.

## Decisions (owner, 2026-12-14)

| Question | Decision |
|---|---|
| How "not on résumé" is detected | From assessments (missing profile facts). Each fact added is then checked against the default approved résumé's text, with no AI |
| How gaps from many jobs are grouped | One AI grouping call (through `spend.py`) clusters gap texts into themes |
| What "I have this" does | The owner writes a profile fact. It goes into the profile draft (approved as usual); then the owner picks which affected jobs to re-assess, shown with cost. Nothing re-assesses automatically |
| Gaps the owner really has | Kept as a learning list, ranked by how many jobs ask for them |

## Gap items (deterministic, no AI)

They come from the **newest assessment** of each opportunity that isn't
dismissed (one user's rows only). A job that may have closed stays in: it
still shows what employers ask for. Items are **not stored**. They are read
from the encrypted assessment results on each page load, so a re-assessment
or a dismissal changes the report with no copy to keep in step:

| Source in `QualificationOutput` | Becomes a gap item when |
|---|---|
| `job_requirements.mandatory_requirements[]` | `match` is `not_met`, `partially_met` or `unknown` |
| `job_requirements.education` | `candidate_meets` is `not_met` |
| `barriers[]` | always (severity kept) |
| `dimensions[]` | `match` is 0 or 1, or `None` (not enough evidence) |

An item carries its kind, the requirement/claim text, the match/severity,
and the cited job paragraphs (from the assessed snapshot). Work
authorization is left out: it isn't a résumé gap.

## Themes (AI grouping)

- New task row `career_gap_grouping` in `openai_api.TASKS`, with its own
  `CAREER_GAP_MODEL` setting and no fallback to `OPENAI_MODEL`. A model
  without an `OPENAI_MODEL_PRICES` entry is refused, as for every career
  task. Reserve/settle through `spend.py`.
- **Input: gap texts only** (requirement and claim text, which comes from
  public job postings) plus the labels of existing themes. No profile facts,
  résumé text, employer or salary.
- Output (JSON mode, validated, rejected if invalid rather than repaired):
  `themes: [{label, item_ids}]`. Every input id must appear exactly once.
  An existing theme's label may be reused, so new items join it.
- Prompt versioned in `functions/career/prompts/gap_grouping_v1.txt`, with its
  hash stored on each grouping run (as for qualification).
- Runs on demand (a "Group new gaps" button with the estimated cost), only
  over items not yet in a theme. The owner can move an item to another
  theme, or rename or merge themes, by hand. Themes the owner has decided on
  are never relabelled by a later run.

## Triage

Each theme has a status: `open`, `have_it`, `real_gap` or `not_relevant`,
plus a free-text note. It also shows how many open jobs it appears in and
the items behind it (job title, requirement text, cited paragraphs).

- **I have this.** A form for one fact: which employment record (or
  Leadership/Skills/Projects), a statement, and an optional metric value and
  unit. It is added to the **profile draft** through
  `versioned_store` with `verification="owner_confirmed"` and
  `source_ref="gap:<theme id>"`. Approving the draft works exactly as today.
  After approval the theme lists its affected jobs with a "Re-assess
  selected (n × est. $x)" button, which queues ordinary qualification work
  items. Nothing is re-assessed automatically.
- **Real gap.** Moves the theme to the learning list.
- **Not relevant.** Hides the theme. New items from later assessments can
  reopen it, and it is marked as reopened.

## Résumé check and worklist (no AI)

- For each fact added through gap review (`source_ref` starting `gap:`),
  check the **default approved résumé's** extracted text. The fact counts as
  "on résumé" when every distinctive term of the theme label (lower-cased,
  stop words dropped) appears in that text. Otherwise it is "not on résumé
  yet".
- The owner can override this ("it's there, worded differently").
- Uploading a new résumé re-runs the check; facts it now covers leave the
  worklist.
- Worklist page: facts not on the résumé, grouped by role, each with how many
  jobs asked for it. It is a to-do list for editing the résumé by hand.
  Writing the résumé is out of scope.

## Learning list

Themes marked `real_gap`, ranked by the number of open jobs that ask for
them, with the note and a link to the jobs.

## Data

Built in E9a: only the user's decisions are stored. Both tables have
`user_id`; every query filters on it, with no admin bypass. Both are in
`export_service.EXPORTED_TABLES`:

- `CareerGapThemes`: `encrypted_label`, `status`, `encrypted_note`,
  `decided_at`. The label is encrypted because barrier text can echo the
  candidate.
- `CareerGapThemeTexts`: `text_hash` (sha256 of user id + normalized text,
  unique per user) -> `theme_id`. E9a maps one text to one theme; E9b maps
  several texts to one theme.

Later slices add `CareerGapGroupingRuns` (E9b: `prompt_hash`, `model`,
`item_count`, `ledger_id`, `outcome`) and `CareerGapResumeChecks` (E9d:
`fact_id`, `theme_id`, `resume_id`, `on_resume`, `overridden`).

## Slices

| Slice | Contents | AI |
|---|---|---|
| **E9a** | Tables + migration, gap extraction (on assessment success and a backfill over current assessments), a Gaps page with items grouped by exact normalized text, triage statuses | none |
| **E9b** | `career_gap_grouping` task, `CAREER_GAP_MODEL`, prompt v1, grouping run with spend reserve/settle, manual move/rename/merge | 1 call per run |
| **E9c** | "I have this" → fact into the profile draft; after approval, re-assess selected jobs with cost shown | qualification (existing), only on request |
| **E9d** | Résumé check, override, re-check on upload; worklist page; learning list page | none |
| **E9e** | Your answer on a gap, reviewed: free-text answer per theme, one review call against the default résumé, `partial` status (see below) | 1 call per review |

Each slice comes with tests in the style of `tests/test_career_*.py`, uses
synthetic data, and is committed once `make test` passes.

## Open points (not blocking E9a)

- The term-match rule in the résumé check is deliberately simple; tune it
  on real data after E9d.
- Whether a dimension-level gap (for example "domain") is useful as a theme,
  or just noise. Watch it in E9a and drop the kind if it is noise.

## E9e — your answer, reviewed (decided and built 2026-12-18)

Why: not every gap is "I have this" or "I don't". The owner has related or
partial experience and needs to say so in their own words, then hear how to
show it on the résumé. The 2026-12-14 investigation questions are answered
by the owner's decisions:

| Question | Decision |
|---|---|
| What it is for | One gap theme at a time: the owner writes what they have done, the AI reviews it. No chat, no new résumé versions |
| Interaction | One call per click. The owner revises the answer (for example, answering the review's questions) and asks again |
| What the model may see | The theme label, the gap texts with up to two posting quotes each, the answer, the profile's role labels, and the **default résumé's text**. Never a job title, a posting's employer, the note or assessment results |
| Where its output goes | Shown under the answer. Suggested status is one click (the owner's); suggested facts prefill E9c's form, so they still go through the profile draft. Résumé changes are text for the owner to apply in their own document |
| Status | New `partial` status: takes profile facts like `have_it`, stays on the learning list like `real_gap` |
| Storage | The answer and the latest review only, encrypted on `CareerGapThemes` (`encrypted_answer`, `encrypted_analysis`, `analyzed_at`). A merge carries the answer to a target theme that has none |
| Cost | Task `career_gap_coaching`, `CAREER_GAP_COACH_MODEL` (no fallback), spend operation `gap_coaching`; the page shows the most one review can cost |

The review (`functions/career/gap_coaching.py`, prompt
`prompts/gap_coaching_v1.txt`, its hash stored with each review) is JSON:
a verdict (`covers` / `partly` / `not_covered`, suggesting `have_it` /
`partial` / `real_gap`), a short summary, what is still missing, questions,
up to five résumé edits (a line to reword or a new line, with its role) and
up to three profile facts. An answer that breaks any rule is rejected, not
repaired; a failed, refused or rejected review keeps the answer and the
previous review.

Possible later: drafting a whole résumé version from approved facts (a new
upload-like version, never an edit) if the per-gap edits prove too
piecemeal.
