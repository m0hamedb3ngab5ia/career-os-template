# Apply fill

`careeros apply fill <id>` (or `Fill application` on a job page) opens the ATS form in the apply browser, fills it, never submits.

## Sub-features

- `fill-plan` see `apply-guards.md` (offline with `--schema-json`).
- `fill-open` the browser staging: not drivable here.

## How to get to it (user POV)

Chat after `apply plan`, or the job page.

## Driving it with verify

Not drivable: it attaches to whatever answers `paths.apply_cdp` (default 127.0.0.1:9223, the user's real, signed-in apply browser, whatever `HOME` or `CAREEROS_ROOT` say) and opens a live ATS page. The script refuses it. Prove fill changes with `tests/` (fake browser) and say the live path is not proven.

## Gotchas

- Never work around the refusal, and never click `Fill application` in the UI of a sandbox.
