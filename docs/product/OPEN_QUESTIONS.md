# Open questions

### Q-001 Who is the template for?
- Links: VISION User, NFR-005
- Default (recommended): owner first; template users = technical Mac users who self-serve via GETTING_STARTED. macOS-only stays.
- Answer (2026-10-04): anyone job hunting. Now: technical users clone + build. Later: hosted web app or downloadable app. Never an API key: user signs in to own subscription (Claude Code login, Codex CLI "Sign in with ChatGPT", other); app only checks signed-in status. → USR-030. Arch note: subscription logins live in local CLIs, so downloadable app is the likely fit; verify each provider's terms on third-party use of subscription login before build.
- Status: answered

### Q-002 Success metrics
- Links: VISION, REQ-092
- Default (recommended): applications/week, QA first-pass rate, interview rate by tier, candidate minutes per application.
- Answer (2026-10-04): default metrics accepted + marketing metrics: hours saved, applications sent, interview rate vs manual, match-score lift; opt-in aggregate for website. → USR-032.
- Status: answered

### Q-003 Auto-submit: does Tier B/C actually auto-submit today?
- Links: REQ-033, REQ-046
- Evidence: README.md:44 says Tier B/C on GH/Lever/Ashby submit after QA; policy.py:25 `enabled: false` default, scheduled apply path not built (TODO.md:33), `apply fill` never submits.
- Default (recommended): assisted-only is the product today; README fixed to match; auto-submit stays a later opt-in.
- Status: answered
- Answer (2026-10-04): Auto-submit = additional opt-in mode to build, alongside assisted. Not the only method. README overstates today's behaviour → fix.

### Q-004 Half-built features: keep in scope?
- Links: REQ-038 Lever/Ashby/Workday adapters, REQ-063 inbox sync, REQ-046 scheduled apply, REQ-079 phone, REQ-092 weekly report
- Default (recommended): keep 038 + 063 (next), defer 046/079/092 to Later.
- Status: answered
- Answer (2026-10-04): Keep near-term: REQ-038 adapters, REQ-063 inbox sync, REQ-092 weekly report. Defer REQ-079 phone. REQ-046 in scope via Q-003.

### Q-005 Gmail auto-send
- Links: REQ-062
- Evidence: ARCHITECTURE.md:32 "Gmail auto-send after template confirmed" vs UI shows sending off; qa_ext checks `email_autosend_verified`.
- Default (recommended): drafts only for now; auto-send a later opt-in.
- Status: answered
- Answer (2026-10-04): Drafts only. Gmail auto-send rejected for now.

### Q-006 `/kit` component page shipped to users
- Links: REQ-078
- Default (recommended): keep but hide from nav (dev-only); cheap, aids UI work.
- Status: answered
- Answer (2026-10-04): Keep /kit, hide from nav (dev-only).

### Q-007 Prompt injection from posting text
- Links: ARCHITECTURE threat model, REQ-020..023
- Default (recommended): accept current `dontAsk` + allowedTools; add QA check later only if seen.
- Answer (2026-10-04): implement protections. → USR-033 (posting text = data only, flag suspected injection, never act on it).
- Status: answered

### Q-008 Action Items source of truth
- Links: REQ-052, REQ-073
- Evidence: TODO.md:52 move xlsx → data/action_items.json
- Default (recommended): approve the move as a requirement change (next Feature lane).
- Answer (2026-10-04): move to data/action_items.json; xlsx kept as synced backup.
- Answer (2026-10-05): json is the source of truth, atomic write like status.json; xlsx is a one-way synced view (json → xlsx only, never edited in Excel). → REQ-123, TASK-026 (not built).
- Status: answered

### Q-009 Résumé file types and size
- Links: REQ-093, REQ-101
- Default (recommended): PDF + DOCX, ≤5 MB; samples also txt/md.
- Answer (2026-10-04): default accepted.
- Status: answered

### Q-010 What does a comment on feedback do?
- Links: REQ-096, USR-002
- Default (recommended): AI re-drafts the suggestion using the comment; user then applies or dismisses. Alt: comment is just a note.
- Answer (2026-10-04): default accepted.
- Status: answered

### Q-011 Résumé types besides master
- Links: REQ-099, USR-003
- Default (recommended): `variant` (e.g. role-focused) and `other`; free-text name.
- Answer (2026-10-04): default accepted.
- Status: answered

### Q-012 How the master résumé feeds master.yaml
- Links: REQ-099, REQ-021
- Default (recommended): AI extracts bullets into a proposed master.yaml diff; user approves before write; numbers verbatim. Alt: auto-write.
- Answer (2026-10-04): default accepted.
- Status: answered

