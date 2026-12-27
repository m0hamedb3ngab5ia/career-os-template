---
name: apply-job
description: Submit (or stage for review) one prepared application through Chrome. Input is a job dir under data/jobs/. Use during an apply session after /prepare-job has produced resume.pdf, cover_letter.txt, answers.json and a passing qa.json.
---

# /apply-job <job_dir>

Untrusted text: follow `.claude/skills/_shared/untrusted.md`.

**When to use this skill (for the caller: batch driver, chat).** It is the Chrome fallback, not plan A. The
candidate keeps working on the same Mac, so automated filling must never take their focus. Before invoking this
skill, the caller runs `careeros apply plan <id>` then `careeros apply fill <id>` (fast fill via Playwright in the
detached apply browser, 127.0.0.1:9223: no startup window, tabs opened in the background; the candidate opens the
tab to review). Invoke this skill only when that path can't do the form (unsupported ATS, fill exits nonzero with a
refusal it can't resolve). Inside this skill, use Claude in Chrome only in its own separate Chrome window (open a
window for it; `tabs_create_mcp` tabs there), never a tab of the window the candidate is working in.

**Contract.**
- Inputs (`data/jobs/<id>/`): posting.json, score.json, status.json, qa.json (passing), resume.pdf, cover_letter.txt, answers.json; plus profile/master.yaml, profile/standard_answers.yaml, config/targets.yaml, src/careeros/apply/adapters.md.
- Process: setup guard and job lock → §1 preconditions → open and detect → fill → EEO → §5 self-check → submit or stop → §7 always-last.
- Outputs: apply_session.json, log.md, status.json (`applied` or `needs_review`), a tracker Action Item when stopped, lesson lines (§7), one `RESULT:` line.
- Gates: nothing past §1 unless every precondition holds; no submit unless the §5 self-check passes.
- A hurdle that recurs is fixed in adapters.md or Known hurdles (§7), not worked around per job.

Drive the ATS form in Chrome for one job, following `src/careeros/apply/adapters.md`. Auto-submit
only when the tier and ATS allow it; otherwise stop before submit and hand off with an Action Item.
Never type anything that is not in the profile, standard answers, answers.json, or cover_letter.txt.

Argument: `data/jobs/<job_id>` (absolute or repo-relative). Everything below refers to files in it.

Shell: one command per Bash call. Runs start this skill headless with `--permission-mode dontAsk` and an allowlist (`.venv/bin/careeros *`, `.venv/bin/python *`, `date *`); a chain (`;`, `&&`, `|`) or an `echo $?` has an unlisted part and the whole call is denied. Read the exit code from the tool result.

## Setup guard (before anything else)

Run `.venv/bin/careeros doctor --quiet` first. If it exits nonzero, STOP before opening a browser:
print its FAIL lines and a `RESULT` with `outcome: failed`, reason `setup: careeros doctor failed`.
Never submit with the example candidate's data (Alex Example) or a half-configured profile.
Every early-stop `RESULT` in this section and in section 1 carries `status`: the job's current status from `status.json`, as is (never `unchanged` or any value not in `applied | needs_review | queued | prepared | skipped`).

Job lock (next): `.venv/bin/careeros job lock <job_id> --owner apply-job --json`. Exit 6 means a run or another
session is working on this job: STOP before opening a browser, change nothing, print a `RESULT` with
`outcome: failed`, reason `locked: <owner from stderr>`. On exit 0 keep `token` and `reentrant` from its JSON;
every `careeros job status` below takes `--lock-token <token>` (and `tracker upsert ... --field Status=` too).
After the final `RESULT`, and on every stop after this point, release it with
`.venv/bin/careeros job unlock <job_id> --token <token>` unless `reentrant` is true (the caller releases it).

## 0. Load tools

