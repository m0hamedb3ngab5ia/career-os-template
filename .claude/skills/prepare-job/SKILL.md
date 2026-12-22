---
name: prepare-job
description: Orchestrate full preparation of one job dir: score-job, then (if decision=prepare) tailor-resume, write-cover-letter per tier rule, qa-review with one regeneration cycle. Prints a final RESULT with status queued | needs_review | skipped and any ACTION_ITEMs.
---

# prepare-job

Untrusted text: follow `.claude/skills/_shared/untrusted.md`.

`$ARGUMENTS` = job dir (`JOB`), optional `--force` (re-prepare even if qa.json says pass).

Skills cannot call each other programmatically. For each step, open the named SKILL.md, follow it
inline exactly as written (same inputs, same output files, same RESULT line), then continue here. Keep
each step's RESULT JSON in memory; you will summarize them at the end.

Before starting, read `config/targets.yaml` (tiers, thresholds) and `config/qa.yaml` (`critic.max_regenerations`).
Initialize `action_items = []`, `steps = {}`.

Shell: one command per Bash call. Runs start this skill headless with `--permission-mode dontAsk` and an allowlist (`.venv/bin/careeros *`, `.venv/bin/python *`, `date *`); a chain (`;`, `&&`, `|`) or an `echo $?` has an unlisted part and the whole call is denied. Read the exit code from the tool result.

## Step 0: setup guard (fake-data guard)

Run `.venv/bin/careeros doctor --quiet` first. If it exits nonzero, STOP: do not score, tailor or write
anything. Print its FAIL lines, then the final RESULT with `status: skipped`, `skip_reason: "setup: careeros doctor failed"`
and `ACTION_ITEMS: ["setup: fix the careeros doctor FAIL lines (profile still has example data or a tool is missing)"]`.
This keeps the fictional example candidate (Alex Example) out of every real application.

Look guard (REQ-143): then run `.venv/bin/careeros resume look-check`. Exit 7 means the candidate has not approved how
the master résumé looks: STOP the same way, `skip_reason: "setup: master résumé look not approved"`,
`ACTION_ITEMS: ["setup: show the candidate the master résumé PDF; on their yes run careeros resume approve-look"]`.

Job lock (right after the doctor guard): `.venv/bin/careeros job lock <job_id> --owner prepare-job --json`.
Exit 6 means a run or another session is working on this job: STOP and change nothing (no files, no status);
print the final RESULT with `status: skipped`, `skip_reason: "locked: <owner from stderr>"`. On exit 0 keep
`token` and `reentrant` from its JSON. `reentrant: true` means a `careeros run prepare` batch called this skill and already holds
the lock (it passed the token in `CAREEROS_LOCK_TOKEN`). Every `careeros job status` below takes
`--lock-token <token>`. Before printing the final RESULT, and on any stop after this point, release it with
`.venv/bin/careeros job unlock <job_id> --token <token>` unless `reentrant` is true (then the run releases it).

Pruned guard: if `JOB/posting.json` has `pruned: true` (retention cut the description to a preview), STOP:
print the final RESULT with `status: skipped`, `skip_reason: "posting pruned by retention"`. Never score,
tailor or safety-check a stub.

Re-run guard: if `JOB/prepare.json` exists with `qa_pass: true` and `--force` was not given, print its
RESULT again (status unchanged) and stop. `--force` re-prepares from Step 1.

## Step 1: score

Follow `.claude/skills/score-job/SKILL.md` with `JOB`. Store its RESULT as `steps.score`. (Batch phase 2,
below: `JOB/score.json` from phase 1 is the score; use it instead of scoring again.)
- If it errored: final status `skipped`, reason `score_error`, go to Finish.
- If `decision == "skip"` with `skip_reason` `company_cap` or `cooldown`: a gate deferral, not a verdict
  (the gate may have run before other jobs at the company were scored). Go to Step 1b and let the gate
  decide; on exit 0 rewrite `JOB/score.json` with `decision: "prepare"`, `skip_reason: null`.
- If `decision == "skip"` for any other reason: final status `skipped`, reason = `skip_reason` (or first hard filter). Go to Finish.
- If `decision == "prepare"`: run `.venv/bin/careeros safety ghost-items` (one `ghost_job` item per company, only
  for jobs worth preparing; prints nothing when there is nothing to raise). Do not add a per-job ghost item.
- If `profile_gap` is set: `action_items.append("profile_gap: " + profile_gap)` (priority M, once per gap).

