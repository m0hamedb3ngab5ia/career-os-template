# career-os — Architecture

Job-search automation for one candidate. One repo, config-driven, shareable: the code and a fictional
example candidate (`examples/`) are committed; the real candidate's `profile/` and `config/` are not.

## Principles

1. **Master profile is the only source of truth.** Every résumé bullet, cover-letter claim, and form answer must trace to `profile/master.yaml`. Fabrication = hard fail.
2. **Configurable, not hardcoded.** Categories, tiers, keywords, salary floors, blocked countries, templates, autonomy levels live in `config/*.yaml`. Personal facts live in `profile/`.
3. **Uncertain → Action Items, never guess.** Anything the system can't do confidently lands in the `Action Items` tab of the tracker for the candidate.
4. **Self-review.** Every generated artifact goes through `qa` before use. QA results are logged per job.
5. **Subscription first, API never (unless confirmed).** All LLM work runs through an agent CLI on its subscription: Claude Code by default (`claude -p` headless + skills in `.claude/skills/`), or Codex/Gemini CLI via `pipeline.yaml: llm.cli` (REQ-158, best effort). No Anthropic API key in this repo.
6. **One application per company per role family.** Dedup by company + normalized title; cooldown window per company.
7. **Personal data stays private.** `profile/`, `config/`, `CLAUDE.local.md`, `data/` are gitignored. `careeros init`
   creates them from `examples/` or symlinks them from the candidate's own private repo (`--link`).
   `profile/confidential_terms.yaml` lists the current employer's internal names; QA hard-fails any artifact containing one.

## Components

| # | Component | Location | Runs | Status |
|---|-----------|----------|------|--------|
| 0 | Setup | `careeros init` (`src/careeros/bootstrap.py`), `examples/` | once | copy or `--link` |
| 1 | Master profile | `profile/master.yaml`, `profile/standard_answers.yaml`, `profile/confidential_terms.yaml`, `profile/voice/` | — | candidate-owned |
| 2 | Scout | `src/careeros/scout/` | daily | Greenhouse/Lever/Ashby APIs; Handshake; SimplifyJobs new-grad list (`simplify`) |
| 3 | Scorer / categorizer | `.claude/skills/score-job/` | per job | Claude skill |
| 4 | Tailor (résumé) | `.claude/skills/tailor-resume/` + `templates/resume/` | per job ≥ threshold | LaTeX |
| 5 | Writer (cover letter + app questions) | `.claude/skills/write-cover-letter/`, `.claude/skills/answer-question/` | per job | voice from `profile/voice/` |
| 6 | QA gate | `.claude/skills/qa-review/` + `src/careeros/qa.py` + `qa_ext/` | before every submit | truth/keyword/ATS/banned/confidential/specificity |
| 7 | Applier | `src/careeros/apply/` + Chrome (Claude in Chrome) | apply session | one adapter per ATS |
| 8 | Tracker | `src/careeros/tracker.py` → `data/JobTracker.xlsx` (configurable) | always | tabs: Jobs, Action Items, Contacts, Log, Config |
| 9 | Inbox sync | `.claude/skills/inbox-sync/` (Gmail via Claude in Chrome, read-only) | daily | status updates + push on assessment/interview/offer; digest "You moved forward" |
| 10 | Outreach | `.claude/skills/find-contacts/`, `.claude/skills/draft-outreach/` | after apply | draft-only LinkedIn; Gmail drafts only (auto-send deferred); connected / mutuals → tailored by hand (`careeros outreach`) |
| 11 | Runner | `src/careeros/runs/` (`careeros run score\|prepare`) → `data/runs/` | on demand or scheduled | Python ranks and budgets; one headless skill call per job; never applies |
| 12 | Scheduler | `careeros tick` (`runs/tick.py`, `runs/schedule.py`) + macOS LaunchAgent (`careeros schedule install`) | every 15 min | scout, score, prepare, prune when due; quiet hours; catch-up |
| 13 | Storage + advisor | `careeros storage`, `careeros advise [apply <id>]` | after each prune / on demand | suggest-only; a config change only on `advise apply` |

## Data flow

