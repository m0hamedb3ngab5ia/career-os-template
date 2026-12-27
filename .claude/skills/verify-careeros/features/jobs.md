# Jobs

Every tracked posting in tabs: Recommended, In progress, Applied, Not scored.

## Sub-features

- `jobs-tabs` an unscored posting is under `Not scored`; empty tabs say `No jobs here yet`.
- `jobs-select` checkbox `Select <company>` shows `1 selected` (URL `?sel=`); nothing is stored.

## How to get to it (user POV)

Sidebar `Jobs`.

## Driving it with drive.py

```bash
V=.claude/skills/verify-careeros/scripts/verify
$V new
EV=$($V path)
$V seed job ui-1
$V ui start
cat > $EV/jobs.py <<'X'
import os
from drive import session
with session(os.environ["EV"]) as (page, step):
    step("not scored", lambda: page.goto("/jobs?tab=notscored"), 'role=checkbox[name="Select Ledgerline"]')
    step("tick", lambda: page.get_by_role("checkbox", name="Select Ledgerline").click(), "text=1 selected", click=True)
X
CAREEROS_VENV=${CAREEROS_VENV:-$(dirname $(git rev-parse --path-format=absolute --git-common-dir))/.venv}
EV=$EV PYTHONPATH=.claude/skills/verify-careeros $CAREEROS_VENV/bin/python $EV/jobs.py
$V clean
```

Proof: `$EV/*-tick.png` and `steps.jsonl`.

## Gotchas

- Click the checkbox and wait for `1 selected`; Playwright's `.check()` can fail on this controlled checkbox.
- `--reindex` is passed by `verify ui start`, so seeded jobs show.
