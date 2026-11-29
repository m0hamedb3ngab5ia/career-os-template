# career-os — UI design spec

Status: building. The mockup is signed off; Phase 2 is being built in slices. Built so far: the `careeros ui`
server (SQLite index, file watcher + SSE, `/api/health`, `/api/meta`, `/api/status`, `/api/jobs`, `/api/events`,
`pipeline.yaml: ui`), and the Today, Jobs and Job detail screens (`/api/today`, `/api/jobs/tabs`,
`/api/jobs/export`, `/api/jobs/{id}/files/…` and the Job detail writes, `/api/tracker/sync|open`, and the Today run
controls `/api/runs/catch-up|resume|steps/scout|batches/prepare`), the Contacts and Inbox & follow-ups screens (`/api/contacts`,
`/api/contacts/{job_id}/{name}/mark`, `/api/inbox`, `/api/inbox/{job_id}`; sending, inbox sync from the app and draft
edits are shown off with a reason), the Action Items, Pipeline and Runs screens, Settings (every section, generic
form renderer, Storage & efficiency) and the components sheet (`/kit`). Everything else in this file is not built
yet unless it says so.

## Goals

One local app that replaces opening the xlsx, reading `data/jobs/<id>/*.json` by hand and running CLI commands:

1. **See the pipeline live.** Every job's stage, from `found` to `offer`, with the pre-apply gates (safety verdict,
   QA, tier A review, "needs you") and the post-apply work (inbox classification, follow-ups, contacts).
2. **Act on what needs you.** Action Items as a to-do list; every item's `Link` is a real link.
3. **Run and watch the pipeline.** Scout, prepare, apply, inbox sync, with live progress.
4. **Change settings without editing YAML.** Every option is a form control; the app works on its own.
5. **Phone companion** for the things that don't need a laptop: approve drafts, mark items done, interview alerts.

