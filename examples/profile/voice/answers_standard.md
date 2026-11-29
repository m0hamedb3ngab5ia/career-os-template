# Application answer standard (default)

status: approved
updated: 2026-11-28
measure_as: email
sources: default shipped with career-os (rebuilt by /writing-standard once the candidate has feedback or edits for this genre)

Free-text answers on application forms. Shape and variables come from `.claude/skills/_shared/writing_algorithm.md`
("Application answer"); this file holds the candidate's own choices.

## Variables
Audience: a recruiter or engineer reading many forms · Reader's time: ~20 s · Purpose: believe I can do what the
question asks about · Ask: none · Length: the form's limit, else 50-150 words · Channel: plain-text field, no
markdown · Register: conversational, short sentences (`measure_as: email`) · Evidence: one bullet id per answer.

## Shape
| Part | Length | Rule |
|---|---|---|
| Thesis | 1 sentence | the direct answer to the literal question; yes/no questions start with yes or no plus the qualifier |
| Evidence | 1-3 sentences | one bullet: situation, what I did, result (numbers exactly as in the bullet) |
| So what | 1 sentence | why it matters for this role, tying back to the thesis |

## Tone
Plain words a non-specialist understands; one idea per sentence; honest about gaps ("not at that scale, but ...");
no self-grades ("I'd be a great fit"); never restate the question.

## Reader check
Sentence 1 answers the question; nothing jumps in without the thesis above it; every number traces to a bullet.
