# Today

The landing page: what needs the user now, the season note and the weekly aim.

## Sub-features

- `today-needs` task cards with `Dismiss` (`Nothing needs you` when empty).
- `today-summary` applications in progress, new matches, `All jobs`.

## How to get to it (user POV)

Open `/` or sidebar `Today`.

## Driving it with drive.py

```bash
V=.claude/skills/verify-careeros/scripts/verify
$V new
EV=$($V path)
$V co action add "verify task" --type other --needs anytime
$V ui start
cat > $EV/today.py <<'X'
import os
from drive import session
with session(os.environ["EV"]) as (page, step):
    step("today", lambda: page.goto("/"), "text=Verify task")
    step("dismiss", lambda: page.get_by_role("button", name="Dismiss: A job").click(), "text=Nothing needs you", click=True)
X
CAREEROS_VENV=${CAREEROS_VENV:-$(dirname $(git rev-parse --path-format=absolute --git-common-dir))/.venv}
EV=$EV PYTHONPATH=.claude/skills/verify-careeros $CAREEROS_VENV/bin/python $EV/today.py
$V expect 0 "no open action items" -- action list
$V clean
```

Proof: `$EV/*-dismiss.png`, `steps.jsonl`, and the PASS line: the click closed the item on disk.

## Gotchas

- The dismiss button of an item with no job is labelled `Dismiss: A job`.
- `drive.py` screenshots only after the expected text appears: a timeout leaves no picture of the failure.