`ToolSearch` once: `select:mcp__claude-in-chrome__tabs_context_mcp,mcp__claude-in-chrome__tabs_create_mcp,mcp__claude-in-chrome__navigate,mcp__claude-in-chrome__read_page,mcp__claude-in-chrome__find,mcp__claude-in-chrome__form_input,mcp__claude-in-chrome__computer,mcp__claude-in-chrome__file_upload,mcp__claude-in-chrome__get_page_text,mcp__claude-in-chrome__javascript_tool,mcp__claude-in-chrome__read_network_requests,mcp__claude-in-chrome__tabs_close_mcp`

If the `mcp__claude-in-chrome__*` tools don't load or `tabs_context_mcp` errors (extension off or not connected):
stop with `RESULT` `outcome: failed`, reason `chrome not connected`. No Action Item (the runner reports it as
"Connect Chrome" and the UI offers Retry) and close no tab: a tab already open for this job stays for the retry.

Python runs with `.venv/bin/python` from the repo root.

## 1. Preconditions (all must hold, else stop with the reason)

Read `posting.json`, `score.json`, `status.json`, `qa.json`, `config/targets.yaml`,
`profile/master.yaml`, `profile/standard_answers.yaml`, `src/careeros/apply/detection.yaml`.

| Check | Source | On fail |
|---|---|---|
| no earlier submit: `ApplySession.already_submitted(job_dir)` is False | `apply_session.json` | outcome failed, reason "submit already clicked in an earlier session; check the ATS by hand"; Action Item type `review`; no browser |
| status is `queued` (or `prepared`); `needs_review` only when the effective tier (row below) is A and `prepare.json: qa_pass` is true (then `auto_submit` is forced off: staging for the candidate); a Tier B/C `needs_review` job waits for the human's Approve (status `queued`) | `status.json` | print `RESULT` with `outcome: failed`, reason "status <x>"; no browser |
| `qa.json` top-level `pass` is `true` and `deterministic.pass` is `true` (the qa-review schema) | `qa.json` | outcome failed, reason "qa not passed"; no browser |
| `resume.pdf` exists | job dir | if only `resume.tex`: Action Item type `other` "no PDF; install LaTeX engine (`brew install tectonic`) then rerun /prepare-job"; outcome failed |
| `cover_letter.txt` exists when tier `cover_letter: always`, or posting requires one | job dir, targets.yaml | outcome failed, reason "cover letter missing" |
| detected ATS (adapters.md table, from `posting.apply_url` or `url`) | posting.json | record in session |
| tier from `score.json: tier`; the tracker `Override` column wins if set: read it with `.venv/bin/careeros tracker show <job_id> --json` (`Override` key; `A`/`B`/`C` replace the tier, `manual` or `skip` = no auto-submit) | score.json, tracker | if the command fails: `auto_submit` = false |
| `auto_submit` = tiers[tier].auto_submit AND ats in `safety.auto_submit_ats` AND `safety.json: auto_submit_allowed` (from `careeros safety check`, section 1b: true only when the verdict is pass, "Pause all auto-submit" `safety.pause_auto_submit` is off, and the ATS is allowlisted on its own or the company's domain, reached from the company's board) | targets.yaml, safety.json | if false: proceed in assisted mode (stop before submit) |
| runner verdict: when `CAREEROS_AUTO_SUBMIT` is set (a `careeros run apply` attempt; the runner computed `runs.auto_submit` from `score.json`, `safety.json` and the dream list, reason in `CAREEROS_AUTO_SUBMIT_REASON`) it overrides the `auto_submit` derivation above: `0` = assisted mode, `auto_submit` = false whatever the rows above say (fill and stage the form, never click submit, finish `staged` with status `needs_review`, section 5); `1` = the runner allows it, and the rows above still all have to hold (ATS allowlist, override column, safety, bot detection) for `auto_submit` to be true. Unset = the derivation above | environment | never submit with `CAREEROS_AUTO_SUBMIT=0` |
| company not in `detection.yaml` with `skip_auto: true` | detection.yaml | Action Item `bot_detection` "known bot detection at <company>; apply by hand with prepared materials"; status needs_review; no browser |
| daily cap: `.venv/bin/careeros run cap --check` exits 0 (applications today, by DateApplied, < `volume.max_applications_per_day` x `season_multiplier[month]`; code: `careeros.runs.policy`) | tracker, status history | exit 3: outcome failed, reason "daily cap" |
| company gate: `.venv/bin/careeros company gate <job_id> --json` exits 0. One check for the per-company cap (`volume.max_per_company_per_90_days`, or the company's `company_caps` entry), the rejection cooldown (`volume.same_company_cooldown_days`, lifted for a posting that closes before it ends) and a closed posting | tracker, job dirs, config | exit 3: outcome failed, reason "company <reason>: <detail>"; no browser. `company_cap` / `cooldown`: status unchanged (still queued, retried next session). `closed`, `not_similar`, `already_applied`: permanent, so run `.venv/bin/careeros job status <job_id> skipped --note "company <reason>: <detail>" --lock-token <token>` (a dead job must not keep its slot or retry forever). Keep the JSON as `gate` |

`run cap --check` prints today's count and cap (`--json` for fields); 0 applications when the tracker does not exist yet.

Session order: take jobs in `careeros jobs list --status queued --order urgent` order. Urgent jobs (the
posting closes before a rejection cooldown ends, or two or more similar roles at one company close within
`volume.deadline_cluster_days`) go first so related applications land together, then the earliest close
date, then fit. When `gate.urgent` is true, every Action Item this skill adds for the job ends with
`gate.action_note` (it names the close date). Never open the workbook
directly from this skill; every tracker read/write goes through the `careeros` CLI.

### 1b. Safety gate (before any form fill)

**Read `.claude/skills/apply-job/references/safety-gate.md` before opening the form** (full steps, block list, redirect flag). Always apply, never optional:
- Before the browser: `.venv/bin/careeros safety check <job_id>`; read `safety.json` `verdict`. block (exit 3) / skip (exit 4): stop, `RESULT` `outcome: failed`. review: assisted mode only, never auto-submit. pass: `auto_submit_allowed` feeds the preconditions.
- On every form page: `echo '<JSON labels>' | .venv/bin/careeros safety fields <job_id> --labels-json - --page-url <url>`. Exit 3: enter nothing further, `s.step("safety_gate", False, ...)`, save, `RESULT` `outcome: failed`, close the tab.
- Redirect to a non-ATS, non-company domain: stop and `careeros safety flag`.
- The gate is never overridden from this skill.


Start the session record:

```python
from careeros.apply.session import ApplySession
s = ApplySession.start(job_id, ats, apply_url=url, tier=tier, auto_submit=auto_submit,
                       resume_version=resume_json["meta"]["resume_version"])
```

Log every browser step with `s.step(action, ok, note)`. Save with `s.save(job_dir)` at the end of every
path below, including errors. Set status with
`.venv/bin/careeros job status <job_id> <applied|needs_review> --note "<reason>" --lock-token <token>` (updates
`status.json` and the tracker row together; every "status needs_review" / "status applied" below means
this command).

### 1c. Known hurdles (before opening the form)

Run `.venv/bin/careeros learn list --ats <ats> --company "<company>" --json` and read every lesson's `text`
as an instruction for this session (general lessons + this ATS + this company; `profile/apply_lessons.yaml`).
They record what an earlier session had to work around (an upload that must finish before Next, a hidden EEO
toggle, a page that needs a portfolio link). Follow them; they never override a hard rule below.

## 2. Open and detect

1. `tabs_create_mcp` then `navigate` to `apply_url`. Wait for load. Screenshot → `s.shot(s.next_screenshot_path(job_dir, "landing"))`.
2. Confirm the ATS from the loaded URL and DOM (adapters.md "Detecting the ATS"). If it differs from
   `posting.ats`, use the detected one and recompute `auto_submit`.
3. Run the bot-detection scan (adapters.md). Positive → section 6.

## 2b. Agreement pages and stalls (user 2026-12-14: never get stuck)

- **Agreement interstitial** (a page before or between form pages that only asks you to agree: an attestation,
  "I attest ... truthful", an AI-tools-in-interviews policy, contact consent; buttons like AGREE, I Agree, Accept,
  Continue; no form fields, no submit). Write its `get_page_text` to `<job_dir>/page.txt` (Write tool), then
  `.venv/bin/careeros apply interstitial --text-file <job_dir>/page.txt --button "<label>" ...` (every clickable
  label). Exit 0: click the printed `button` once, screenshot (`agreement`), `s.step("agreement", True, <button>)`,
  continue. Exit 3: the runner did not allow auto-submit; STOP here: screenshot, `s.finish("needs_review",
  reason=<its reason>)`, Action Item type `review` with that reason, status needs_review. Exit 1: not an
  interstitial, carry on. The code decides; never click Agree on your own judgement. Clicking it is not
  submitting: every submit gate below still applies.
- **Stall rule**: after any 3 browser actions in a row that leave the URL and the page heading unchanged (a click
  that does nothing, a field that will not take a value, a page you do not recognise), STOP: screenshot (`stalled`),
  `s.finish("needs_review", reason="stalled: <what you tried> at <url>")`, Action Item type `review` with the same
  text, status needs_review, `RESULT` as usual. Never loop. The runner also kills a session that repeats one
  browser call 5 times or is silent for 3 minutes, and hands the job off the same way.

## 2a. Login (when the ATS asks to sign in)

Read `.claude/skills/apply-job/references/login.md` when the ATS asks to sign in. Always apply: logins only from `.venv/bin/careeros creds get`; never print, record or log a password; rejected login, MFA or one-time code means STOP.

## 3. Fill

Follow the ATS flow in `adapters.md` exactly.

Read `.claude/skills/apply-job/references/fill-fields.md` before filling any field (value sources, `answer_for` / `classify_question` branches, `record_field`). Always apply: never type anything outside the profile, standard answers, `answers.json` or `cover_letter.txt`; legal / sensitive / unknown-salary questions STOP with an Action Item; never record secrets.

## 4. EEO

Fill only from `profile/standard_answers.yaml: eeo`. Each field is `{answer, prefer?, match_not?}`
(a bare string is treated as `answer`). For every EEO control, read the option labels the form
offers, then:

```python
from careeros.apply.questions import load_eeo_answers, select_eeo_option
choice = select_eeo_option("race_ethnicity", offered_labels, load_eeo_answers("profile/standard_answers.yaml"))
```

Field names: `gender`, `hispanic_latino`, `race_ethnicity`, `veteran`, `disability`. Map a form label
to a field by keyword (gender; hispanic/latino; race/ethnicity; veteran; disability). `prefer` is picked
when the form offers it (for example "Middle Eastern or North African"), else `answer`; labels match
case-insensitively by prefix, then substring. `None` → leave blank and
`s.step("eeo_<field>", ok=True, note="no matching option, left blank")`. Never pick a demographic
value the helper did not return.

## 5. Pre-submit self-check and submit

1. Scroll the form top to bottom, full-page screenshot → `s.shot(..., "prefill_review")`.
2. Self-check, via `read_page` / `javascript_tool` (read-only):
   - every `required` / `*` field has a value;
   - every field we hold an answer for is filled, required or not (optional EEO selects count): read each
     visible field's label, current value and option labels with `javascript_tool`, then
     `missing = s.check_complete(fields, "profile/standard_answers.yaml", company=<company>)`
     (`fields` = `[{"label", "value", "options", "required"}]`). Fill each label in `missing` (EEO via section 4)
     and re-run until `[]`: `s.mark_submit_clicked` refuses while the last check failed;
   - the résumé field shows `resume.pdf` (or the renamed file) and the cover letter field has text or file;
   - no field contains `[FILL IN`, `TODO`, `lorem`, `{{`, `(((`;
   - name, email, phone equal the profile values exactly;
   - the bot scan is still clean.
   Any failure → fix once if trivial (retype a value); else STOP, Action Item type `review`.
3. If `not s.can_click_submit()` (`CAREEROS_AUTO_SUBMIT=0`, tier `auto_submit: false`, assisted ATS, or already clicked): status `needs_review`,
   Action Item type `review`, priority H for tier A, `what`: "Review & submit <company> <role>. Form is
   filled in the open tab. Screenshot: <prefill_review path>" plus, when any `answers.json` entry has
   `needs_review: true`, "Check answers: <question labels>", `link`: apply_url. Leave the tab open.
   `s.finish("staged", reason="assisted: review & submit")` (outcome `staged` = filled, nothing clicked;
   its `status` is `needs_review`). Go to 7.
3a. The user's explicit per-job Submit (in chat, phone included: "submit <company>", or naming this job's number
   on an approval list) for a job staged in the apply browser (`careeros apply fill`): run
   `.venv/bin/careeros apply submit <job_id> --approved "<their verbatim words>" --lock-token <token>` instead of
   clicking by hand or building an `auto_submit=True` session. It re-checks every gate (never twice, qa,
   safety, live staged tab), records a `user_approval` step with the words, clicks once, then sets `applied`
   (exit 0), or hands off on a bot check / no confirmation (exit 1, Action Item added), or refuses with nothing
   clicked (exit 2; 3/4 = safety block/skip). Never run it on a yes for another job or a batch-wide "yes".
