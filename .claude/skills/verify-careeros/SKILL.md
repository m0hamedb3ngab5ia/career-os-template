---
name: verify-careeros
description: Drive and prove career-os behaviour the way its user does (`careeros` CLI as chat runs it, plus the Today/Jobs web UI) on a disposable fictional candidate. Use after any change to scoring, résumé/QA, apply/submit, tracking, action items, digest, outreach or the UI, to prove it in the real app and not only in tests.
---

# Verify career-os

Surface: mostly chat, which runs the `careeros` CLI and edits files; the web UI is a Today + Jobs dashboard. Read `features/README.md`, then the feature file you need. Run everything from the repo root of the checkout under test.

```bash
V=.claude/skills/verify-careeros/scripts/verify   # $V --help lists every subcommand
```

## Launch

`$V new` (or `$V new --filled`) builds a fresh sandbox outside the checkout: `careeros init` copies the fictional example there, and every command reads this checkout's `src/`, `templates/`, `examples/` (no copy of the code, so no stale proof). `--filled` swaps in a second fictional candidate so the apply readiness gate passes. UI: `$V ui start` / `$V ui stop` (port **8799**, never 8765, the user's own instance).

Needs a venv with `pip install -e ".[ui,test]"` (found: `$CAREEROS_VENV`, `.venv`, or the main checkout's `.venv`); UI driving also needs `playwright install chromium`.

Safety, built into the script: temporary `HOME`; HTTP to a dead proxy; `paths.apply_cdp` points nowhere (the default 127.0.0.1:9223 is the user's **real** apply browser, which `HOME` and `CAREEROS_ROOT` do not isolate); `claude` is a stub that logs to `$EV/claude-calls.log` and fails; `apply fill`, mail sends, `scout`, `tick`, `schedule` and similar are refused. Never run those around the script.

## Doctor

```bash
$V co doctor --quiet | tail -3   # fictional copy: example_data FAILs and exit 1 are expected; a traceback is not
$V ui start                      # prints /api/health ({"ok":true,...}); refuses if 8799 belongs to someone else
```

## Drive

- CLI: `$V co ARGS` (the CLI); assertions: `$V expect <exit> "<text>" -- <args>` (exit 1 and prints the output when either differs; prove your expectation can fail if you write a new one). Python in the sandbox: `$V py ...`.
- Seed data: `$V seed job ID`, `$V seed qa-job`, `$V seed staged ID` (see `--help`). Seeded files are scaffolding, not behaviour: never report them as proof.
- UI: Playwright through `drive.py` (video, trace, one screenshot per step, `steps.jsonl`); recipes in `features/today.md`, `features/jobs.md`.
- LLM skills (`/score-job`, `/tailor-resume`, `/qa-review`, `/prepare-job`, `/apply-job`, `/draft-outreach`) are **not proven** here. Report them as not proven; never stand in for them with a seeded file.

## Evidence

`EV=$($V path)` is the run's directory under `$TMPDIR/verify-careeros/`: `transcript.txt` (every command, output, exit code), `results.txt` (PASS/FAIL lines), `server.log`, screenshots, `video/`, `trace-*.zip`, `steps.jsonl`, `claude-calls.log` (only if something tried to call an agent). Every `new` is a new directory (and drops the old pointer first), so old output is never this run's proof. A recipe assertion must be something only its action causes: check it by running the recipe with the action removed. Check side effects on disk under `$EV/root/data/` before `clean`; copy what you need next to the transcript. Each run's "latest" pointer is per checkout; set `CAREEROS_VERIFY_EV=<dir>` to pin one.

## Cleanup

```bash
$V clean            # stops only the UI this run started, deletes the sandbox, keeps the evidence
ls $($V path)       # evidence still there
git status --short  # only your intended edits
```

## What this cannot prove

Anything an agent writes (scores, résumé text, letters, the qa-review rubric), PDFs without `tectonic`, form filling or a real submit click (needs a live ATS and a browser), Gmail/Keychain/launchd/ntfy, and scout against real boards.
