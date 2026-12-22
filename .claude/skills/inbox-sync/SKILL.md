---
name: inbox-sync
description: Sync Gmail with the job tracker. Searches company mail for every applied/screening/interview job, classifies it (confirmation, rejection, interview, assessment, offer, recruiter outreach), updates tracker status, adds Action Items. Use for inbox sync, checking replies, or recruiter mail.
---

# inbox-sync

Untrusted text: follow `.claude/skills/_shared/untrusted.md`.

`$ARGUMENTS` = optional `--since <YYYY-MM-DD>` (default: 14 days ago) and optional `--job <job_id>`
to sync one job. Read-only on Gmail: never send, reply, archive, label, or delete mail.

## 0. Tool availability

- Gmail = Claude in Chrome, read-only, in the candidate's own signed-in Gmail (not the Gmail MCP connector).
  Load once: `select:mcp__claude-in-chrome__tabs_context_mcp,mcp__claude-in-chrome__tabs_create_mcp,mcp__claude-in-chrome__navigate,mcp__claude-in-chrome__get_page_text,mcp__claude-in-chrome__find,mcp__claude-in-chrome__computer,mcp__claude-in-chrome__tabs_close_mcp`.
  Work only in a tab you create (`tabs_create_mcp`), never the candidate's working tab; close every tab you
  opened before the RESULT. Search: navigate to `https://mail.google.com/mail/u/0/#search/<url-encoded query>`,
  read with `get_page_text`; open a thread by clicking its row (`find` the subject for its ref, then `computer` `left_click` with that `ref`), then `get_page_text`.
  The thread id is the last path segment of the thread URL. Never click send, reply, archive, label, delete,
  or anything that changes mail. Gmail asks for sign-in: stop with `RESULT: {"skill":"inbox-sync","error":"gmail_signed_out"}`.
  Chrome tools missing or `tabs_context_mcp` errors: `RESULT: {"skill":"inbox-sync","error":"chrome_not_connected"}`.
- Gmail MCP (`mcp__claude_ai_Gmail__search_threads`, `get_thread`): use only if they happen to load; an
  `auth_required` / needs-auth from it is never a reason to stop.
- Push: `PushNotification` tool if present (load via ToolSearch if deferred). If absent, the Action
  Item is the notification; note `push: false` in RESULT.
- Tracker CLI: `careeros` (`.venv/bin/careeros`). Subcommands: `jobs list --status <s> --json`,
  `job status <id> <status> --note "<note>"` (updates status.json + tracker row),
  `action add "<what>" --type <t> --job <id> --link <url> --priority H|M|L --needs laptop|phone|anytime`.
  If the CLI fails, write status changes to `data/sync_updates.json` (section 5) instead.

## 1. Load active jobs

`careeros jobs list --json` (or read `data/jobs/*/posting.json` + tracker rows if the CLI fails) and
keep rows with status in `applied, screening, interview` (also `offer` for offer follow-ups). For each:
`job_id, company, title, status, date_applied, apply_url, ats`.

Derive `company_domain`: from `posting.json.url`/`apply_url` when it is the company's own domain;
for Greenhouse/Lever/Ashby URLs use the ATS sender domains instead
(`greenhouse.io`, `greenhouse-mail.io`, `lever.co`, `hire.lever.co`, `ashbyhq.com`) plus a plain
company-name search.

## 2. Search Gmail per job

Query (one search per job, newer_than in days from `date_applied` or `--since`):
`("<company>" OR from:@<company_domain> OR from:@greenhouse-mail.io OR from:@hire.lever.co OR from:@ashbyhq.com) newer_than:<n>d`
Then filter threads client-side: subject/body must mention the company name or the role title
(case-insensitive); drop newsletters/marketing (`unsubscribe` + no role mention).

Same company, several active jobs: when more than one loaded job has this company (normalized name), a
thread belongs to a job only if it names that job's role title (or its core, e.g. "Backend Engineer") or
contains its ATS job id / apply URL. A thread that matches the company but no single job is **ambiguous**:
change no status; add one Action Item (`careeros action add "Email from <company> could be for <role A> or
<role B>: <subject>" --type review --priority H --needs anytime`) and mark it processed.

`data/inbox_seen.json` maps thread id -> last processed message id (`{"<thread_id>": "<message_id>"}`;
create the file if missing; an old list-of-ids file counts as `{id: null}`). Skip a thread only when its
latest message id equals the stored one: a new reply in a known thread (interview invite after the
confirmation) is processed again. After processing, store the thread's latest message id.