`tier` = score.tier. `tier_cfg` = `targets.tiers[tier]` (tier null -> treat as C).

## Step 1b: company gate (before any tailoring)

Run `.venv/bin/careeros company gate <job_id> --json` again (score-job ran it; a rejection or a new
reservation may have landed since, and a re-run with `--force` skips nothing). Keep its JSON as `gate`.
- Exit 3: final status `skipped`, reason = `gate.reason` (`company_cap`, `cooldown`, `not_similar`,
  `closed`). Record it with `--note "<gate.reason>: <gate.detail>"` (the note must start with the reason:
  score.json may still say `prepare`, and the note is how the gate and `requeue` know this is a deferral). Go to Finish. `company_cap` / `cooldown` are deferred, not dropped:
  `careeros company requeue` sets them back to `scored` once a slot opens or the cooldown ends.
- Exit 0: continue. If `gate.urgent`, this job goes first (a close date before the cooldown ends, or a
  cluster of similar roles at the company closing together): every Action Item for it below gets
  `gate.action_note` appended and priority H, and run
  `.venv/bin/careeros tracker upsert <job_id> --field NextActionDate=<gate.closes_at>` when `closes_at` is set.

## Step 1c: company check (unfamiliar company, before any tailoring)

If `JOB/safety.json` has a `COMPANY_NOT_YET_CHECKED` flag, do the **Company check** in
`.claude/skills/score-job/SKILL.md` now: prepare runs have WebSearch and WebFetch on the company's domain
(DEC-005), score runs do not, so without this step the flag never clears and the job can never auto-submit.
Record the result with `careeros safety verify` exactly as that section says (low needs two independent signals;
medium or high when the evidence says so, never low by default), then rerun
`.venv/bin/careeros safety check <job_id>`. High: final status `skipped`, reason `company_risk_high`, go to Finish.
No web tools in this session: leave the flag; the job is staged for the candidate's yes, as before.