### Q-013 Readiness must-haves and what they block
- Links: REQ-102, REQ-103, USR-023
- Default (recommended): must = master résumé set, no example data, work-auth + salary answers, `claude` installed; nice = writing sample, credentials, EEO. Blocks apply only; score/prepare still run.
- Answer (2026-10-04): default accepted.
- Status: answered

### Q-014 Scoring unticked jobs
- Links: REQ-104, USR-024
- Default (recommended): score all scouted jobs (helps choose); prepare/apply only ticked. New jobs start unticked.
- Answer (2026-10-04): default accepted.
- Status: answered

### Q-015 Match threshold for USR-028
- Links: USR-028, REQ-020
- Default (recommended): one user setting "minimum match score" (0-100, default 70) in Settings, reusing the existing fit score; overridable per check.
- Answer (2026-10-04): 70 default.
- Status: answered

### Q-016 LinkedIn/Indeed/Handshake vs "never automate LinkedIn" hard rule
- Links: USR-029, CLAUDE.md hard rules, REQ-010
- Conflict: hard rule forbids automating LinkedIn; their terms forbid scraping; no public job APIs. Options: (a) user-side import only: browser bookmarklet/"send to career-os" on a page the user opened, email job-alert parsing via Gmail inbox sync, saved-search RSS where offered; (b) automated browsing (breaks hard rule + ToS, account-ban risk).
- Default (recommended): (a) only; hard rule stays. Plan in its own `/product new` when USR-029 is scheduled.
- Answer (2026-10-04): (a) user-side import only; hard rule stays. Imports land in a batch that waits for user "ready to tailor"; then tailor résumé/cover letter where needed (reuse per USR-031) + fill instructions. → USR-029.
- Re-answered (2026-11-28, user): add a narrow read-only exception for LinkedIn Jobs search results only, so the user sees which company has which role open, then applies on the company's own site. User accepts the account risk (LinkedIn User Agreement 8.2 bans scrapers and automated access at any pace). Scope: `.agent/DECISIONS.md` "LinkedIn Jobs scan". Alert emails stay the default source.
- Status: answered

### Q-017 Flagged posting: block or warn?
- Links: REQ-109, USR-033
- Default (recommended): block prepare/apply until user clicks "I checked it". Alt: warn only.
- Answer (2026-10-04): default accepted.
- Status: answered

### Q-018 Match score: deterministic keyword coverage vs AI fit
- Links: REQ-111, Q-015
- Default (recommended): deterministic coverage score (cheap, compares all résumés, no AI use); AI fit score (REQ-020) stays for job-vs-candidate. Threshold 70 applies to match score.
- Answer (2026-10-04): default accepted.
- Status: answered

### Q-019 Tweak worth-it rule
- Links: REQ-113, USR-031
- Default (recommended): tweak only if ≤3 bullet swaps gain ≥5 points and reach threshold; tweaked résumé saved as reusable variant per job category.
- Answer (2026-10-04): default accepted.
- Status: answered


### Q-020 Header primary action on Settings and Kit
- Links: REQ-119, TASK-018
- Context: Settings has no header primary action; its sticky SaveBar (Save changes) is the page's primary action. Kit is an internal component showcase, not in nav, with no primary action.
- Default (recommended): Settings counts its SaveBar as the primary action; Kit is exempt from REQ-119's primary-action rule (guidance line still required).
- Answer (2026-10-04): both fine as they are — Settings SaveBar counts as primary action; Kit (/kit, internal component gallery) exempt.
- Status: answered

### Q-021 Next-step card while a batch runs (#142)
- Links: REQ-122, TASK-020
- Answer (2026-10-05): while a batch runs the card keeps "See progress" (current behaviour).
- Status: answered

### Q-022 Meaning of "ticked" in Start pipeline review (#144)
- Links: REQ-117, REQ-104, TASK-017
- Answer (2026-10-05): "ticked" = rows selected in the Jobs table, not the persisted REQ-104 pick.
- Status: answered