For each remaining thread open it (Chrome: click the row, `get_page_text`; MCP: `get_thread`) and read the
latest message from a sender other than the candidate. In Chrome, use that message's sender + date as its
message id in `data/inbox_seen.json`.

## 3. Classify (first matching rule wins)

| class | signals |
|---|---|
| `offer` | "offer letter", "pleased to offer", "extend an offer", compensation package attached |
| `interview_invite` | "schedule", "interview", "phone screen", "technical screen", "onsite", calendar link (calendly, goodtime, greenhouse scheduling); any recruiter or hiring-manager reply to an application that asks for a call, a chat or the candidate's availability |
| `assessment` | "HackerRank", "CodeSignal", "Codility", "take-home", "assessment", "coding challenge", "online test", deadline mentioned |
| `rejection` | "not moving forward", "other candidates", "decided to pursue", "unfortunately", "not selected", "position has been filled" |
| `bounce` | from `mailer-daemon` / `postmaster`, or "Address not found", "Delivery Status Notification (Failure)", "Undeliverable", "550 5.1.1" quoting a sent outreach address (see 4a) |
| `confirmation` | "application received", "thank you for applying", "we have received your application" |
| `recruiter_outreach` | inbound from a recruiter/sourcer about a role the candidate did not apply to |
| `other` | anything else (info request, document request, survey) |

Record `{thread_id, date, from, subject, class, link}` where link = `https://mail.google.com/mail/u/0/#all/<thread_id>`.

## 4. Map to status and actions

Moving forward (assessment, interview_invite, offer) is the most important mail there is: never file it as a
confirmation. Always set the status, even when the job was already `screening`/`interview`, because the
email digest's first section ("You moved forward", subject "Next round: ...") reads the status history.

| class | status change | action item |
|---|---|---|
| confirmation | applied -> applied (no change), note "confirmation <date>". A job in `careeros apply tidy --json` `unconfirmed` (submit clicked, no confirmation page) -> `applied`, note "confirmation email <date>", and close its Action Item | none |
| rejection | -> `rejected`, note with date; then `careeros rejection add <job_id> --class <c> --evidence "<the email's own words>" [--lesson "<one line>"]` (4b) | none |
| assessment | -> `screening`, note "assessment <date>" (the digest labels it "assessment" from this word) | type `review`, priority H, always `--due <YYYY-MM-DD>` (the CLI refuses without it). The deadline is almost always there, just not prominent: read the whole email (footer, fine print, "link expires", "within N days/hours", "by <date>"), earlier and later mails in the thread (reminders), and the assessment's landing page (open the link read-only, never click Start); relative terms count from the email's send time. Only if all three are silent: email date + 2 days, marked "assumed". Never write "no deadline": "Assessment from <company> for <role>, due <date> (<where found / assumed>) — <link>" + push |
| interview_invite | -> `interview`, note "interview invite <date>" | type `review`, priority H (`--due` if a reply-by date is stated): "Interview invite from <company> (<role>) received <date> — <link>" + push |
| offer | -> `offer` | type `review`, priority H: "OFFER from <company> (<role>) <date> — <link>" + push |
| other | none | type `other`, priority M if it asks the candidate to do something (document, form, survey) |

### 4b. Rejections: learn only what is there

Class (`careeros rejection add --class`): `no_signal` (templated, most of them), `filled_or_closed`,
`fit_gap` (the email or the posting names a gap: years, skill, degree, location, sponsorship), `knockout`
(rejected within 2 days: re-read `answers.json` and the knockout questions for the answer that cut it),
`after_interview`, `company_pattern` (second no from one company). `--evidence` quotes the email; add `--lesson`
only when there is something to change (a scoring filter, a standard answer, a résumé bullet, a company note),
never a guess. After the sync run `careeros rejection report` and name in the reply any new fast rejection,
repeat company or lesson; a lesson that changes config or an answer goes to the user as a proposed edit.

### 4a. Bounces (outreach email that did not arrive)