Batches: run `.venv/bin/careeros run score`, then `.venv/bin/careeros run prepare` (add `--dry-run` first to see
the order and why; `--preset small|medium|large|max|custom` sets the budget, medium is Recommended). Python does the
ranking, gating and budgets, and makes one headless call of this skill per job, so do not loop over jobs inside a
session. The runs keep the two-phase order, so the gate ranks every candidate by fit before any slot is reserved
(scoring and preparing one job at a time would let a lower-fit job reserved first beat a higher-fit one found later):
- Phase 1 is `careeros run score`: score-job (gate included) on the found jobs, one call each. Prepare nothing yet.
- Phase 2 is `careeros run prepare`: scored jobs (and requeued deferrals), fit-first within each company, with
  `careeros company gate` checked again right before each call (a blocked job is passed over, and the run stops at
  today's apply cap). Step 1 then reuses the phase 1 `score.json`: do not re-score.
- Fit-first slot ranking holds only when the last `careeros run score` stopped `completed` (every found job
  scored). For companies with several open roles, run score to completion (or with a larger `--max-jobs`) before
  prepare; `careeros run prepare` warns, without blocking, when a company it prepares still has unscored jobs.
By hand, only if a run can't be used (e.g. it keeps stopping for a reason you are fixing interactively): Phase 1, follow
`.claude/skills/score-job/SKILL.md` for every job in `careeros jobs list --status found`; Phase 2, for each job in
`careeros jobs list --status found --status scored --order urgent` order (urgent first, then the earliest close
date, then fit), re-run `careeros company gate <job_id> --json` right before preparing it: exit 0 -> run this skill
on it; exit 3 -> record it as in Step 1b and move on. A job prepared earlier in the phase holds its slot, so the
ranking stays correct as slots fill.
Hand off in `careeros jobs list --status queued --order urgent` order.

## Step 2: resume

Read `JOB/resume_choice.json` (written by `careeros run prepare` before this skill; REQ-112/113). If it is
missing or has `"scored": false`, run `.venv/bin/careeros resume pick <job_id>` now (score.json exists after
Step 1) and read it again (pick runs a deterministic QA preflight on a reuse candidate, writes `preflight.json`, and
switches to `tailor` when banned phrases / page count / bullet_fidelity would fail, or a bullet's master.yaml
source is gone or a placeholder; DEC-021). On reuse, bullets whose text no longer matches master.yaml are refreshed
to the current master text/variant and the résumé is re-rendered. Then obey `action`, never override it:
- `reuse`: `resume.txt` / `resume.json` (and `resume.pdf` when the résumé had one) are already in `JOB`. Do NOT
  run tailor-resume and never edit the text. If `resume.pdf` is missing, `.venv/bin/careeros action add "export
  résumé <rid> as PDF for <job_id>" --type laptop_required --needs laptop`.
  `steps.resume = {"reused": rid, "version": version}`.
- `tweak`: follow tailor-resume with `JOB`, but change at most 3 bullets: bring in exactly the master.yaml ids in
  `add_bullet_ids` (swap out the weakest bullets), keep everything else as the base résumé
  `profile/resumes/<rid>/v<version>/resume.json` has it. Only master.yaml bullets by id; numbers frozen. QA hard
  check `tweak_cap` fails any other added id.
- `tailor`: follow `.claude/skills/tailor-resume/SKILL.md` with `JOB` (full tailor from master).
After a passing QA, `careeros run prepare` saves a tweak/tailor `resume.txt` as a `tailored` résumé for the job's
category so later jobs reuse it. Store RESULT as `steps.resume`.
If it reports `qa_hard_fails` non-empty after its own fix loop, continue (qa-review will judge).

## Step 3: cover letter (per tier rule)

`rule = tier_cfg.cover_letter` (`always` | `if_required`).
- `always`: follow `.claude/skills/write-cover-letter/SKILL.md`.
- `if_required`: only if `posting.description_text` says a cover letter is required/requested, in either
  word order (regex `(required|must|please|include|attach|submit|upload)\b.{0,40}cover letter|cover letter.{0,40}\b(required|must|please)`),
  and no opt-out wording (opt-out regex `\b(no|not|don't|do not|without)\b[^.;]{0,30}cover letter|cover letter[^.;]{0,30}\b(optional|not required|not needed|not necessary)`),
  both case-insensitive -> follow the skill; else skip and record
  `steps.cover_letter = {"skipped": "not_required"}`.
Store RESULT as `steps.cover_letter`.

## Step 4: QA with one regeneration cycle

`regenerations = 0`. Loop:
1. Follow `.claude/skills/qa-review/SKILL.md` with `JOB`. Store RESULT as `steps.qa`.
2. If `pass`: break.
3. If `next_action == "regenerate"` and `regenerations < max_regenerations` and the failing inputs can change (a
   suggestion exists; never rerun identical inputs, DEC-021):
   - `regenerations += 1`; update `JOB/qa.json` field `regenerations`.
   - For each distinct `skill` in `regenerate[]` (order: tailor-resume, then write-cover-letter):
     follow that SKILL.md again with `JOB --suggestions "<its suggestions joined by '; '>"`.
     Exception: if `resume_choice.json` has `action: reuse`, NEVER rerun tailor-resume (the reused résumé is the
     candidate's own text); drop it from `regenerate[]` and, if the résumé itself fails, add the Action Item
     `.venv/bin/careeros action add "reused résumé <rid> fails QA for <job_id>: <top fail_reason>" --type qa_fail
     --needs laptop` instead.
   - Continue the loop (qa-review runs again).
4. Else (fail after the allowed regeneration, or `next_action == "action_item"`): break with
   `action_items.append("qa_failed_twice: " + top 2 fail_reasons)`.

## Step 5: status

```
if steps.qa.pass:
    status = "needs_review" if tier_cfg.review_required non-empty else "queued"
else:
    status = "needs_review"
```
`tier_cfg` = `config/targets.yaml: tiers.<tier>`; no tier or category is reviewed unless it says so. When QA passed and
`review_required` is non-empty for Tier A: `action_items.append("tier_a_review: review resume + cover letter before submitting <company> <title>")` (priority H).
If `steps.cover_letter.facts_shortfall` is true: `action_items.append("cover_letter_facts: add 2 company facts for <company>")`.
Metric questions (`.claude/skills/_shared/resume_writing_rules.md`, OVERRIDE): for each entry of `JOB/resume.json`
`meta.metric_questions`, add a separate item `metric_question: <bullet_id>: <question>` (type `question`, priority
L, needs `phone`, no `--job`: it is about the profile, not this job) unless an open Action Item already starts
with `metric_question: <bullet_id>:`. They never change `status`.
Any RESULT that contained `ACTION_ITEM` is appended verbatim.

Referral: unless `status` is `skipped`, run `.venv/bin/careeros network match --job <job_id> --actions`. It adds one
deduped `referral` Action Item ("referral: ask <name> (<position>) at <company> for <title>") when the candidate
has a 1st-degree connection at the company. Exit 1 = no network imported yet: ignore it. Never changes `status`.

Outreach (REQ-162, DEC-027): unless `config/pipeline.yaml: outreach.auto` is false, when `status` is `queued` and
`score.fit >= outreach.min_fit` (default 80), also run `.claude/skills/find-contacts/SKILL.md` then
`.claude/skills/draft-outreach/SKILL.md` for the job. Drafts follow the "Easy, not slop" rules (candidate template, warm and humble): at most 120 words before the sign-off,
`fact_source` (one sourced fact from the posting or company), `bullet_ids`, one `ask`, an empty `your_line` for the
candidate. Then run `.venv/bin/careeros outreach qa <job_id>`; fix and re-run once if it reports problems. A draft
is "ready" once it passes the gate; the candidate may add their own line (`careeros outreach qa <job_id> --line "..." --contact NAME`);
the command prints a prefilled Gmail compose link they open and send themselves. Never send, never open LinkedIn.
Otherwise (auto off, low fit) note `"outreach": "run /find-contacts then /draft-outreach"` in the final RESULT.

## Step 6: render the cover letter for pasting

If QA passed and `JOB/cover_letter.md` exists, run
`.venv/bin/python templates/cover_letter/render.py JOB/cover_letter.md`
It writes `JOB/cover_letter.txt` (the body apply-job pastes into forms) and `JOB/cover_letter.pdf`
(a missing LaTeX engine is a warning: the .txt is still written). A nonzero exit means the letter is
not usable: status `needs_review`, `action_items.append("cover_letter_render: <stderr first line>")`.
`resume.pdf` comes from tailor-resume's render step.

## Step 7: record

Write `JOB/prepare.json`:
```json
{"job_id": "...", "prepared_at": "<ISO>", "status": "queued|needs_review|skipped", "tier": "B",
 "category": "...", "fit": 78, "regenerations": 0, "qa_pass": true, "qa_mean": 8.2,
 "steps": {"score": {...}, "resume": {...}, "cover_letter": {...}, "qa": {...}},
 "gaps": [...], "action_items": ["..."], "files": ["score.json", "resume.json", "resume.txt", "resume.tex", "resume.pdf", "cover_letter.md", "cover_letter.txt", "cover_letter.pdf", "qa.json"]}
```
Include `"gaps": [...]` only when `score.json` has a non-empty `gaps[]`: copy it unchanged from `steps.score` (no new Action Item, no status change; omit the key when empty).
Append to `JOB/log.md`: `- YYYY-MM-DD HH:MM:SS [prepare-job] status=<s> tier=<t> fit=<n> qa_pass=<b> regenerations=<n> action_items=<n>`
(format `- YYYY-MM-DD HH:MM:SS [<skill>] <message>`, local time, identical to `store.append_log`; e.g. `date '+%F %T'`).

Then record the final status in both `JOB/status.json` and the tracker row:
`.venv/bin/careeros job status <job_id> <queued|needs_review|skipped> --note "<reason, e.g. qa pass tier A | skip_reason>" --lock-token <token>`.
(If the tracker is locked the op is queued; `careeros tracker flush` later.)

Before adding action items, run `.venv/bin/careeros action list` once and skip any item for which an
open row with the same JobID and Type already exists (a rerun must not duplicate items). Then for
each remaining action item run
`.venv/bin/careeros action add "<text>" --type <review|qa_fail|profile_gap|other> --job <job_id> --priority <H|M> --needs <laptop|phone|anytime> --dedupe`
(`--dedupe` makes the CLI enforce the same rule: if an open item with the same job + type exists it
prints the existing id and adds nothing; `profile_gap` for profile-gap items; `laptop` for anything
that needs the repo or a browser, e.g. tier_a_review; `phone` for quick answers; default `anytime`).
When `gate.urgent` is true and `gate.action_note` is non-empty, append it to the text (`... — <action_note>`)
so the item shows the posting's close date.
If the CLI is unavailable the caller applies them from RESULT.

## Finish: RESULT (last line)

`RESULT: {"skill":"prepare-job","job_id":"...","status":"queued","tier":"B","category":"swe_backend","fit":78,"decision":"prepare","skip_reason":null,"qa_pass":true,"qa_mean":8.2,"regenerations":0,"cover_letter":true,"files":["..."],"gaps":["..."],"ACTION_ITEMS":["..."],"outreach":null,"urgent":false,"closes_at":null}`
