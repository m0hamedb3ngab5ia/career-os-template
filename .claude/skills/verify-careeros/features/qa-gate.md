# Résumé and QA gate

"Tailor my résumé for this job" ends in `qa-review`; its deterministic half is `python -m careeros.qa <job dir>`.

## Sub-features

- `resume shortlist` bullet ids per posting keyword, no LLM.
- QA hard checks: truth trace, number audit, banned phrases, example identity; the outreach policy checks are in `digest-outreach.md`.
- `render.py` writes `resume.tex` / `resume.txt` (PDF only with `tectonic`).

## How to get to it (user POV)

Chat: `/prepare-job <id>` → `/tailor-resume` → `/write-cover-letter` → `/qa-review`.

## Driving it with verify

`qa` exits 0 even when the gate fails: assert on the JSON `"pass"`, not the exit code.

```bash
V=.claude/skills/verify-careeros/scripts/verify
$V new
EV=$($V path)
$V seed qa-job
$V expect 0 '"pass": true' -- py -m careeros.qa data/jobs/t1
$V expect 0 "bullet_shortlist.json" -- resume shortlist t1
grep -q 'acme\.' $EV/root/data/jobs/t1/bullet_shortlist.json
cp $EV/root/data/jobs/t1/resume.txt $EV/resume.good.txt
sed -i '' 's/2 million events/9 million events/' $EV/root/data/jobs/t1/resume.txt
$V expect 0 "orphan numbers: 9" -- py -m careeros.qa data/jobs/t1
$V expect 0 '"pass": false' -- py -m careeros.qa data/jobs/t1
cp $EV/resume.good.txt $EV/root/data/jobs/t1/resume.txt
echo "Excited to apply, I leveraged Kafka." >> $EV/root/data/jobs/t1/cover_letter.md
$V expect 0 "banned_phrases: " -- py -m careeros.qa data/jobs/t1   # the fail reason, not the check's name
$V expect 0 '"pass": false' -- py -m careeros.qa data/jobs/t1
$V clean
$V new
$V seed qa-job --example-identity
$V expect 0 "example candidate data" -- py -m careeros.qa data/jobs/t1
$V clean
```

Proof: PASS lines; the fabricated number and the untouched example candidate both fail the gate.

## Gotchas

- `seed qa-job` reuses the fixtures of `tests/test_qa.py`; a schema change breaks both together.
- The qa-review rubric (relevance, voice, fabrication audit) is an agent step: not proven. `qa.json` is written by that skill, not by this command.
