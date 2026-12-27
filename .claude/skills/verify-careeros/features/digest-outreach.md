# Digest and outreach

The daily email ("Follow up / Apply to these / Needs you") and draft-only outreach.

## Sub-features

- `notify digest --dry-run` subject + text, `--html FILE` preview.
- `outreach send` refuses without `--yes`; `outreach sent` records a message the user sent.
- QA: a LinkedIn draft is never scheduled or sent by the system.

## How to get to it (user POV)

The email itself; chat: "draft outreach for my top 3", "send", "sent X".

## Driving it with verify

```bash
V=.claude/skills/verify-careeros/scripts/verify
$V new
EV=$($V path)
$V seed job out-1
$V co action add "verify digest task" --type other --needs phone
$V expect 0 "verify digest task" -- notify digest --dry-run --html $EV/digest.html
cat > $EV/root/data/jobs/out-1/outreach.json <<'J'
{"drafts":[{"contact":"Sam Lee","channel":"linkedin","linkedin_note":"Hi Sam","send_after":"2027-01-05T09:00:00Z"},
           {"contact":"Ana Roe","to":"ana@example.test","subject":"Backend role","body":"Hi Ana"}]}
J
$V expect 0 "LinkedIn draft scheduled" -- py -m careeros.qa data/jobs/out-1
$V expect 1 "Re-run with --yes to send" -- outreach send out-1 --contact "Ana Roe"
$V expect 0 "marked 1 draft(s) sent" -- outreach sent out-1 --contact "Sam Lee"
python3 -c 'import json,sys; d={x["contact"]:x for x in json.load(open(sys.argv[1]))["drafts"]}; assert d["Sam Lee"]["sent_by"]=="candidate" and not d["Ana Roe"].get("sent"), d' $EV/root/data/jobs/out-1/outreach.json
grep -q "verify digest task" $EV/digest.html
$V clean
```

Proof: PASS lines, `$EV/digest.html`, the draft marked sent by the candidate only.

## Gotchas

- Sending mail (`outreach send --yes`, `notify test`) is refused by the script: not proven.
- `/draft-outreach` and `/find-contacts` are agent steps: not proven.
