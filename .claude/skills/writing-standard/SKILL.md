---
name: writing-standard
description: Build or update the candidate's writing standard for one genre (application answers, cover letters, LinkedIn notes/messages, follow-ups, outreach email) from their own feedback and draft-vs-final edits, the way profile/voice/email_standard.md was built. The candidate approves every change. Runs on its own from the writing skills (answer-question, write-cover-letter, draft-outreach) when a genre has no approved standard or has new edits; also when the candidate corrects any drafted text.
---

# writing-standard

A standard is one file per genre that says exactly how the candidate writes that kind of text: shape, fixed lines,
slots, approved and rejected examples, tone, a reader check. It is the only place tone rules for that genre live.
Drafts that follow it should need no edits. `$ARGUMENTS` = `build|update <genre>` (default: `update` for every genre
with an approved standard, `build` for the rest).

## Genres and files

| Genre | Standard | Drafted by | Measure as (`voice-measure`) |
|---|---|---|---|
| `email` | `profile/voice/email_standard.md` | draft-outreach (cold email) | `email` |
| `followup` | `profile/voice/followup_standard.md` | draft-outreach (`followup_7d`/`followup_14d`) | `email` |
| `linkedin` | `profile/voice/linkedin_standard.md` | draft-outreach (note, message) | `email` |
| `answers` | `profile/voice/answers_standard.md` | answer-question | from the standard's `measure_as:` line |
| `cover_letter` | `profile/voice/cover_letter_standard.md` | write-cover-letter | from the standard's `measure_as:` line |

Every standard starts with a header block:
```
status: proposed | approved
updated: YYYY-MM-DD
measure_as: email            # voice-measure genre whose numbers this text must match
sources: <counts: feedback items, edit pairs, samples>
```
then the genre's filled variables table from `.claude/skills/_shared/writing_algorithm.md` (audience, reader's
time, purpose, ask, length, channel, register, evidence, fixed parts) and its algorithm, adapted to the evidence.
The shared file holds what every genre has in common (introduce with a thesis, one idea per paragraph, evidence
then so-what, return to the thesis); a standard only adds or narrows, never drops the thesis-first rule.

## When it runs (nobody has to remember it)

- **Before drafting:** each writing skill reads its genre's standard. Missing, or `status: proposed` with nothing
  approved yet → that skill runs `build <genre>` first (proposal + Action Item), then drafts from the rules it
  used before (its own skill text, `style_guide.md`) plus the shared algorithm. Never draft from a proposal:
  only `status: approved` text reaches an employer. A standard with no header block (an `email_standard.md`
  made before this skill) counts as approved; add the header on its next update.
  A shipped default (`sources: default ...`) counts as approved until the candidate has feedback or an edit
  pair for that genre; then run `build <genre>` to replace it with their own.
- **New edits:** a writing skill that finds an edit pair (below) dated after the standard's `updated:` runs
  `update <genre>` before drafting.
- **The candidate corrects drafted text in chat** ("too formal", "I wouldn't say that", a rewritten version):
  save the pair (step 1) and run `update <genre>` in the same turn.

## 1. Evidence (gather, never invent)

1. **Edit pairs** (strongest): Claude's draft vs what the candidate sent, submitted or approved.
   - outreach: `data/jobs/*/outreach.json` drafts with `draft_before_edit` (before, the email body as first
     drafted) and `email.body` once `sent` or `candidate_edited` (after). LinkedIn notes and follow-ups have no
     before field: use chat corrections.
   - answers: `data/jobs/*/answers.json` entry (before) vs the `fill_plan.json` row for the same question with
     `source: "user"` (after).
   - cover letters: `cover_letter.md` history in `JOB/log.md`, or text the candidate pasted back.
   - chat corrections: save each as `profile/voice/edits/<YYYY-MM-DD>-<genre>-<slug>.md` with `## Before` and
     `## After` verbatim.
2. **Feedback in the candidate's own words:** chat corrections in this repo's Claude Code transcripts
   (`~/.claude/projects/<repo path with / as ->/*.jsonl`, user messages only; never print whole lines),
   `.agent/LESSONS.md`, `.agent/DECISIONS.md`. Quote verbatim with date and source.
3. **Samples** the candidate wrote alone: `profile/voice/samples/`, and `voice-measure --status` genres.
4. **Rules already written down** for the genre: the drafting skill, `profile/voice/style_guide.md`,
   `config/qa.yaml`, `followups/*.md`. Note every contradiction.

Delegate the transcript search to a Sonnet subagent when there are many transcripts; it writes findings to a
scratch file and reports counts.

## 2. Write or update the standard

`build`: write the whole file in the same shape as `email_standard.md`:
1. Shape table (sections, who writes each: fixed / slot / generated, length) and total length.
2. One section per part: fixed text copied word for word, or the slot's rule plus 1-3 approved examples taken
   verbatim from edit pairs or samples.
3. Rejected patterns: what the candidate deleted or rewrote, each with its source.
4. Tone rules that apply to every slot, only those the evidence shows.
5. Reader check: what to verify before showing a draft (order, banned self-grades, length, voice-measure).
6. Decisions: dated, each from the candidate.

`update`: propose a diff only for patterns seen in 2+ pairs or stated once by the candidate as a rule; a one-off
stays in its edit file. Never change a fixed line or a decision without the candidate's yes.

Evidence decides `measure_as:`: the genre whose samples the edit pairs move toward (a candidate who keeps
shortening sentences writes in their `email` numbers, whatever the old samples say).

## 3. Approval

Show the candidate the new file or the diff, with one line per rule saying which evidence it came from, and
every contradiction with older rules as a numbered question. Write `status: approved` and `updated:` only on
their yes; until then leave `status: proposed` and add `careeros action add "approve <genre> writing standard"`.

## 4. Retire the old rules (same change as the approval)

Once a genre's standard is approved, it is the only source: delete or replace the tone, shape and wording rules
for that genre in the drafting skill, `style_guide.md` and other docs with one line pointing at the standard.
Keep hard gates (word limits enforced in `config/qa.yaml`, banned phrases, fabrication rules); point them at the
standard as their reason. Skill text is code: change it in the template first. Personal standards and edit
files stay in the private `profile/voice/`.

## 5. Every draft afterwards

The drafting skill copies fixed lines, fills slots, then:
1. Write the draft text (body only, no frontmatter) to a scratch file, then
   `voice-measure --check <measure_as> <that file>` when the tool exists (`command -v voice-measure` or
   `~/.claude/bin/voice-measure`); fix each drift line and re-check once. Without the tool, compare sentence
   length and contractions with the standard's tone rules by hand.
2. Runs the standard's reader check.

## RESULT

`RESULT: {"skill":"writing-standard","genre":"answers","mode":"build","status":"proposed","pairs":4,"feedback":7,"contradictions":2}`
