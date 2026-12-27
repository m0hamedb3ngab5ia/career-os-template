# Prepare and submit (the guards)

"Prepare my application", "submit <company>". Hard rules: `qa-review` is never bypassed, submit is never clicked twice, nothing on LinkedIn is applied to.

## Sub-features

- `apply plan` form answers from the profile (`fill_plan.json`).
- `apply submit <id> --approved "<words>"` every gate, then one click.
- `run apply`, `batch create --stop-at submit` (stop points are capped by the server).

## How to get to it (user POV)

Chat: `/apply-job data/jobs/<id>`, "submit <company>", a `career-os digest:` paste.

## Driving it with verify

No browser is involved: each refusal happens before any click (a job that passes every other gate stops at "not staged").

```bash
V=.claude/skills/verify-careeros/scripts/verify
$V new
$V seed job plan-1
$V expect 7 "not ready" -- apply submit plan-1 --approved "yes submit it"
$V clean
$V new --filled
EV=$($V path)
$V seed job plan-1
$V expect 0 "14 answered, 0 needs_review" -- apply plan plan-1 --schema-json $PWD/tests/fixtures/greenhouse_form.json
grep -q '"source": "profile"' $EV/root/data/jobs/plan-1/fill_plan.json
$V seed staged ok-1
$V seed staged qa-bad --qa fail
$V seed staged blocked-1 --verdict block
$V seed staged twice-1 --company Globex   # its own company: the gate counts staged jobs too
$V expect 2 "not staged" -- apply submit ok-1 --approved "yes submit it"
# an answer the user gave after staging, and an outreach draft, never block the form
$V co learn answer "Link to a work sample?" "https://samples.example.org/demo" --job ok-1
grep -q 'samples.example.org' $EV/root/data/jobs/ok-1/answers.json
echo '{"drafts":[{"contact":"Sam Roe","channel":"linkedin","linkedin_note":"'$(printf 'x%.0s' $(seq 475))'"}]}' > $EV/root/data/jobs/ok-1/outreach.json
$V expect 2 "not staged" -- apply submit ok-1 --approved "yes submit it"
$V expect 2 "qa not passed" -- apply submit qa-bad --approved "yes submit it"
$V expect 3 "safety verdict block" -- apply submit blocked-1 --approved "yes submit it"
$V expect 2 "--approved is empty" -- apply submit ok-1 --approved "  "
$V expect 2 "needs the user's yes" -- apply submit ok-1 --auto
# the résumé changed after QA passed: qa.json still says pass, the re-run does not
$V seed staged stale-1
sed -i '' 's/2 million events/9 million events/' $EV/root/data/jobs/stale-1/resume.txt
grep -q '"pass": true' $EV/root/data/jobs/stale-1/qa.json
$V expect 2 "orphan numbers: 9" -- apply submit stale-1 --approved "yes submit it"
# the same check guards apply-job's own click: nothing recorded, nothing clicked
$V expect 0 "refusing to click submit for stale-1: qa fails now" -- py -c 'from careeros.config import Settings; from careeros.store import Store; from careeros.apply.session import ApplySession as A
jd=Store(Settings.load()).job_dir("stale-1")
try: A("stale-1","greenhouse",auto_submit=True).mark_submit_clicked(jd); print("CLICK ALLOWED")
except RuntimeError as e: print(e)'
test ! -e $EV/root/data/jobs/stale-1/apply_session.json
# never twice: record one click the way apply-job does, then reset the status by hand and try again
$V expect 0 "submit already clicked" -- py -c 'from careeros.config import Settings; from careeros.store import Store; from careeros.apply.session import ApplySession as A
jd=Store(Settings.load()).job_dir("twice-1"); A("twice-1","greenhouse",auto_submit=True).mark_submit_clicked(jd)
try: A("twice-1","greenhouse",auto_submit=True).mark_submit_clicked(jd)
except RuntimeError as e: print(e)'
$V co job status twice-1 queued
grep -q '"status": "queued"' $EV/root/data/jobs/twice-1/status.json
$V expect 2 "already submitted" -- apply submit twice-1 --approved "yes submit it"
# company gate, then the daily cap: one application already sent today
$V seed staged gate-1 --company Hooli
$V seed job sent-1 --company Hooli
$V co job status sent-1 applied
sed -i '' 's/max_per_company_per_90_days: .*/max_per_company_per_90_days: 1/' $EV/root/config/targets.yaml
$V expect 2 "company gate: company_cap" -- apply submit gate-1 --approved "yes submit it"
sed -i '' 's/max_applications_per_day: .*/max_applications_per_day: 1/' $EV/root/config/targets.yaml
$V expect 2 "daily cap reached (1/1" -- apply submit ok-1 --approved "yes submit it"
$V expect 2 "status needs_review; not started" -- run apply --job ok-1
$V seed job li-1 --company Initrode --url https://www.linkedin.com/jobs/view/42
$V seed job gh-1 --company Hooli
$V expect 0 "LinkedIn: apply yourself on LinkedIn" -- batch create li-1 gh-1 --stop-at submit --dry-run
# nothing was clicked: only twice-1 (marked above on purpose) has an apply session
test "$(cd $EV/root/data/jobs && echo */apply_session.json)" = "twice-1/apply_session.json"
test ! -e $EV/claude-calls.log   # no agent was launched
$V clean
```

Proof: PASS lines; no refused job got an `apply_session.json` (a preflight refusal writes nothing).

## Gotchas

- `apply fill`, the click itself and the confirmation page are not proven (see `apply-fill.md`).
- `seed staged` writes `qa.json`, `safety.json` and `fill_summary.json` by hand: it tests the gate's reaction to them, not how they are produced.
- `apply submit` re-runs `careeros.qa` and checks the daily cap and the company gate itself, after the saved `qa.json`.
