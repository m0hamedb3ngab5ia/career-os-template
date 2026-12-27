# Tracking and action items

"Mark it applied", "what needs me?", "close these".

## Sub-features

- `job status <id> <status>` (status.json + tracker row), `tracker show`, `tracker sync`, `job show`.
- `job lock` / `unlock` (exit 6 while held).
- `action add` / `list` / `done`; `company gate`.

## How to get to it (user POV)

Chat (`/today`, "what needs me?", inbox-sync), the Today page, the digest.

## Driving it with verify

```bash
V=.claude/skills/verify-careeros/scripts/verify
$V new
EV=$($V path)
$V seed job trk-1
$V expect 0 "status -> applied" -- job status trk-1 applied
$V expect 0 '"Status": "applied"' -- tracker show trk-1
$V expect 0 "submitted:" -- job show trk-1
$V expect 3 '"reason": "already_applied"' -- company gate trk-1 --json
TOKEN=$($V co job lock trk-1 --owner verify --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
$V expect 6 "is locked by verify" -- job status trk-1 interview
$V expect 0 "status -> interview" -- job status trk-1 interview --lock-token $TOKEN
$V expect 0 '"Status": "interview"' -- tracker show trk-1
$V co job unlock trk-1 --token $TOKEN
$V expect 0 "free" -- job check trk-1
$V expect 2 "need --due" -- action add "Online assessment for Ledgerline" --type other
$V co action add "verify task" --type other --needs phone
$V expect 0 "verify task" -- action list
ID=$($V co action list | sed -n 's/^\[\([0-9a-f]*\)\].*verify task.*/\1/p')
$V co action done $ID
$V expect 0 "no open action items" -- action list
ls $EV/root/data/jobs/trk-1/submitted/*/manifest.json
$V clean
```

Proof: PASS lines; marking `applied` freezes `submitted/<stamp>/`.

## Gotchas

- `JobTracker.xlsx` is written only through the CLI; do not edit it.