```
scout ──► data/jobs/<job_id>/posting.json
            │
            ▼
        score-job ──► score.json  (category, tier, fit, hard_filter_fails, reasons)
            │ fit >= threshold && no hard fail && not blocklisted
            ▼
      tailor-resume ──► resume.tex/.pdf/.txt
  write-cover-letter ──► cover_letter.md/.pdf
     answer-question ──► answers.json  (per form question)
            │
            ▼
        qa-review ──► qa.json   pass → queue; fail → regenerate once → Action Items
            │
            ▼
         applier  ──► submits (auto_submit allows) OR stages for review (assisted) + Action Item with screenshot
            │         └► submitted/<stamp>/  frozen copy of what went out + form values (manifest.json)
            │
            ▼
         tracker  ──► JobTracker.xlsx row updated (careeros tracker upsert), Log appended
            │
            ▼
      inbox-sync  ──► status changes, interview → push notification + Action Item
            │
        outreach  ──► Contacts tab: name, LinkedIn URL, email (if found), draft msg
```

Unattended, the first half runs in batches (see "Runs and scheduling"): `careeros tick` → scout →
`careeros run score` (score-job per job) → `careeros run prepare` (prepare-job per job) → jobs end `queued` or
`needs_review`. Applying stays a separate, attended step.

## Applications per company (`src/careeros/company_policy.py`)

Pure functions over job records (status.json, score.json, tracker DateApplied, posting close date):
`slots` (submitted in the cap window + reservations whose posting has not closed), `rank_candidates`
(candidates = scored `prepare` or gate-deferred `company_cap` / `cooldown`, read from score.json or the
`skipped` status note; other skips, and postings `careeros prune` stubbed, never compete; similar roles by fit; during a
rejection cooldown, roles that close before it ends first), `gate` (allowed, reason, urgent, closes_at),
`transparency_note`. Close dates: Greenhouse `application_deadline` or a custom metadata field, else the
description text ("apply by", "applications close", "deadline", "closing date", "no later than" + a
date); Lever and Ashby have no deadline field, text only. Unknown = None, and the cooldown applies.
Scout stores it as `closes_at` in posting.json. CLI: `careeros company slots|gate|active|requeue`;
score-job and prepare-job gate before tailoring, apply-job before submitting.

## QA gate checks

`python -m careeros.qa <job_dir>` (`src/careeros/qa.py`) runs every deterministic check and prints one JSON report;
`pass` is false when any hard check fails. The core checks (truth trace, bullet fidelity, number/tool audits,
banned phrases, confidential terms, contact, page count, keyword coverage) live in `qa.py`. The extended checks live
in `src/careeros/qa_ext/` and read the Checker's shared inputs (`pipeline_cfg`, `companies_cfg`, `jobs_dir`,
`outreach`, `contacts`); each writes its findings to an extra report key:

| module | hard checks | soft checks | report key |
|---|---|---|---|
| `company.py` | `wrong_company`: a known company (companies.yaml, other job dirs) that is not this job's, in the letter, a generated answer or an outreach draft | — | `wrong_company_hits` |
| `consistency.py` | `employer_title_consistent` (title/degree/year vs the résumé header), `numbers_consistent` (a restated bullet number) | `letter_experiences_on_resume`, `employer_title_uncertain`, `numbers_paraphrased` | `consistency` |
| `outreach_policy.py` | `outreach_manual_contacts`, `linkedin_draft_only`, `linkedin_note_length` (> 300 chars), `email_autosend_verified`, `thank_you_manual`, `outreach_cold_limit`, `outreach_required_lines` (fixed lines from `qa.yaml: outreach.email_required_lines`), `outreach_json_valid` | `outreach_word_counts` | `outreach_policy` |
| `pdf_fidelity.py` | `pdf_links_clickable`, `pdf_text_matches_resume` | `pdf_text_split_words`, `pdf_hidden_text`, `pdf_fonts_embedded`, `pdf_metadata` | `pdf_fidelity` |

