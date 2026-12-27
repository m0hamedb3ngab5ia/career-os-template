# Find and score

"Add this job", "add the ones from my job alerts", "what is left to score?".

## Sub-features

- `job add --from-alert` (LinkedIn/Indeed/Handshake alert rows; nothing is fetched).
- `job filters` the score-job hard filters in code (exit 3 = skip, writes `score.json`).
- `run score --dry-run` the ranked queue; `jobs list`.

## How to get to it (user POV)

Chat (`/add-job`, `/job-alerts`, "score my new jobs") runs these commands; scout fills the list on a schedule.

## Driving it with verify

```bash
V=.claude/skills/verify-careeros/scripts/verify
$V new
EV=$($V path)
printf '[{"title":"Backend Engineer","company":"Initrode","url":"https://www.linkedin.com/jobs/view/123456?tracking=x"}]' > $EV/root/alerts.json
$V expect 0 "added" -- job add --from-alert alerts.json
grep -l '"Initrode"' $EV/root/data/jobs/*/posting.json   # the add wrote the posting
$V expect 0 "exists" -- job add --from-alert alerts.json
$V seed job fit-1
$V seed job senior-1 --company Globex --title "Staff Software Engineer, 10+ years"
$V expect 0 '"hard_filter_fails": []' -- job filters fit-1
$V expect 3 '"skip_reason": "title_senior"' -- job filters senior-1
$V expect 0 "excluded" -- run score --dry-run
$V expect 0 "needs description" -- run score --dry-run
$V expect 0 "Initrode" -- jobs list
grep 'title_senior' $EV/root/data/jobs/senior-1/score.json   # written by job filters
grep -h '"url"' $EV/root/data/jobs/*/posting.json | grep linkedin   # tracking query stripped
$V expect 1 "LinkedIn is never opened" -- job add https://www.linkedin.com/jobs/view/42
$V clean
```

Proof: the PASS lines in `$EV/results.txt`, `jobs list` in the transcript, the stripped LinkedIn URL.

## Gotchas

- Scoring itself (`/score-job`, `run score` without `--dry-run`) is an agent call: not proven.
- `scout` and `job add <url>` need the network; the script refuses the first, the dead proxy stops the second.