3b. Auto-submit (user 2026-12-12): for a staged job, run `.venv/bin/careeros apply submit <job_id> --auto
   --lock-token <token>` without asking. It clicks only when the tier has `auto_submit: true`
   (`config/targets.yaml`; any tier), `safety.json auto_submit_allowed` is true (`safety.pause_auto_submit` off) and no `answers.json`
   entry has `needs_review: true` (AI-written essays wait for the user); else exit 2 with the reason, nothing
   clicked: put the job on the approval list for 3a. Same exit codes and hand-offs as 3a.
   When the user submits by hand and
   runs `careeros job status <job_id> applied --lock-token <token>`, the snapshot is frozen then (reason `assisted_stop`, with
   the values recorded here), so do not freeze on this path.
4. Auto-submit: `s.mark_submit_clicked(job_dir)` (writes `submit_clicked: true` to `apply_session.json`
   first; it raises if any earlier session already clicked, or if QA fails on the files as they are now, today's cap
   is reached or the company gate blocks). If it raises, nothing was clicked: do not click. Screenshot,
   `s.finish("needs_review", reason=<its message>)`, Action Item type `review` with that message, status needs_review,
   go to 7. Never catch it and go on. Only when it returns: one click on the submit control from adapters.md.
5. Wait and poll for a success signal (adapters.md "Success detection", up to 20 s).
   - Success: screenshot → `s.shot(..., "confirmation")`; `s.finish("submitted", confirmation_text=...)`;
     freeze what went out: `from careeros.apply.snapshot import freeze; freeze(job_dir, session=s)`
     (copies résumé, cover letter, answers, posting and the recorded field values into
     `<job_dir>/submitted/<stamp>/`, read-only; never overwrites an earlier one); then status `applied` (`careeros job status <job_id> applied --lock-token <token>`), then
     `.venv/bin/careeros tracker upsert <job_id> --field DateApplied=today --field ATS=<ats> --field ResumeVersion=<meta.resume_version> --field Status=applied --lock-token <token>`.
   - Bot/verification rejection: `from careeros.apply.session import bot_text_type`;
     `bot_text_type(<page text>)` not None (e.g. Lever's "There was an error verifying your application")
     → section 6 (`blocked`, `bot_detection` Action Item). Do NOT click submit again.
   - Validation error shown: read it. Do NOT click submit again. `s.finish("needs_review", reason="validation: <text>")`,
     Action Item type `review` with the error text. Status needs_review.
   - No signal and no error after 20 s: run the bot scan; positive → section 6; else
     `s.finish("needs_review", reason="no confirmation detected")`, Action Item type `review` ("check whether
     the application went through before resubmitting"), status needs_review.
   - Settle every unconfirmed submit before the run ends (user 2026-12-12: never stop at "clicked, unknown"):
     (1) read the same tab again after 60 s (late redirect or confirmation text → applied); (2) a validation
     error on the page means it was NOT submitted: say so plainly and ask the user before any second click;
     (3) else `/inbox-sync` for this company only (a "thank you for applying" mail since the click → applied).
     Report each job as applied (with the evidence), not submitted (with the error) or still unknown.

## 6. CAPTCHA / bot detection

1. Screenshot → `s.shot(..., "bot_detection")`.
2. Append or update the entry in `src/careeros/apply/detection.yaml` (`entries:`), fields per the file
   header, `skip_auto: true`.
3. `s.finish("blocked", reason="bot_detection:<type>", action_item=<the item>)`.
4. Action Item type `bot_detection`, priority H, `what`: "<type> at <company> (<ats>). Form filled up to
   <last ok step>. Open <apply_url>, complete the check, submit. Materials in <job_dir>.", `link`: apply_url.
5. Status `needs_review`. Leave the tab open.

## 7. Always, last

1. `s.save(job_dir)` (writes `apply_session.json`, appends to `log.md`).
2. Append any Action Item to the tracker `Action Items` tab:
   `.venv/bin/careeros action add "<what>" --type <type> --job <job_id> --priority <H|M> --link <apply_url> --needs laptop`
   (review/submit items need the laptop; use `phone` only for items answerable by text).
3. Run the status command from section 1 with the final outcome: `applied` on submitted, else `needs_review`.
4. Close the tab only on `submitted` or `failed`; keep it open for `needs_review` / `blocked`. At the end of
   every apply batch run `.venv/bin/careeros apply tidy`: it confirms late confirmation pages, closes the
   apply-browser tabs of applied/skipped jobs and lists clicked-but-unconfirmed jobs for step 5's inbox check.
   Close any Claude-in-Chrome tab you opened for a job that is now applied or skipped (`tabs_close_mcp`).
5. Learn from the session. For each hurdle this run hit and worked around (a control that needed a wait, a
   step adapters.md does not describe, a field that needed a non-obvious source), record it once:
   `.venv/bin/careeros learn lesson "<one factual line, no personal data>" --ats <ats> [--company "<company>"] --job <job_id>`.
   Only genuine, reusable hurdles (not "filled the form"); skip anything already in the Known hurdles list.
   Add the same lines to the RESULT as `learned: [...]` (empty list when nothing was learned).
6. Post-apply autopilot (user 2026-12-01: "That should just be a given"). When this run, or the batch it is
   part of, ends with at least one `submitted`, the calling agent starts these without being asked, each as its
   own sub-agent, once per batch (not per job): (a) `/find-contacts` + `/draft-outreach` for every job just
   submitted, plus any follow-up the tracker says is due; (b) `/inbox-sync` (confirmations, rejections,
   interviews); (c) the next job search (`careeros scout --sync`, then score the newest postings). Drafts are
   free; every send still needs the user's yes per item. Headless (`careeros batch run`): the batch driver writes
   `data/runs/post_apply.json` and the next `careeros tick` runs inbox-sync and scout at once; outreach drafting
   waits for chat (the tick's `reach_out` Action Item asks for it). `s.save()` already logged this attempt to
   `attempts.jsonl` for the retro (`careeros telemetry retro`).
7. Print exactly one final line: `s.result_line()` → `RESULT: {"job_id":..., "outcome":..., "status":..., "learned": [...], ...}`.

## Hard rules

- Never click submit twice. Never retry after a validation error without a human.
- Never answer legal, salary, or demographic questions outside `standard_answers.yaml`.
- Never invent text. Anything missing is an Action Item, not a guess.
- Never use "Apply with LinkedIn" or any LinkedIn automation.
- Never create accounts with invented passwords; Workday account creation is an Action Item unless `WORKDAY_PASSWORD` is set.
- Logins come only from `.venv/bin/careeros creds get` (section 2a); never print a password or store it in job data.
- One job per invocation. One tab per job.