**Bold markup.** Bullet `text` / `variants` and `summary_variants` in `profile/master.yaml` may carry `**bold**`
spans (tech names, metrics). `src/careeros/markup.py` (`strip_bold`, `bold_spans`, `validate_bold`) is the one
parser: `templates/resume/render.py` turns each span into `\textbf{}` (escaping inside it) and writes resume.txt
plain; every truth / number / tool / keyword / consistency check compares stripped text, so markers never change a
verdict. `thin_experience_entry` (hard: every `experience` entry has >= 2 bullets) and `repeated_employer` (hard:
same-company entries adjacent, rendered as one heading). `bold_markup` (hard) rejects invalid markup and `**` outside bullet text / summary in resume.json, and any
`**` in resume.txt; `no_markdown_bold` (hard) rejects `**` in answers and outreach and a stray `**` in the cover
letter; balanced bold in a letter is only the soft `cover_letter_bold`. `careeros doctor` FAILs on invalid markup
in master.yaml.

`cover_letter_names_company` (hard, in `qa.py`) accepts the company's configured aliases and domain stems. Every
threshold is optional config in `config/qa.yaml` (`consistency:`, `outreach:`, `pdf:`; defaults commented in
`examples/config/qa.yaml`). A job without `outreach.json` or `resume.pdf` skips those checks. `/qa-review` caps
`ats_safety` on the PDF checks and routes each failure to the writer skill that fixes it.

## Job lifecycle (tracker `Status` column)

`found → scored → skipped | queued → prepared → needs_review → applied → screening → interview → offer | rejected | withdrawn | ghosted`

## Autonomy tiers (`config/targets.yaml`)

- **A** — dream firms. Full prep; submit follows `runs.auto_submit` like any tier (put `tier_a` in `manual` to keep it assisted). Outreach prioritized. The user-approved `apply submit` works for any tier.
- **B** — strong fit. Prepared and QA-checked; auto-submit on supported ATS only if you opt in (`auto_submit: true`, off by default). Review only failures.
- **C** — volume. Same opt-in; no cover letter unless required.

Per-job override possible via tracker `Override` column.

Dream-list jobs apply like any other; a **referral ask** is raised in parallel (`src/careeros/referral_first.py`,
`pipeline.yaml: referral_first`): a LinkedIn people-search link plus known names, state in `data/jobs/<id>/referral.json`.
Only `careeros referral got` holds a job from the apply run. Sends stay the candidate's. Research:
`docs/research/referral-first.md`.

## Where the LLM runs

Skills in `.claude/skills/` are invoked two ways, both on the Claude Code subscription (no API key):
- Interactively: `/score-job data/jobs/<id>` inside Claude Code.
- Headless from `careeros run` (one call per job, built from `pipeline.yaml: llm`):

  ```
  claude -p --output-format stream-json --verbose --permission-mode dontAsk \
    --allowedTools <llm.allowed_tools, comma-joined> --session-id <uuid> "/score-job data/jobs/<id>"
  ```

  Why each flag: `-p` runs one prompt and exits. `stream-json` (which requires `--verbose`) prints one JSON event
  per line as it happens, so the runner sees MCP server status (`system/init`), API errors (`authentication_failed`,
  `rate_limit`), rejected rate-limit events and tool `permission_denials` as structured data instead of guessing
  from text, tees the raw stream to `attempts/NNN.stream.jsonl`, and reads the skill's `RESULT:` line from the final
  `result` event. `--output-format json` only prints at the end, so a hung call shows nothing. `dontAsk` denies any
  tool not in `--allowedTools` instead of waiting for a prompt nobody will answer. `--session-id` is recorded per
  attempt so a failed call can be reopened in Claude Code.

  `llm.cli: codex | gemini` (REQ-158) swaps the binary: `codex exec --json --sandbox workspace-write "<prompt>"` or
  `gemini --output-format stream-json --approval-mode auto_edit -p "<prompt>"`, where `<prompt>` is "Read
  .claude/skills/<name>/SKILL.md and follow it for: <args>" (no slash commands there). Their JSONL events map onto
  the same result (`runs/headless.py: feed`). Neither takes a per-tool allowlist: the sandbox / approval mode is the
  only limit, so `--allowedTools`, `--session-id` and the `--chrome` apply path stay Claude-only.

