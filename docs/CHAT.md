# Chat instead of clicking

You never need to remember commands: say what you want and Claude runs them. The commands below are for reference.

The web UI (`careeros ui`) is a read-only dashboard: **Today** and **Jobs** (table, board, ticking). Everything else is done in Claude Code chat, with the skills in `.claude/skills/` and the `careeros` CLI (`docs/COMMANDS.md`). Decision: DEC-024. The whole path from onboarding to follow-ups is in [PROCESS.md](PROCESS.md).

| You want to | Say, or run now |
|---|---|
| "Next round" email / "You moved forward" line in the digest | paste its prompt; Claude helps you prepare (`/interview-prep`) for that stage. The section reads job status history, so it shows however the status changed |
| A line in the email digest | copy its "Paste in Claude" prompt (`career-os digest: ...`) into a chat; Claude does it and closes the items it points to (by job or type; no ids in the email). Or say "look at the email": Claude reads the newest `career-os · Jobs` email. Wording: `notify.prompts` in `config/pipeline.yaml` |
| Which filters exist, what each removed | the Search tab of `careeros view`; say e.g. "Only jobs posted in the last 14 days" or "Only remote and hybrid jobs" and Claude edits `config/targets.yaml` |
| Start pipeline (Jobs page) | `/prepare-job <id>` or `careeros batch create` + `batch run` (`batch show` for progress) |
| Check a job (paste or upload a posting) | paste the posting in chat and run `/score-job`; then `/prepare-job` |
| Cold outreach for my best applications | "draft outreach for my top 3" → `careeros outreach targets --top 3`, then `/find-contacts <id>` and `/draft-outreach <id>` per job; emails: `careeros outreach emails <id>` |
| Send my outreach | `careeros outreach kit`: paste its markdown in chat (links + copy blocks); "sent X" → `careeros outreach sent <id> --contact X` |
| Résumé match / reuse | `careeros resume match <id>`, `careeros resume pick <id>` |
| Referrals (who do I know at these companies?) | download LinkedIn's export (csv or zip) to ~/Downloads, "import my network" → `careeros network import` (finds it); `careeros network match`; `/today` lists them; `/draft-outreach <id>` drafts the ask |
| Writing standards | correct any draft in chat; `/writing-standard` turns corrections into a standard you approve (runs by itself before drafting) |
| Add a job from a screenshot | send a screenshot of a posting: `/add-job` (finds URL, adds, prepares, stages, drafts outreach, then one approval list) |
| Add companies / job sources | "add <company>": `careeros company find-board "<name>"`; "job alerts": `/job-alerts` (LinkedIn alert emails → boards) |
| "What can you do?" / what's available | read `docs/CATALOGUE.md` (every feature by task) |
| Today (needs-you, top picks) | still in the UI; in chat: `/today` (read-only) |

New chat skills (DEC-024):
- `/advice`: paste outside advice, get a verdict adopt / park / reject with evidence; logged to `.agent/ADVICE.md`.
- `/today`: the dashboard in chat, read-only.
- `/interview-prep <id>`: writes `interview_prep.md` in the job folder from `profile/master.yaml` bullet ids.
- `/score-job` now also writes `gaps[]` (stated requirements the profile does not evidence, plus logistics (start date, relocation, on-site)).

Changing your mind (Claude edits files or runs existing commands; you only say it):
- "Don't apply to `<company>`": Claude adds it to `config/companies.yaml: blocklist.companies` (keeping comments) and sets that company's open jobs (found, scored, queued, needs_review) to skipped with `careeros job status <id> skipped --note blocklist`. Scout and score-job keep enforcing the blocklist. "Unblock `<company>`" reverses it.
- "This posting is fine" / "mark safe": `careeros safety clear`, then `careeros job status <id> queued`.
- "Close these action items": `careeros action done <id>` for each id.

After a batch submits: Claude starts the post-apply autopilot unasked (outreach drafts + due follow-ups,
`/inbox-sync`, next search; sends still need your yes). "How is the process going?" / "retro": `careeros
telemetry retro` (stage times, fill failures, QA, follow-up coverage, replies by channel, confirmations, trend).

- "Submit `<company>`" (your explicit yes for one staged application, phone included): `careeros apply submit <id> --approved "<your words>"`. It re-checks every gate, records your words, clicks submit once, and marks the job applied or tells you what to finish by hand.

Hard rules still apply in chat: no fabricated résumé facts, no guessed legal or salary answers, nothing submitted without your yes or `auto_submit`.