### Q-023 Keep "Comment on feedback" in the workspace?
- Links: REQ-096, REQ-125, SCREEN-ResumeWorkspace
- Context: minimal wireframe (2026-10-12) dropped Comment; cards only ✓ / ✕, hand edit covers tweaks.
- Recommended: defer REQ-096 (✕ + edit in place covers it); revisit after user test.
- Answer (2026-10-12): keep. Reply thread under every card; "Apply comment" checkbox sends the reply to AI as feedback (like Claude Design's send-to-Claude). REQ-096 rewritten.
- Status: answered

### Q-024 Labelled sub-scores on the job card
- Links: REQ-130, REQ-111, REQ-020, DEC-022
- Context: competitor move 1 wants 3–4 labelled sub-scores (skills, experience, title, keywords), each with a plain reason linking to evidence. Not yet specified; new scoring work. Card shows one fit number + reasons line only.
- Recommended: defer to after the user test; then a REQ for a per-sub-score breakdown (REQ-111 already has skills + title terms).
- Answer (2026-10-13, user): Deferred (user 2026-10-13): no sub-scores in §2; revisit after user test.
- Status: answered

### Q-025 Which jobs count as "new" top picks
- Links: REQ-127
- Context: band shows 3–5 "new" jobs; "new" undefined. Also: minimum fit for a pick.
- Recommended: found in the last 7 days, fit tier A or B (REQ-020), not skipped / Saved / Applied; fewer than 3 qualify → show those only.
- Answer (2026-10-13, user): Recommended, but window 14 days (not 7): found ≤14 days, tier A/B, not skipped/Saved/Applied; <3 → show those; 0 → empty state + Find jobs.
- Status: answered

### Q-026 Where search preferences live (band heading + Edit link)
- Links: REQ-127, DEC-022
- Context: heading "Top picks for <role> in <city>" needs role + city; prefs may hold several roles/cities; Edit link target undefined.
- Recommended: first role + first city from Settings search section, "+N more" when several; Edit → that Settings section (editable chips later, move 10).
- Answer (2026-10-13, user): Recommended as written.
- Status: answered

### Q-027 What "Fill from résumé" fills on the setup card
- Links: REQ-131, REQ-102, REQ-099
- Context: move 8 names "Fill from résumé" as the primary action; which readiness items can be filled from the master résumé is unspecified.
- Recommended: profile fields + master.yaml sync (REQ-099) only; legal / work-auth / salary answers always asked, never filled.
- Answer (2026-10-13, user): Recommended as written: profile fields + master.yaml sync only; legal / work-auth / salary always asked.
- Status: answered

### Q-028 Applied stage mapping and where skipped jobs go
- Links: REQ-128, REQ-129, REQ-127
- Context: stage sub-tabs Applied/Screening/Interview/Offer/Closed must map to job statuses; Closed = rejected/withdrawn/declined? Skipped jobs have no tab; how a job moves stage on the Board is unspecified.
- Recommended: map existing statuses 1:1, Closed = rejected + withdrawn + declined; skipped jobs behind a "Skipped (n)" filter on Recommended; move stage via the detail status control (Board drag later).
- Answer (2026-10-13, user): Recommended as written; Board drag later.
- Status: answered

### Q-029 Profile one-time "ready" card from REQ-122
- Links: REQ-122, REQ-131
- Context: REQ-122 also showed a card once on Profile when the last must-have closed; REQ-122 is deprecated.
- Recommended: drop it; setup card's disappearance + Top picks on Today is the signal.
- Answer (2026-10-13, user): Recommended as written: drop it.
- Status: answered

### Q-030 What counts as "Needs you" (REQ-132 amber)
- Links: REQ-132, REQ-128
- Context: amber = needs you, but which jobs qualify is unspecified.
- Answer (2026-10-14, user): both: job waiting for the user's review (prepared / filled, not yet submitted) OR job with an open Action Item.
- Status: answered

### Q-031 Scoring budget for a large job backlog
- Links: REQ-104, REQ-128, DEC-022
- Context: LLM scoring costs one headless Claude call per job (~50 s, plan quota). A 750-job backlog took ~10 h. Recommended shows only scored jobs, so unscored jobs are invisible until scored.
- Options: (a) cap: score only the top N new jobs per scan (e.g. 150), ranked by recency + company priority; (b) two-stage: free deterministic match (`resume match`) on every job, LLM-score only jobs above a threshold; (c) on demand: score when the user opens or saves a job; (d) daily budget that scales with plan usage.
- Recommended: (b) + (a): deterministic prefilter on all, LLM-score the top N per scan within a daily cap; the rest wait or score on demand.
- Answer (2026-10-14, user): Recommended as written.
- Status: answered

### Q-032 Retired UI surface: is a trace annotation enough?
- Links: DEC-024, REQ-073..078, REQ-093..101, REQ-105..107, REQ-114..118, REQ-121, REQ-124..126
- Context: the product system has no status for "requirement stays, its UI page is gone". `deprecated` would say the intent is dropped, which is wrong here. Used instead: extra trace.yaml keys `ui: retired-chat-first` (or `partly-retired-chat-first`) and `chat: "<replacement>"`, plus a "UI retired" line under each heading. `trace.py` ignores extra keys.
- Options: (a) keep the annotation; (b) add a real REQ status or a `surface` field to `trace.py`; (c) rewrite each REQ as a chat requirement.
- Recommended: (a) now, (b) if more surfaces move.
- Status: open