## Runs and scheduling (`src/careeros/runs/`)

Python decides what to work on and when to stop; the LLM only does one skill on one job per call. Config:
`pipeline.yaml: runs`, `schedule`, `llm` (validated; a malformed budget is a ConfigError, runs never guess).
`careeros run score|prepare [--preset ...] [--max-jobs N] [--max-minutes M] [--dry-run]` ranks (freshness first, then
points; `ranking.py`), then runs the loop in `runner.py` / `service.py`. Reference: `docs/COMMANDS.md`.

- **Locks.** `data/runs/runner.lock` is the one pipeline lock: one batch (or headless skill run) at a time; scout and
  prune take it too, so a prune never deletes a folder a batch is preparing. Held = exit 6 (CLI) or `busy` (tick keeps
  the job due). `data/runs/locks/<job_id>.lock`: one worker per job (`careeros job lock|check <id>`); stale locks
  (expired, dead pid) are taken over.
- **Stop reasons** (`run.json: stop_reason`): `completed`, `budget_reached`, `time_budget`, `daily_cap`, `paused`,
  `cancelled` (the run did its job) and `usage_limit`, `auth_required`, `permission_denied`, `timeout`,
  `consecutive_failures`, `doctor_failed`, `error` (needs you). A usage-limit reset time is never parsed; the next slot retries.
- **Retry.** Only the job's own failures count (`data/runs/failures.json`). After `runs.retry.max_attempts` (2) the job
  becomes an Action Item and runs leave it out; its status never changes.
- **Stuck jobs** (`stuck.py`, start of every scheduled apply slot). A `needs_review` job with a mechanical cause
  (apply stalled, a removed review rule, no reason recorded; QA passed, no unapproved essay, submit never clicked)
  goes back to `queued`, at most `runs.stuck.max_retries` (3) times with `backoff_hours` (12) x 2^(n-1) between,
  then one Action Item. A job waiting on the candidate (QA fail, AI essays, the tier's `review_required`, salary/legal/visa/attestation, submit
  clicked, left out by the apply filters) is never requeued and gets exactly one open decision Action Item.
  `careeros doctor` WARNs `stuck_jobs`: percent of prepared jobs older than `alert_days` (2) with neither.
- **Company gate.** Checked before each prepare: `company_cap` / `cooldown` only pass the job over; other blocks record it `skipped`.
- **Board check.** Batch prepare runs then check the job is still listed on its Greenhouse/Ashby/Lever board (one fetch per
  board per run). Gone = `skipped` (`closed:` note), slot to the next job; unreachable or unknown = carry on. A closed skip
  the user undid is never repeated. `run.json: board_check` = checked/gone/unknown/gone_pct.
- **Daily cap.** `targets.yaml: volume.max_applications_per_day` × this month's `season_multiplier`, counted from
  DateApplied. apply-job checks it with `careeros run cap --check` (exit 3 when reached); prepare runs stop at `daily_cap`.
- **Auto-submit.** `runs.auto_submit` decides per attempt whether apply-job may click submit (`CAREEROS_AUTO_SUBMIT=1`)
  or stages the form as `needs_review` with a "review & submit" Action Item. A non-pass safety verdict is always assisted.