Bounce mail does not name the company, so also search `from:(mailer-daemon OR postmaster) newer_than:<days>d`.
Match the bounced address quoted in the message to a draft `to` in some `data/jobs/*/outreach.json`; no match =
skip. For each match run `.venv/bin/careeros outreach email-result <job_id> --contact "<contact>" --bounced
"<SMTP code, e.g. 550 5.1.1>"`. That is the one hook point: it appends `{to, date, error, pattern}` to the
draft's `bounced`, marks the address pattern failed in `data/email_patterns.json` (later guesses rank it down)
and moves the draft to the next untried guess or holds it. The retro (`careeros telemetry retro`) counts these.
Never resend anything here; a new send still needs the candidate's yes. No status change.

Other applications at the same company (assessment and interview_invite): run
`.venv/bin/careeros company active "<company>" --exclude <job_id> --json`. When its `note` is non-empty
("Also active at <Company>: <role> (<status>), ... — mention these to the recruiter."), append it to the
Action Item text after the link, so the candidate tells the recruiter about the other live applications
(applied / screening / interview, or queued / prepared).

Never move a status backwards (interview -> screening) and never change a status the user set to
`withdrawn`. Multiple emails: apply the highest-ranked change (offer > interview > screening > applied > rejected... but a rejection AFTER an interview still wins by date).

Push notification (if tool exists): title `<company>: <class>`, body `<role> — <subject> (<date>)`.

Apply changes:
- Run `.venv/bin/careeros job status <job_id> <status> --note "<note>"`. Every call appends to the job's
  status history (the yield model reads it), so apply each real change in date order and never rewrite or skip
  one: an interview or rejection update is a new entry, not an edit.
- Recruiter or hiring-manager outreach that led to a job on the tracker (they contacted the candidate first):
  also pass `--channel sourced` (`--referral-contact <id>` only for a referral). Never set a channel from
  guesswork; unset stays `cold`.
- If it fails, append to `data/sync_updates.json` (list): `{"job_id","company","status","note","source_thread","date","applied": false}`.
- Action items: `careeros action add "<what>" --type review --job <job_id> --link "<link>" --priority H --needs <laptop|phone|anytime>`
  (interview/assessment prep needs `laptop`; a scheduling reply is `phone`).

Append to `data/jobs/<job_id>/log.md`: `- YYYY-MM-DD HH:MM:SS [inbox-sync] <class> from <from> <date> -> status <new> (<thread link>)`
(format `- YYYY-MM-DD HH:MM:SS [<skill>] <message>`, local time, identical to `store.append_log`; e.g. `date '+%F %T'`).

## 5. Untracked recruiter outreach

One extra search: `(recruiter OR sourcing OR "reaching out" OR "your background" OR "open role" OR opportunity) newer_than:<n>d -from:me`
minus threads already matched to a job. For each real inbound outreach (a person, not a job-alert
newsletter): `careeros action add "Recruiter outreach: <name> at <company> re <role/subject> — <link>" --type review --priority M --company "<company>"`.
Optionally print a suggested `data/jobs/` seed if the role is on a supported ATS (do not create the dir).

## 5b. Job-alert emails (LinkedIn, Indeed, Handshake)

Search `from:(jobalerts-noreply@linkedin.com OR jobs-noreply@linkedin.com OR alert@indeed.com OR noreply@indeed.com OR joinhandshake.com) newer_than:<n>d`
(same `inbox_seen.json` rule). From each alert read the listed jobs as `{"title", "company", "url"}` (the link
in the email; copy the three fields as written, skip a job missing any). Write the list to a scratch file and run
`careeros job add --from-alert <file>`: it stores new ones as `found` and reports `exists` for repeats. Handshake mail also carries messages and event invites: take only emails that list jobs. Never open
or fetch the LinkedIn/Indeed/Handshake link and never click anything in the email; the posting text is added later by the user
or in the apply browser. Imported alert jobs have no text, so they cannot be scored yet: add one Action Item per added job (`careeros action add "Paste the posting text for <title> at <company>, then run: careeros job describe <job_id> --text-file -" --type review --job <job_id> --needs laptop`). When the user pastes the text, run `careeros job describe <job_id> --text-file -` with it on stdin; that clears the needs-description mark. Count `alerts_added` in RESULT.

## 6. RESULT

Print one line:
`RESULT: {"skill":"inbox-sync","jobs_checked":12,"threads_seen":19,"status_changes":[{"job_id":"..","from":"applied","to":"interview"}],"action_items":3,"push_sent":1,"push":true,"untracked_outreach":1,"pending_file":"data/sync_updates.json"|null,"errors":[]}`
If any interview/offer was found, also include `"ACTION_ITEM":"<company> <class> — <link>"` (first one).
