# MRIE Career Intelligence — development handoff

Start with **CLAUDE_HANDOFF.md**, then read **CAREER_MODULE_DESIGN.md** (the full requirements and technical design). Both are generic engineering documents, suitable for repository use after owner review.

The specification covers the existing application baseline, functional and security requirements, data model, route map, SchemaForms, public job sources, AI contracts, scoring, durable scheduling, tests, phased release plan and operational runbook.

Suggested workflow: copy these two documents into a local checkout (e.g. `docs/career/`), launch Claude Code from the repository root, and paste the initial prompt in `CLAUDE_HANDOFF.md`. Begin with the E0 repository assessment before editing implementation code. The package does not contain production code or any real career data. No repository or production changes have been made.

A private owner profile seed is delivered separately. Do not copy it into the public Git repository or use it for fixtures, logs, prompts to discovery tools or public documentation. Enter the facts and preferences through the private authenticated module once it exists, after owner review.
