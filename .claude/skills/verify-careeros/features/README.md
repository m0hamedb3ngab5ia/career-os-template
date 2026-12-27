# career-os verification map

Maintained source for verifying user-facing behaviour: read the feature file, run its blocks as written from the repo root (`V` as in `../SKILL.md`; each file starts its own sandbox). Change a feature → update its file in the same PR. Each `verify expect` line that fails is either a product regression (report it) or a stale recipe (fix the file).

## Features

- [Find and score](./find-and-score.md) add postings, hard filters, scoring queue.
- [Résumé and QA gate](./qa-gate.md) bullet shortlist, the deterministic half of `qa-review`.
- [Prepare and submit](./apply-guards.md) fill plan, and every refusal between a job and a submit click.
- [Tracking](./tracking.md) job status, tracker workbook, locks, action items.
- [Digest and outreach](./digest-outreach.md) the email digest text and the draft-only send rules.
- [Today](./today.md) web to-do list.
- [Jobs](./jobs.md) web table and selection.
- [Apply fill](./apply-fill.md) stages a form in the user's apply browser: not drivable.

## Skip reporting

A skipped LLM or network step is "not proven", never "verified through another path". Record feature and command with each artifact.