Minimal, Apple Human Interface Guidelines look and behaviour (see [HIG notes](#hig-notes)).

## Data layer

**Decision: per-job JSON stays canonical; a SQLite index serves the UI; the xlsx stays as an export.**

| Store | Role | Written by |
|---|---|---|
| `data/jobs/<id>/*.json` (`status.json`, `score.json`, `safety.json`, `qa.json`, `apply_session.json`, `contacts.json`, `outreach.json`, …) | source of truth | skills + CLI, unchanged |
| `data/runs/` (`<run_id>/run.json`, `<run_id>/attempts/NNN.json` + `NNN.stream.jsonl`, `<run_id>/run.log`, `queue-<kind>.json`, `schedule.json`, `catch_up.json`, `pause.json`, `failures.json`, `storage.jsonl`, lock files) | source of truth for runs, the schedule, pause, catch-up and storage snapshots | `careeros run`, `careeros tick`, `careeros prune`, `careeros storage`; built |
| `data/careeros.db` (SQLite, WAL mode) | read index for the UI: jobs, prepare candidates, status history, action items, contacts, runs | UI indexer only (rebuildable; delete it or run `careeros ui --reindex` and it rebuilds); built |
| `JobTracker.xlsx` | human-readable export, backup, and the place people already look | `careeros tracker sync`, unchanged |

Run history is already canonical in files (`data/runs/`, written atomically by `src/careeros/runs/store.py`), the
same pattern as the per-job JSON. The SQLite `runs` table is future UI work: the indexer reads `run.json` and the
attempt files; the UI never writes run records itself, it starts runs through the same code as `careeros run`.

Why:

- Skills and the CLI already write the JSON files. Moving the source of truth would mean rewriting every skill.
- The xlsx can't be queried, is slow to open for 1,000+ rows, and is locked while Excel has it open
  (writes go to `JobTracker.xlsx.pending.json`, see `tracker.py`). Fine for a human, poor for a live UI.
- SQLite is a file next to the data: no server, no credentials, one user, and fast filters/sorts/counts.
  **Not Postgres**: one candidate on one machine gains nothing from a database server and pays in setup and ops.
- The index is disposable. `careeros ui --reindex` rebuilds it from the files, so it can never drift for long.

Action Items and Contacts live only in the xlsx today. Phase 2 moves their source of truth into
`data/action_items.json` / per-job `contacts.json` (the xlsx tabs become an export like Jobs), so the UI never has to
write through an Excel lock. Until then, UI writes go through `Tracker` and inherit its lock + pending-queue handling.

UI writes always go through the existing APIs (`Store.set_status`, `Tracker.set_status`, `Tracker.mark_action_done`,
`careeros outreach mark`, …), then the indexer picks up the changed files. The UI never edits JSON directly.

### API types (generated)

The frontend's API types come from FastAPI's OpenAPI schema, not from hand-written copies. A route gets a shape by
annotating its service function with a `TypedDict` (`NotRequired[...]` for keys the backend may leave out); routes
that still return `dict[str, Any]` keep hand-written types in `ui/src/features/*/types.ts`, as do SSE payloads.
Files returned as written (a job's `posting.json`, `score.json`, ..., the run store's pause / catch-up files) are open
mappings in the schema; the feature `types.ts` describes their contents by hand on top of the generated envelope.
After changing a response shape, regenerate and commit both files:

```bash
.venv/bin/python -m careeros.ui.openapi > ui/openapi.json   # sorted keys, no machine-specific values
cd ui && npm run gen:api                                     # openapi.json -> src/api/schema.gen.ts
```

A FastAPI or pydantic bump (`fastapi` is pinned to one minor in the `ui` extra) also requires regenerating both files.

`tests/integration/test_ui_openapi_integration.py` fails when `ui/openapi.json` is stale, and CI fails when
`schema.gen.ts` differs from a fresh `npm run gen:api`. Use the generated types through aliases
(`components["schemas"]["Status"]`) in `ui/src/api/types.ts`. A `TypedDict` return filters the response to its
listed keys, so snapshot the endpoint's JSON first (`tests/fixtures/ui_snapshots/`, refresh with
`CAREEROS_UPDATE_SNAPSHOTS=1`) to prove no key is dropped.

## Live updates

A file watcher (`watchfiles`) on `data/jobs/**`, `data/runs/**`, `data/*.json|yaml` and the tracker path re-indexes the changed job
and pushes an event over **Server-Sent Events** (`/api/events`). The frontend patches its cache from the event.
No polling; works whether the change came from the UI, a terminal, a scheduled routine or a skill.

## Settings model

**Forms only.** Every setting is a switch, field or list that writes YAML directly. There is no "Ask Claude" box:
the UI has to stand on its own as an application, without a Claude Code session behind it.

- **Forms** for keys with a known shape, written back with `ruamel.yaml` round-trip mode so comments, key order and
  the example file's guidance survive. After each save the file is re-loaded with `Settings.load` (same
  `ConfigError` shape checks as the CLI); a failing save is rolled back and the error shown next to the field.
  - `targets.yaml`: candidate, location, categories, thresholds, `tiers` (auto_submit, cover_letter, outreach,
    review_required), `tier_rules` (ordered), `volume`, `safety` (auto_submit_ats, assisted_ats, pause_on,
    "Pause all auto-submit" `pause_auto_submit` (off, Recommended), ghost thresholds, per-code `levels`), `scout`
    (sources, filters).
  - `companies.yaml`: dream_list, blocklist, company_domains, boards.
  - `pipeline.yaml`: paths, notify, outreach (`manual_if_connected`, `manual_if_mutuals`, "Minimum mutual
    connections" `mutuals_threshold`: 1 (Recommended), 1 to 50), and the Runs and Storage & efficiency groups below
    (`runs`, `schedule`, `llm.allowed_tools`, `retention`, `storage`, `advisor`).
  - `qa.yaml`: critic pass threshold, max regenerations, banned phrases.
- Profile, voice and templates are edited outside the UI for now (they are free text, not settings).
- Locked rows show policy that the system enforces and a form can't turn off: LinkedIn is draft-only; thank-you
  notes after interviews are always written by hand; Tier A is never auto-submitted (a run fills and stages it, you submit); runs submit only when `auto_submit` allows; ghost-job
  checks only flag a dream company, never skip it (Safety › Ghost jobs); manual commands share the per-job lock with
  runs (Runs › Before each run).
- Every row the Settings mockup shows is backed by a config key that code reads, or is one of those locked rows.
  "Pause all auto-submit" (`targets.yaml: safety.pause_auto_submit`) makes `careeros safety check` record
  `auto_submit_allowed: false` for every job, so apply-job fills forms and stops before Submit.
- Every option shows its default with "(Recommended)" next to it, the same wording as the comments in
  `examples/config/pipeline.yaml`, and a "Reset to recommended" control per group.
- **Built (screens):** `/settings/<section>` for every section, one generic renderer over `Section.to_dict()`
  plus custom pieces where the mockup needs them (tier cards, budget presets, ranking weights with a live preview of
  the next 5 jobs, the Storage & efficiency overview). API: `GET /api/settings`, `GET /api/settings/{section}`,
  `POST /api/settings/{section}/diff`, `PUT /api/settings/{section}` (422 with per-field errors, 409 on a stale
  version), `POST /api/settings/{section}/reset/{group}`, `POST /api/settings/runs/ranking-preview`, `GET /api/storage`,
  `GET /api/advise`, `POST /api/advise/{id}/apply`, `POST /api/prune {dry_run}`.
- **Built (schema + writes):** `src/careeros/ui/settings_schema/` declares every page as data (one
  `Field` per YAML key: control, range, default, "(Recommended)", locked/read-only, help), and one generic form
  renderer draws them all. `src/careeros/ui/services/settings_io.py` reads a page's effective values, previews a
  change as a diff, and saves several keys across files at once (`runs/yamledit.apply_changes_many`): per-field
  errors first, then the CLI's own loaders; any failure restores every file. A test fails when a key in
  `examples/config` has neither a field nor a reasoned entry in `NOT_IN_UI`.
- **What the form shows is what the pipeline applies.** Values are read with PyYAML (YAML 1.1), the reader every
  CLI loader uses. A value hand-written without quotes that YAML 1.1 misreads (`off` -> false, `yes` -> true,
  10:30 -> 630) comes back with a warning next to its field ("Written without quotes, so the pipeline reads off as
  false. Save this setting to fix it.") and the value the author meant; saving writes it quoted. A check level
  read as a bool is shown as not set, because the check then runs at its built-in level. The writer always quotes
  such strings, so the UI never creates one.

### Settings › Runs

Writes `pipeline.yaml: runs`, `schedule` and `llm.allowed_tools`.

| Group | Controls (default) |
|---|---|
| Budget | preset picker: small (10 score / 2 prepare jobs, 30 min) · **medium (Recommended)** (25 / 5, 90 min) · large (50 / 10, 180 min) · max (150 / 25, 480 min) · custom (three number fields, `runs.custom`). A run stops at whichever limit comes first |
| Timeouts | per job: score 10 min (Recommended), prepare 45 min (Recommended); "Stop the run on a timeout" on (Recommended); stop after 3 failures in a row (Recommended); "When Claude hits your usage limit" (`runs.on_usage_limit`): **stop (Recommended)**, the next scheduled run tries again · pause, stop and pause all runs until you resume |
| Ranking weights | sliders with a live preview of the next 5 jobs and their "why": freshness 60, fresh for 48 h, stale at 30 days, dream bonus 25, deadline bonus 15 within 7 days, fit weight 0.5 (prepare only), retry bonus 30, each marked (Recommended) |
| Retry | attempts per job 2 (Recommended: retry once), then an Action Item on (Recommended) |
| Prepare | "Stop preparing at today's apply cap" on (Recommended); shows today's cap from `careeros run cap` |
| Auto-submit | shown **off and read-only**: "Runs never apply in this version". The `allow` / `manual` rule lists are visible (manual: Tier A, fit ≥ 85 (Recommended), with the fit threshold editable) so the policy can be reviewed before an apply path exists |
| Safety | "Run the setup check first" on (Recommended); required MCP servers for every run (empty (Recommended); the inbox sync job carries its own `gmail`); job lock expiry 120 min (Recommended); locked row "Manual commands during a run: Share the job lock" (a manual command on a job a run holds stops and says so) |
| Allowed tools | the `llm.allowed_tools` list as removable chips (the shipped list (Recommended)); a note that a tool missing here ends a run with "Tool not allowed", never a hang |
| Quiet hours and missed runs | on, 09:00 to 18:00 (Recommended); applies to score, prepare and inbox sync (they use Claude); prune ignores it. "Scout follows quiet hours" (`schedule.scout_quiet_hours`) off (Recommended: scout uses no Claude quota). Time zone: local (Recommended). "Missed runs" (`schedule.missed_runs`): **ask (Recommended)**, one catch-up prompt on Today and Runs · skip, missed slots are dropped. Missed runs never start on their own either way |
| Schedule jobs | one row per job with an enable switch and either an interval or times of day: scout every 3 h (Recommended: 2 to 3), scout target companies every hour (Recommended), inbox sync at 08:00 and 18:00 (off (Recommended) until the inbox-sync skill is finished; shows "needs Gmail login" when its MCP is not authenticated), score nightly at 01:00 (Recommended), prepare nightly at 02:00 (Recommended), prune weekly (Recommended); score and prepare rows take an optional preset override. Tick every 15 min (Recommended); missed after 60 min (Recommended) |
| Scheduler | Install / Uninstall buttons (`careeros schedule install`, `careeros schedule uninstall`) and the agent state from `careeros schedule status` (installed, loaded, last tick) |

`learn_voice`, `extract_master`, `review` and `resume_edit` ignore this list: each has its own fixed tool list and loads project settings only (`--setting-sources project`), so `.claude/settings.local.json` does not apply to them.

### Settings › Storage & efficiency

Reads `careeros storage --json` and `careeros advise --json`; writes `pipeline.yaml: retention`, `storage`, `advisor`.

- **Breakdown chart**: one horizontal stacked bar of bytes by category (postings, résumés and PDFs, screenshots,
  run logs, tracker, other) with the disk's free space beside it. Below it, a small line chart of the
  `data/runs/storage.jsonl` snapshots (one per prune, plus any `careeros storage --snapshot`).
- **Projection**: projected size in 30 and 90 days against the storage budget, with the warning line at
  `storage.warn_at_pct`. Until `advisor.advise_after_days` of snapshots exist it says "Collecting data: N of 14
  days" instead of a projection.
- **Recommendations list**: one row per `careeros advise` recommendation: title, the evidence (e.g. "screenshots are
  61% of data/", "prepare runs average 38 of 45 min"), and the exact YAML change as a diff
  (`retention.screenshots_after_closed_days: 30 → 14`). Rows with a change have an **Apply** button that calls the
  same code as `careeros advise apply <id>` (comment-preserving write, validate, roll back on failure), then
  re-reads the list. Advice-only rows have no button. Nothing is ever applied without the click.
- **Settings** (each with its default):
  - Storage budget 1024 MB (Recommended); warn at 80% of it (Recommended); warn when disk free is under 10% (Recommended).
  - Advise after 14 days of snapshots (Recommended); suggest loosening retention after prune removed nothing for
    4 weeks (Recommended); run-efficiency advice after 5 runs of a kind (Recommended).
  - Retention: screenshots of closed jobs 30 days (Recommended), keep the confirmation screenshot on (Recommended),
    unprepared postings 90 days (Recommended), run logs 30 days (Recommended), run summaries 365 days (Recommended).
    0 turns a rule off.
  - A "Prune now" button with the dry-run list first (`careeros prune`, then `--yes` on confirm).

## Screens

Desktop 1440×900 (sidebar layout) plus a phone companion at 390×844. Light and dark.

1. **Today**: stat row (applied this week, open action items, upcoming interviews, auto-submit paused or not);
   "Needs you" list of open Action Items, priority H→L, grouped by `Needs` (laptop / phone / anytime), each with a
   clickable Link and a Done control; recent runs (with their stop-reason chip) and **next scheduled runs** (scout,
   score, prepare, prune with their next time from `careeros schedule status`, quiet hours shown as "after 6:00 PM").
   When `data/runs/catch_up.json` holds missed slots, a banner at the top: **"Missed runs — catch up?"** listing what
   was missed ("score: 3 slots since Tue 8:00 PM") with **Catch up** (`careeros run catch-up`) and **Dismiss**
   (`careeros run catch-up --dismiss`). Missed runs never start on their own; the banner is the only way in besides
   the CLI. While runs are paused the stat row shows "Runs paused until …" with Resume.
2. **Pipeline**: the automation funnel (counts: New · Scored · Ready to prepare · Ready to apply · Needs your
   review · Submitted this week), each linking to Jobs filtered to that stage; then Applications as cards grouped
   Applied · Screening · Interview · Offer, with Closed as a count link. Cards show company, role, fit, tier,
   safety, QA state, override; "Move to…" sets status (both `status.json` and the tracker; no drag). Filters (tier,
   category, safety, location) narrow Applications only.
3. **Jobs**: the tracker's Jobs tab as a live table, same columns, inline Status / Override / Notes editing, saved
   views, search, Export xlsx, Open folder. **Column filters** (Excel-style): the filter button on a column header
   opens a menu with sort, a searchable checklist of the column's distinct values with counts (company, location,
   status, tier, category, safety, ATS, QA passed) or a min..max range (fit, QA score; found, applied, closes dates,
   inclusive), Apply and Clear. Active filters show as removable chips above the table with Clear all. They live in
   the URL as `f.<field>=v1,v2` (values URI-encoded) or `f.<field>=min..max` (either side may be empty), and apply
   to the list, the tab counts and the xlsx export alike. `GET /api/jobs/facets?field=<column>` returns the
   column's values with counts under every other active filter, so the checklist still shows what else can be
   picked; the list, tabs and export take the same filters as repeated `<column>` params (`location_in` for exact
   locations, `location` stays the substring search), `<field>_min` / `_max` and `<date>_from` / `_to`.
4. **Job detail**: header with status stepper; segments **Safety** (verdict, flags with code, level, detail,
   evidence links; Verify / Flag / Clear), **Score**, **Documents** (résumé PDF, cover letter, answers, QA critic
   scores), **Apply session** (step timeline with screenshots, outcome), **Contacts & outreach** (drafts, relationship
   badge), **Log** (log.md + status history). Toolbar: Prepare, Apply, Re-run QA, Set status, Override.
5. **Action Items**: all items grouped by due date (Overdue, Today, Tomorrow, Next 7 days, No date), soonest
   first, then priority; Open / Today / Done tabs; bulk done; Link always clickable. Any item that has a natural
   deadline shows it as secondary text under the task: relative wording when it's close ("Today, 6:00 PM",
   "Tomorrow", "In 3 days"), an absolute date further out, and the reason ("posting closes", "reply within 48
   hours", "saved form expires"). Red is only for overdue items and orange only for items due within 48 hours;
   everything else stays secondary grey. Undated items get an "Add date" control, never an invented deadline.
   Needs a new optional `due` (ISO datetime) and `due_reason` on `ActionItem` and a `Due` column on the Action
   Items sheet. The producers set them: inbox-sync (interview reply window, assessment deadline), apply-job
   (saved-form expiry), prepare-job (posting close date when the ATS gives one), and follow-ups (after-apply
   window).
6. **Inbox & follow-ups**: applied jobs with days since applying, last email, inbox-sync classification
   (rejection / assessment / interview / offer) and follow-up due dates; draft preview with Send / Edit / Skip.
   Auto-send only to a verified email; thank-you notes always manual.
7. **Contacts**: name, title, company, LinkedIn, email + confidence, draft, sent, replied. A **Connected** or
   **N mutuals** badge (at least `outreach.mutuals_threshold`, 1 (Recommended)) turns automation off for that person
   and shows "Tailor manually".
8. **Runs**: live and past runs of scout (per-source and per-filter counts), score and prepare batches
   (`careeros run`), apply-job (step stream + latest screenshot), inbox-sync; log pane; cancel. Sections:
   - **Now**: the running batch (from the runner lock and its `run.json`): kind, trigger (manual / schedule /
     catch-up), budget used ("7 of 25 jobs, 41 of 90 min"), the current job and its live stream-json events. Cancel
     sends SIGTERM; the batch stops before its next job with stop reason `cancelled`.
     While a scout, tracker or prune step runs it shows that step's run; while `careeros scout|prune` or the
     scheduler holds the pipeline lock it shows the holder (kind, start, pid) with no budget.
   - **Queue ("why next")**: the ranked jobs for the next score and prepare run, from `data/runs/queue-<kind>.json`
     (rewritten by every `careeros run score|prepare`, including `--dry-run`; `careeros run status` computes the live top 5 without writing it): rank, company, role, points, and the `why` text ("posted 20h ago (+60);
     dream company (+25)"). Excluded jobs (pruned, filtered, out of retries) sit in a collapsed "Not in queue" group
     with their reason.
   - **Run sheet** (Run score… / Run prepare…): a budget picker with presets small · **medium (Recommended)** ·
     large · max · custom (custom opens job and minute fields), each showing its jobs and minutes; a "Dry run first"
     toggle, on (Recommended), that shows the selection before anything calls Claude. Same code as `careeros run score|prepare
     --preset <p> [--max-jobs N] [--max-minutes M] [--dry-run]`. Prepare runs note "Never applies".
   - **Schedule panel**: next run time per job, last tick, LaunchAgent state, quiet hours; a link to
     Settings › Runs.
   - **Pause all**: a toolbar control with durations (1 hour, until tomorrow, until I resume (Recommended)); same as
     `careeros run pause --until +1h` / `careeros run resume`. The running batch stops before its next job; ticks
     skip due slots (not stored up).
   - **History**: past runs from `data/runs/<id>/run.json`: kind, trigger, ok/attempted, duration, and a
     stop-reason chip; a row opens the attempts (job, outcome, duration, session id, detail) and `run.log`.
   Job detail > Pipeline: a job that failed `runs.retry.max_attempts` times is skipped by runs; its button is
   disabled with the count and last outcome, and **Reset failures** (`POST /api/jobs/{id}/failures/reset`, same as
   `careeros run reset-failures <job_id>`) clears the count and marks its out-of-retries Action Item done. A run
   that refuses before writing its record shows its own reason (`GET /api/runs/{id}` 404 detail).

   Stop-reason chips (label, then meaning). Neutral chips mean the run did its job; orange chips mean it needs you,
   and the chip carries the fix:

   | Stop reason | Chip | Means / fix |
   |---|---|---|
   | `completed` | Done | nothing left in the queue; the detail counts ok vs failed jobs |
   | `budget_reached` | Job budget used | the preset's job count is done; the rest wait for the next run |
   | `time_budget` | Time budget used | the preset's minutes are spent (the job in flight is cut at the budget too) |
   | `daily_cap` | Daily cap reached | prepared jobs fill today's apply cap |
   | `paused` | Paused | stopped by Pause all |
   | `cancelled` | Cancelled | stopped by you (Cancel or Ctrl-C) |
   | `usage_limit` | Usage limit | subscription limit reached; retries at the next slot |
   | `auth_required` | Login needed | run `claude` and /login (or /mcp for a required MCP server) |
   | `permission_denied` | Tool not allowed | a skill needed a tool missing from `llm.allowed_tools` |
   | `timeout` | Job timed out | one skill call ran past its timeout; often a login or prompt wait |
   | `consecutive_failures` | Too many failures | 3 jobs failed in a row; open the attempts |
   | `doctor_failed` | Setup check failed | `careeros doctor` has FAIL lines |
   | `error` | Failed (orange) | a single-call run (inbox sync) failed for another reason, or a run crashed; open the attempt and `run.log` |

   A run whose process died without writing a stop reason shows **Interrupted** (grey).
9. **Settings**: grouped lists: General, Targets, Autonomy, Safety, Scout, Companies, Outreach, Notifications,
   Runs, Storage & efficiency (see [Settings model](#settings-model)).
10. **Phone: Today**: stat strip, phone/anytime Action Items, swipe to mark done, interview push banner.
11. **Phone: Approve draft**: cover letter or outreach draft with Approve / Edit / Reject.

Plus a **components sheet**: the 13 status chips, safety badges, tier chips, the 13 stop-reason chips, action-type glyphs, light/dark tokens.

12. **What can I do?** (`/catalogue`, REQ-165): `docs/CATALOGUE.md` in the app. Reached from the "What can I do?" button in Today's header and the sidebar. Search box (every word must match, across all columns), section headings in file order, one row per feature (name, what, how-to with commands in code style and a Copy button). Empty state when nothing matches.

## Running pipeline steps from the UI

Every run is a subprocess the server owns, one row in the `runs` table, and a stream of events on SSE.

Built: `careeros.ui.services.runs.RunControl` (no web layer yet). Batches start as a detached
`careeros run <kind> --json` (own session, output in `data/runs/ui/`), so they outlive a UI restart; scout, tracker
sync, prune and inbox sync start as `python -m careeros.ui.services.step <kind>` and record a run (kind `scout`,
`tracker`, `prune`) with the same `run.json` + `run.log` shape, one per kind at a time (`data/runs/step-<kind>.lock`).
Scout and prune also hold the pipeline lock (`data/runs/runner.lock`, owner `step:<id>`): starting one while a batch
runs is refused with 409, and a batch started while one runs is refused the same way.
Cancel sends SIGTERM only to a careeros run or step process; a batch started by the scheduler (`careeros tick`) is
stopped with Pause all instead. A `running` run whose process no longer holds its lock reads as `interrupted`.

- CLI steps (`careeros scout`, `careeros tracker sync`, `careeros safety check`): stdout lines stream to the log
  pane; the exit code sets the result (3 = block, 4 = skip for safety).
- Score and prepare batches: the server calls the same code as `careeros run score|prepare`
  (`careeros.runs.service.run_batch`), so ranking, budgets, locks, retry, the daily cap and every stop reason are
  identical to the CLI and the scheduler. The UI reads progress from `data/runs/<id>/` like any other file.
- Other skill steps (`/apply-job`, `/inbox-sync`, `/find-contacts`, `/draft-outreach`): run through
  `pipeline.yaml: llm.headless_cmd` + `llm.allowed_tools`. Every skill ends with a `RESULT: {json}` line (and
  sometimes `ACTION_ITEM`); the server parses it into the run record.
- Apply progress: `apply_session.json` is written step by step (`session.step()`), with screenshots under
  `screenshots/`. The watcher streams each new step to the Job detail and Runs screens.
- One run per job at a time (the per-job lock in `data/runs/locks/`, the same one `careeros job lock` takes) and one
  batch at a time (the global runner lock); the global volume caps (`targets.yaml: volume`) still apply. Cancel
  sends SIGTERM.
- Settings › Storage & efficiency's Apply button calls the same function as `careeros advise apply <id>`.

## Phase 2 implementation outline

- `careeros ui [--port 8765] [--host 127.0.0.1] [--reindex] [--no-open]` subcommand; server binds to `127.0.0.1` by
  default. Currently any other `--host` is refused outright (loopback only); the LAN mode with auth described under
  Phone below is not built yet.
- `pipeline.yaml: ui` (built): port, host, open_browser, theme, undo_seconds, page_size, watch_debounce_ms,
  index_path, `due_soon_hours` (Action Items' orange window), `pause_until_tomorrow_at` (Runs › Pause all ›
  "Until tomorrow") and `followup_after_apply_days` / `followup_no_response_days` (Inbox & follow-ups due
  windows), each with its "(Recommended)" default. The Pipeline board's columns are fixed (the old
  `ui.pipeline.columns` / `card_limit` keys are ignored with a warning). `/api/meta` serves these plus every status,
  tier, action type and stop reason from the models, so the frontend renders codes it was never told about (grey
  fallback).
- Request guard (built): Host must be loopback (DNS rebinding), a browser Origin must be loopback, and every write
  needs the `X-CareerOS: 1` header.
- Optional extra in `pyproject.toml` (built): `ui = ["fastapi", "uvicorn", "watchfiles"]`, so the core CLI keeps its own
  dependencies. `ruamel.yaml` is already a core dependency (`careeros advise apply` writes config with it), so the
  UI's settings forms reuse that round-trip code instead of adding it.
- `src/careeros/ui/` (built): `app.py` (FastAPI app + SSE), `index.py` (SQLite schema + indexer from `Store`),
  `watch.py`, `events.py`, `security.py`, `server.py`, `routers/` one per area, `services/` the logic routes call
  (`services/runs.py` starts `careeros.runs` batches and other steps; `services/settings_io.py` + `settings_schema/`
  ruamel round-trip + validate + rollback, shared with `careeros advise apply`), `static/` (built frontend).
- Frontend: React + TypeScript, built to static files and served by FastAPI; no Node needed at runtime.
- Phone: deferred. No phone-specific layout is built, and the phone screens in this file are still mockup only.
  The default bind stays `127.0.0.1`, so today the only phone path is a tunnel of the candidate's choice to that
  loopback port (e.g. an SSH tunnel or a private-network VPN such as Tailscale). A LAN mode (`careeros ui --host
  0.0.0.0` with a required auth token) is planned for home Wi-Fi but not yet available; `--host` currently refuses
  to start on anything but loopback.
- Tests (repo rule, tests first): unit tests for the indexer, settings round-trip (comments preserved, invalid
  values rolled back), `RESULT:` parsing; integration tests that start the app with a temp root and drive the API.
- Also needed before the Inbox & follow-ups screen is fully live: the follow-up scheduler (backlog P4).

## Performance baseline

A one-off measurement (not a CI suite) with `scripts/ui_perf.py`. Synthetic root: 5,000 fictional jobs
(realistic status mix, 1,350 `contacts.json`, 623 `outreach.json`, 40 runs, tracker via `careeros.tracker`);
Apple M4, 24 GB, Python 3.14, 2026-09. Screens are the median of 5 GETs of the first page through FastAPI's
TestClient (no network, no browser render).

| Step | Time | Limit |
|---|---|---|
| Full reindex (fresh `careeros.db`) | 1.75 s | 30 s |
| `GET /api/jobs` | 2 ms | 1 s |
| `GET /api/today` | 454 ms | 1 s |
| `GET /api/contacts` | 55 ms | 1 s |
| `GET /api/inbox` | 51 ms | 1 s |
| `GET /api/runs` | 2 ms | 1 s |
| 200 job files changed: real watcher until the index shows all | 0.66 s | 5 s |
| 200 job files changed: `Watcher.handle` alone | 0.10 s | 5 s |

Nothing crosses a limit. `/api/today`'s prepare queue ranks with the runner's own candidate rules
(`runs.runner.rank_records`, the core of `select_candidates`) over the index's `candidates` table, so it no longer
reads every job folder on each request.

Re-run (the index goes to `--index` or a temp file, never the root's `data/`):

```bash
PYTHONPATH=src .venv/bin/python scripts/ui_perf.py --synth 5000 --out /tmp/cos-perf   # fictional root
PYTHONPATH=src .venv/bin/python scripts/ui_perf.py --root /tmp/cos-perf              # timings + watcher burst
PYTHONPATH=src .venv/bin/python scripts/ui_perf.py --root . --index /tmp/real.db     # own data, read-only
```

The watcher burst rewrites 200 `status.json` files, so it only runs when `--root` is a `--synth` output: `--synth`
marks its root with a `.ui-perf-synthetic` file, and the burst is skipped (with a printed note) unless that marker
is present at `--root`. Running against real data (like the last command above) is safe by default. `--no-burst`
still force-skips the burst explicitly; it's otherwise a no-op alias now that the marker guards real data.

## HIG notes

- System font stack (`-apple-system, BlinkMacSystemFont, "SF Pro Text"`), 8-point grid, large titles on top-level
  screens.
- Sidebar navigation with a translucent material; content in grouped inset lists (Settings) or plain tables.
- Semantic colours: accent blue; status colours differ in lightness as well as hue (pass / review / block are never
  told apart by colour alone: each has a glyph and a label).
- Sheets for edits and confirmations, not modal dialogs; destructive actions in red and always confirmed.
- Controls at least 44 px on phone; keyboard shortcuts on desktop (⌘K search, ⌘R run, space to preview).
- Follows the system light/dark setting.

## Accessibility and build checklist

The mockups were audited against the [Vercel Web Interface Guidelines](https://github.com/vercel-labs/web-interface-guidelines).
Design-level fixes are in the mockup: focus and hover states, 44 pt phone targets, confirm or undo on destructive
actions, plain-language labels in place of raw codes, and real tables and headings. These items can only be met in
the React build:

Done: axe (`vitest-axe`) runs against every page in its test file; Tabs, PillGroup and SegmentedControl use a
roving tabindex with arrow keys; Sheet and Dialog trap focus and return it to the control that opened them on
close; a skip-to-content link is the first thing in `AppShell`.

- **Formatting:** dates, times and relative times through `Intl.DateTimeFormat` / `Intl.RelativeTimeFormat`, and
  numbers, percentages and sizes through `Intl.NumberFormat`. Hardcoded examples in the mockup ("Mon 16:40",
  "12 s ago", "1.8 MB / week") are placeholders. Render times on the client, or guard them against hydration mismatch.
- **URL state:** sort, filters, tabs, grouping, the selected Inbox thread, the Runs kind and budget, the Settings
  section and "Show as table" are kept in the query string, so views can be deep-linked and survive a reload.
- **Long lists:** virtualize Jobs (all), the Runs history and the live run log.
- **Keyboard:** roving tabindex with arrow keys for tab lists, radio groups and segmented controls. Escape closes
  menus and sheets and returns focus to where it came from. On Save, focus moves to the first invalid field.
- **Forms:** controlled inputs have `onChange` (or use `defaultValue`). Unsaved Settings changes are guarded with
  `beforeunload` and a router guard. Buttons stay enabled until the request starts, then read "Saving…" or
  "Starting…".
- **Async feedback:** Mark done, Apply, Save and Send confirm through an `aria-live="polite"` toast with a 5–10 s
  undo window.
- **Platform:**
  - `touch-action: manipulation` and a deliberate `-webkit-tap-highlight-color` on phone.
  - `env(safe-area-inset-*)` padding.
  - A `<meta name="theme-color">` for each theme.
  - `color-scheme` set on `<html>`.
  - Sheets and toasts honour `prefers-reduced-motion`.
- **Screenshots:** apply-step images get `alt` text, explicit `width` and `height`, `loading="lazy"`, and a viewer
  that opens from the keyboard.
- **Review:** run the `web-design-guidelines` review on each UI PR.
