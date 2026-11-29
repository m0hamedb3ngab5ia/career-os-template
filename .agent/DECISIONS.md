# Decisions

Stable design knowledge and intentional tradeoffs, so agents don't re-litigate them. Link to existing
docs instead of copying. Format: `~/.agent-learning/PROTOCOL.md`.

## Master profile as single source of truth
Decision: every résumé bullet, cover-letter claim, and form answer must trace to `profile/master.yaml`; fabrication is a hard fail.
Reason: keeps generated content truthful and auditable against one owned source.
Scope: repo
Relevant: ARCHITECTURE.md#Principles, CLAUDE.md (Hard rules)
Date: 2026-09-26

## Subscription-first LLM execution, no API key
Decision: all LLM work runs through the Claude Code subscription (skills in `.claude/skills/`, headless via `claude -p`); no Anthropic API key in the repo.
Reason: avoids per-token API billing and keeps LLM invocation auditable/scriptable via one interface.
Scope: repo
Relevant: ARCHITECTURE.md#Principles, ARCHITECTURE.md#Where the LLM runs
Date: 2026-09-26

## Autonomy tiers gate auto-submit
Decision: jobs are tiered A (dream firms, never auto-submit), B (strong fit, auto-submit after QA pass), C (volume, auto-submit, no cover letter unless required), with a per-job `Override` column.
Reason: bounds automation risk by how much the candidate cares about a given application.
Scope: repo
Relevant: ARCHITECTURE.md#Autonomy tiers
Date: 2026-09-26

## CI runs only in the public template
Decision: the GitHub Actions test workflow is skipped when `github.event.repository.private` is true; private-repo syncs are verified locally instead.
Reason: the private repo has a small Actions quota, so CI would exhaust it quickly.
Scope: repo
Relevant: .github/workflows/tests.yml
Date: 2026-09-26

## TDD required; tests never read private data
Decision: every code PR follows red-green-refactor with unit + integration tests, and tests may only read the repo itself (`examples/`, `tests/fixtures/`, tmp) — never `profile/`, `config/`, `data/` or `$HOME`.
Reason: keeps the test suite runnable in CI (which has no personal data) and prevents tests from silently depending on a developer's local, gitignored files.
Scope: repo
Relevant: CLAUDE.md (Testing (TDD))
Date: 2026-09-26

## Personal data lives outside the committed repo
Decision: `profile/`, `config/`, `data/`, `CLAUDE.local.md`, `.reviews/` are gitignored; `careeros init` populates them from `examples/` (a fictional candidate) or symlinks a private repo via `--link`.
Reason: lets the codebase be public and shareable while each user's personal job-search data stays local/private.
Scope: repo
Relevant: ARCHITECTURE.md#Principles, .gitignore, AGENTS.md
Date: 2026-09-25

## Built UI bundle is committed, not built at install time
Decision: `ui/` (TypeScript/npm) is built to `src/careeros/ui/static` and that output is committed and packaged (`tool.setuptools.package-data`); CI fails if the committed bundle doesn't match a fresh build.
Reason: lets `careeros ui` run for users without Node installed, while still catching a stale bundle in review.
Scope: repo
Relevant: pyproject.toml (package-data), .github/workflows/tests.yml (ui job: "Committed bundle is up to date")
Date: 2026-09-26

## Test speed: parallel local, sharded CI, coverage on main only
Decision: `-n auto` in addopts; YAML via `CSafeLoader` (falls back to `SafeLoader`); CI PR runs split into hash shards (`tests/conftest.py`) behind one aggregator job named `pytest` (the required check); `--cov` only on main pushes (whole suite, one job). pytest-testmon was tried and dropped: no win over path / `-k` selection.
Reason: full local suite 4m55s -> ~80s; PR check ~5.5 min -> ~2 min with 4 shards, same tests (shard union = full suite). Coverage under xdist costs ~1.8x, so PRs skip it.
Scope: repo
Relevant: pyproject.toml (addopts), tests/conftest.py (pytest_collection_modifyitems), .github/workflows/tests.yml, CLAUDE.md#Testing
Date: 2026-10-11

## LinkedIn Jobs scan: one read-only exception to "never automate LinkedIn"
Decision: the hard rule stays for every LinkedIn action except one: when the user asks in chat, the `job-alerts`
skill may read LinkedIn Jobs search results in the user's own signed-in Chrome (Claude in Chrome) to list
company + title + location + LinkedIn job link, then find each company's own board and apply there. Allowed: open a
`linkedin.com/jobs/search/` URL, read text, scroll the list, next-page clicks. Not allowed: job-card, Apply, Easy
Apply, Save, Connect, Message or Follow clicks; typing; profile/people/company pages; filters. Gates: opt-in
`linkedin_jobs.enabled`, refuses when `CAREEROS_RUN_ID` is set, daily cap `max_pages_per_day` (default 5) counted in
`data/linkedin_scan.log`, stop on any CAPTCHA, warning or restriction. Never browser pane, Playwright, CDP, headless
or direct HTTP. Job-alert emails stay the default source.
Reason: user (2026-11-28): "not so we have full agentic control of LinkedIn, but just so we get the job postings ...
see what company has what position open, and then go from there on our own"; many roles show up only there.
Risk accepted by the user: LinkedIn User Agreement 8.2 bans bots, crawlers, scrapers and automated access at any pace,
and its prohibited-software policy names extensions that scrape; an account restriction would also cut off LinkedIn
outreach. Pace and the cap limit the blast radius, they do not make it compliant; random dwell was dropped as
theatre (Codex critique). Narrower alternative rejected: reading one user-opened job page only, since add-job already
does that from a screenshot and it does not answer "who has what open".
Reasoned by: human (the exception and the risk), agent (accepted) for the gates.
Scope: repo
Relevant: CLAUDE.md (Hard rules), .claude/skills/job-alerts/SKILL.md, examples/config/companies.yaml (linkedin_jobs), docs/product/OPEN_QUESTIONS.md Q-016, USR-029
Date: 2026-11-28
