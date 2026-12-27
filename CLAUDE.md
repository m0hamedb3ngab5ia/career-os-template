# career-os — working rules for Claude

Job-search automation for one person, "the candidate". Architecture: always read `ARCHITECTURE.md` `## Principles` + its heading index (`rg -n '^## ' ARCHITECTURE.md`); read other sections only when task touches them (e.g. runs, QA, credentials, retention, company policy). `TODO.md`: read only when picking new work.
Candidate name/facts only from `profile/master.yaml: identity`; never hardcode.
Personal context (who candidate is, where private files live): gitignored `CLAUDE.local.md`; read if present, never copy into committed files.

## Hard rules
- Never fabricate résumé facts. Only `profile/master.yaml` bullets by id; numbers frozen; placeholder bullets never used.
- Never guess legal/EEO/salary answers: `profile/standard_answers.yaml` or Action Item.
- Never automate LinkedIn actions: no applying, Easy Apply, messaging, connecting, posting, saving, or profile/people browsing; outreach is draft only. One exception, LinkedIn Jobs scan (`job-alerts` skill): read job search results in the user's own Chrome, only when they ask in chat; opt-in, daily page cap, never in a run, schedule or headless. Two, LinkedIn send (user 2026-12-12): Claude may send a LinkedIn message or connection note only after the user approves that exact text in chat, one at a time, from their own Chrome, max 10 a day, never in a run, schedule, headless or bulk (`.agent/DECISIONS.md`).
- Never click submit twice. Never bypass `qa-review`.
- No Anthropic API key in repo. LLM work = agent CLI running the skills (`claude -p` default; Codex/Gemini via `pipeline.yaml: llm.cli`).
- Uncertain → `careeros action add` (Action Items tab), not guess.
- Never commit personal data. Gitignored: `profile/`, `config/`, `CLAUDE.local.md`, `data/`, `.reviews/`. Committed examples use fictional candidate in `examples/`. Terms in `profile/confidential_terms.yaml` never appear in any artifact or committed file.

## Who does what
- Claude Duet (phone assistant): watches mail and digests, flags deadlines and replies, drafts follow-ups, ranks jobs, and sends requests here. Duet never submits applications.
- Claude Code on the laptop: runs career-os and does all filling and submitting of applications, within the hard rules above.

## Setup
- `python3 -m venv .venv && .venv/bin/pip install -e ".[test]"`
- `.venv/bin/careeros init` copies `examples/{profile,config}` → `profile/`, `config/` (never overwrites); `careeros init --link <private-dir>` symlinks them (+ `CLAUDE.local.md`) from private repo. Other commands exit "run `careeros init`" until then.
- `.venv/bin/careeros doctor [--quiet]`: setup checklist, exit 1 on FAIL (example data left, broken YAML, unknown bullet_priority ids, no `claude`). `prepare-job` / `apply-job` run it first. New user: `docs/GETTING_STARTED.md`.

## Commands
Feature catalogue (everything the app can do, by task): `docs/CATALOGUE.md`; keep it current when adding a skill or command (`tests/test_catalogue.py`). Full CLI + API reference (subcommands, flags, exit codes, endpoints): `docs/COMMANDS.md`. Read before running or changing any `careeros` command or `/api` route. Most used:
- `.venv/bin/careeros doctor`, `ui [--no-open]`, `scout --sync`, `jobs list`, `run list|show <id>`
- `.venv/bin/python -m pytest -q`

## Skills (`.claude/skills/`)
`add-job` (screenshot/photo of a posting, or posting text with no URL → find real URL → `job add` → prepare-job → staged apply + outreach → one numbered approval list; send nothing unapproved) · `onboard` (new user: "set me up" → clone-to-first-application checklist, resumes from `careeros doctor`) · `job-alerts` (LinkedIn alert emails in Gmail → `careeros company find-board` → verified `boards:`) · `prepare-job` (score-job → tailor-resume → write-cover-letter → qa-review) · `review-resume` · `edit-resume` · `apply-job` (Chrome) · `extract-master` (master résumé → `careeros resume propose-master` → pending master.yaml diff; approve/reject `POST /api/profile/master/proposal/approve|reject`) · `answer-question` · `inbox-sync` · `find-contacts` · `draft-outreach` · `learn-voice` · `writing-standard` (per-genre writing standard from the candidate's feedback + edits; writing skills run it themselves; all drafting follows `.claude/skills/_shared/writing_algorithm.md`) · `advice` (verdict on outside advice → `.agent/ADVICE.md`) · `today` (dashboard in chat, read-only) · `interview-prep` (`JOB/interview_prep.md` from master.yaml ids)
UI is a dashboard only (Today + Jobs); chat equivalents: `docs/CHAT.md`.
New chat about the job search: run `/today` first; process: docs/PROCESS.md.
A message starting `career-os digest:` was pasted from the email digest: do that task with the normal skills and gates (sends still need a yes; LinkedIn stays manual), then `careeros action done <id>` only for each item the prompt points to (`careeros action list --job`/`--type`) that is actually resolved (approved, skipped, sent or answered). "Look at the email" = read the newest `career-os · Jobs` email in Gmail (Claude in Chrome, read-only) and treat its paste-prompts as pasted. Emails: `career-os · Jobs` (act on) and `career-os · Telemetry` (pipeline health).

## Gotchas
- `.venv` in iCloud-synced folder gets macOS hidden flag + "* 2.py" duplicates; keep checkout outside iCloud. `import careeros` breaks → `chflags -R nohidden .venv` or `PYTHONPATH=src`.
- Worktree: shared `.venv` imports another checkout's `src/`; prefix pytest + openapi regen with `PYTHONPATH=src`.
- Tracker default `data/JobTracker.xlsx` (override `config/pipeline.yaml: paths.tracker_xlsx`). Write only via `careeros.tracker.Tracker` or `careeros` CLI (atomic). Excel has it open → ops queue to `.pending.json`; `careeros tracker flush`.
- `data/` gitignored; regenerable via scout.
- Gmail = Claude in Chrome (read-only, its own tab), not the Gmail MCP connector; headless runs use `claude -p --chrome`.
- `profile/voice/samples/` empty until candidate adds samples → cover letters `voice_verified: false`.

## Testing (TDD), required for every code PR
Read `docs/TESTING.md` before writing or running tests (failing test first; unit vs integration; run commands). Bug → failing test first.
- Behaviour change: prove it with the `verify-careeros` skill (sandboxed CLI/UI, fictional candidate) and update its feature file in the same PR.
- Local full `.venv/bin/python -m pytest -q` is the gate before pushing a code PR. The private repo has no CI.

## Git / PR workflow
- Never push to `main`. One branch per change (`feat/…`, `fix/…`, `docs/…`); `gh pr create`. Stacked PRs ok: `--base` = parent branch; GitHub retargets children on parent merge.
- `/review <PR>` for code PRs when useful.

## Learning
Closing a TODO gap = a `docs/CODE_REVIEW_PROMPT.md` check for its failure class + a test that would have caught it + a telemetry line that would have shown it, or a stated reason why not (user 2026-12-21). Report numbers as percent first.
Lessons `.agent/LESSONS.md`, decisions `.agent/DECISIONS.md` (search, don't load whole); promoted rules go here.

## Work docs
Streams in `docs/work/<slug>/`; branch `work/<slug>`; requirements stay in `docs/product/` (link IDs).