- **Scheduler.** `careeros schedule install` writes a per-user LaunchAgent that runs `careeros tick` every
  `schedule.tick_minutes`; a tick (idempotent, `tick.lock`) runs what `schedule.jobs` says is due, in order: scout,
  scout_targets (watched companies' day-one postings), inbox_sync, score, prepare, prune. Quiet hours hold back
  claude-using runs. A nightly score, prepare or apply slot missed while the Mac slept runs once on wake; other missed
  slots collapse into `careeros run catch-up`. A prepare run first frees held jobs whose reason is gone (company slot open
  again, injection flag no longer raised). `careeros run pause|resume` stops and starts all runs.
- **Stall guard** (`guard.py`, every tick). An apply slot missed while the Mac slept, at most 12 h ago, runs once on wake
  (older ones stay `missed`). A claude slot blocked by a fixable cause (claude logged out, Chrome extension, MCP login,
  usage-limit pause) sends one urgent email to self ("URGENT: career-os stalled: <cause>", `Importance: high`,
  `X-Priority: 1`, the digest's SMTP path) with the fix command, once per cause until it clears. With apply enabled,
  48 h without an apply slot that submitted or staged anything sends one such email with the likeliest cause; the
  next applying slot re-arms it. Emails hold the cause and the fix only: no job ids, titles, companies or counts.
  `careeros schedule status` shows all three.
- **History.** `data/runs/<run_id>/run.json` + `attempts/` + `run.log`; `careeros run list|show|status` read them.
- **Storage and advisor.** `careeros storage` reports bytes by category and disk free; `careeros advise [--json]` is
  suggest-only (`advise apply <id>` changes `config/pipeline.yaml` only when called).

## Learning from applications (`src/careeros/learning.py`)

The system gets smarter with every application: a question the candidate answers once is never asked again, and
a hurdle hit on an ATS or at a company is consulted before the next session there.

Unknown question → `answer-question` returns `needs_review` → apply-job opens an Action Item (type `question` /
`salary`) whose text contains the exact question → the candidate answers it once, in the app (Answer on the
item: `POST /api/actions/{id}/answer`) or on the CLI (`careeros action done <id> --answer "<text>"`, or
`careeros learn answer "<question>" "<answer>" [--job <id>] [--company X] [--eeo]`) → `learn_answer` appends an
entry `{key, match, answer, note: "learned <date> from job <id>"}` to `profile/standard_answers.yaml` (general
`answers:`, a per-company `company_answers: {<Company>: [...]}` block, or an `eeo:` value), rewriting only the
new lines so comments and `# INSERT` markers survive, and sets that job's `answers.json` entry to the answer
(`needs_review: false`, `source: learned`) → the item is marked done → the next apply-job fills it through
`answer_for(label, path, company=...)` (company answers first) without asking. `qa.check_standard_answers` and
`careeros doctor` keep validating the file; `learn_answer` refuses empty answers, duplicate keys and any path
under `examples/`.

Hurdles → apply-job ends a session with `careeros learn lesson "<one factual line>" --ats <ats> [--company X]
--job <id>` for each workaround it needed (and lists them in its RESULT `learned[]`) → `learn_lesson` appends
`{id, text, ats, company, job_id, added, tags}` to `profile/apply_lessons.yaml` (created on first use;
`examples/profile/apply_lessons.yaml` ships two fictional ones) → the next apply-job session starts with
`careeros learn list --ats <ats> --company <company> --json` (`lessons_for`: general + this ATS + this company)
and treats the lessons as instructions ("Known hurdles"). The app reads and adds lessons through
`GET/POST /api/learning/lessons`; `careeros doctor` checks the file's shape when it exists.

## Apply telemetry (`src/careeros/telemetry.py`)

Where jobs get stuck, for the developer, not the candidate. `apply fill` appends one labels-only record per attempt
to `data/telemetry/fills.jsonl` (no hook elsewhere: pipeline stops are read from `status.json` history, failed run
attempts and open Action Items). Every `telemetry.sample_size` fills, problems hitting >= `min_jobs` jobs become
`bottleneck` Action Items (fingerprint in Detail, never auto-fixed, not in the candidate digest); `careeros
telemetry digest` / tick (`telemetry.digest`) ranks them with a suggested fix over the notify SMTP path.
Digest layout (`src/careeros/funnel.py`, gap 5): biggest jam first (largest current backlog, its oldest age), then the path
found -> scored -> prepared -> applied -> replied over the last 7 days (percent of found, counts in brackets), problems,
results per source (flag: 5+ found, 0 applied), and runs in the window that stopped early or hit a cap, with the reason.
Bounce rates count only `retro_window_days`.
Scout source health (`src/careeros/scout_health.py`): every scout appends each board's outcome (company, ats, status,
short error, counts) to `data/scout_runs.jsonl` (newest 200 runs); the digest lists each source that failed in the last
`telemetry.scout_runs` runs (percent first) and ranks one failing `scout_streak` runs in a row first. Boards with no
scraper (`ats: custom`) are listed once as "never checked".

## Login credentials (`src/careeros/credentials.py`)

ATS/job-site logins for `/apply-job` live outside the repo and outside `profile/`: `paths.credentials` in
`config/pipeline.yaml` (default `~/.careeros/credentials.yaml`), a `{site: {username, password | secret_ref, notes}}`
mapping written atomically with mode 0600 in a 0700 directory. `credentials.backend: keychain` stores the password in
the macOS login keychain (`security -i`, password hex-encoded on stdin, never argv; service `careeros:<site>`, account
`<site>`) and leaves only `secret_ref` in the file. Passwords shorter than 8 characters are refused.
`careeros creds set|get|list|rm` is the only interface; `get` masks the password unless `--reveal`, `list` never
shows it. `runs/headless.invoke` passes every stream-json line and stderr through `credentials.redactor`, so stored
passwords (file and keychain, raw and JSON-escaped) never reach a run log or result. `careeros doctor` WARNs when the file sits inside a git repo
(louder when not gitignored) or its mode is not 0600; `.gitignore` ignores `credentials.yaml`.
The notify digest's SMTP app password (`careeros-smtp`) lives only in the Keychain, entered through `security`'s own prompt, and is read at send time (`notify.py`).

## Directories

```
career-os/
  ARCHITECTURE.md  README.md  TODO.md  CLAUDE.md  (CLAUDE.local.md: gitignored, personal)
  examples/  config/ + profile/ for the fictional candidate "Alex Example" (copied by `careeros init`)
  config/    targets.yaml  categories.yaml  companies.yaml  qa.yaml  pipeline.yaml        (gitignored)
  profile/   master.yaml  standard_answers.yaml  confidential_terms.yaml  apply_lessons.yaml  voice/  (gitignored)
  templates/ resume/ (LaTeX)  cover_letter/  outreach/  followup_email/
  src/careeros/  bootstrap.py  scout/  apply/ (incl. snapshot.py)  safety/  tracker.py  qa.py  qa_ext/  store.py
                 company_policy.py  outreach.py  retention.py  doctor.py  learning.py  credentials.py  cli.py
                 runs/ (config  ranking  runner  headless  service  policy  locks  failures  store  schedule  tick  launchd)
  .claude/skills/  score-job  tailor-resume  write-cover-letter  answer-question  qa-review  inbox-sync  find-contacts  draft-outreach  apply-job  prepare-job  learn-voice
  data/      jobs/<job_id>/  seen.json  JobTracker.xlsx                                  (gitignored)
             runs/  <run_id>/{run.json, run.log, attempts/NNN.json, NNN.stream.jsonl}  queue-<kind>.json
                    schedule.json  catch_up.json  pause.json  failures.json  storage.jsonl
                    runner.lock  tick.lock  locks/<job_id>.lock  launchd.out.log  launchd.err.log
```

## Retention (`careeros prune`)

`src/careeros/retention.py` plans, then (with `--yes`) applies two rules from `pipeline.yaml: retention`, both
measured from the job's last status change: closed jobs drop apply step screenshots after
`screenshots_after_closed_days` (confirmation shot kept), and never-prepared postings are rewritten as a stub
(`pruned: true`, description cut to a preview) after `unprepared_posting_days`. A stubbed found/scored job is set to
`skipped` (status.json and tracker, queued if the tracker is locked) so it leaves the prepare queue;
`careeros safety check`, score-job and prepare-job refuse a pruned posting. Files it changes:
`screenshots/`, `posting.json` and (for that status move) `status.json` inside `data/jobs/<id>/`; each change is logged in that job's `log.md`.

Run history has two more rules, measured from the run's end: after `run_logs_days` (30, Recommended) a run loses
`run.log` and its raw `attempts/*.stream.jsonl` (run.json and attempts/NNN.json stay for history and the advisor);
after `run_summaries_days` (365, Recommended) the whole `data/runs/<run_id>/` goes. A run still holding the runner
lock is never touched. The scheduler prunes weekly (`schedule.jobs.prune`), and every prune appends a storage
snapshot for `careeros advise`.
