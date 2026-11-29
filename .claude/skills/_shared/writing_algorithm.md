# Writing algorithm (every text the candidate sends as themselves)

Read before drafting any answer, cover letter, email, LinkedIn note or follow-up. It holds what every genre shares.
The candidate's genre standard (`profile/voice/<genre>_standard.md`, built by the `writing-standard` skill) holds
what is theirs: fixed lines, approved wording, tone numbers. Where they disagree, an approved standard wins
(a `proposed` one is not used yet).

## 1. Fill the variables first (write them down before the first sentence)

The same human writer changes only these between genres. Decide each one; the structure follows from them.

| Variable | Question to answer | Example values |
|---|---|---|
| Audience | Who reads it, what do they already know, why would they care? | recruiter skimming 200 forms; engineer who never heard of me; founder |
| Reader's time | How long will they look at it? | 10 s (LinkedIn note), 30 s (email, letter), 20 s per answer |
| Purpose | What should they think or do after reading? | believe I can do X; reply; refer me; move me to interview |
| The question | The literal question or need this text answers | the form question verbatim; "why should I talk to this person?" |
| Thesis | My one-sentence answer to it | "Not at GPU scale, but I run Kubernetes in production at a bank." |
| Ask | The one action I request, if any | none (form answer); a quick chat; a referral; an interview |
| Length / limit | Hard limit and target | char limit from the form; 100-140 words; 300 chars |
| Channel / format | Where it lands and what that forbids | plain-text form field (no markdown); PDF letter; email body; LinkedIn |
| Register | Formal or conversational, measured how | standard `measure_as:` (`voice-measure` genre) |
| Evidence | How many proofs, from which bullet ids | 1 bullet for a short answer; 1-2 per letter qualification |
| Fixed parts | What is copied word for word | greeting, opener, close, sign-off from the standard |

If a variable has no answer, find it (posting, contacts.json, the form) before writing, never guess.

## 2. Universal structure (from university writing centers)

- **Introduce before you argue.** The first sentence orients the reader: it answers the question or states the
  thesis, specifically, so the reader can predict the rest. Never jump straight into a story or a detail with no
  claim above it. Never restate the prompt or open with filler. (UNC Writing Center, Introductions and Thesis
  Statements: writingcenter.unc.edu/tips-and-tools/introductions/ , /thesis-statements/)
- **One idea per paragraph, led by a topic sentence**, then evidence, then what the evidence shows, then a link
  back to the thesis or the next point (UNC "Paragraphs": topic sentence, elaboration, example, explanation,
  link; the MEAL/PEEL pattern). No example is left unexplained.
- **Specific, narrow claims** beat broad ones: a broad claim needs more proof than the space allows (Purdue OWL,
  Developing Strong Thesis Statements).
- **Conclude by returning to the thesis** with its "so what" for this reader, never a new idea, never "In conclusion".
- **Transitions** carry the reader between ideas; each sentence starts from something the reader already has.
- **Audience first:** frame the opening the way the reader framed the question.

## 3. Genre algorithms (the universal shape, sized by the variables)

**Application answer** (form field; 20 s; limit from the form, else 50-150 words; no ask)
1. Thesis, one sentence: the direct answer to the literal question (yes/no questions start with the yes or no and
   its qualifier). It introduces what follows.
2. Evidence, 1-3 sentences: one bullet as situation, what I did, result (numbers exactly as in the bullet).
3. So what, one sentence: why that matters for this role, linking back to the thesis. Very short limits may merge
   2 and 3; the thesis never goes.

**Cover letter** (PDF/text; 30 s; length from `config/qa.yaml`; ask = interview)
1. Greeting (standard).
2. Introduction, 1-2 sentences: who I am, the role, and a thesis naming the 1-2 qualifications the body proves
   (Purdue OWL cover-letter introductions).
3. Body: one paragraph per qualification: topic sentence (the qualification), evidence (bullet ids), what it
   means for this team, link to the posting's need.
4. Close: return to the thesis as fit for this company, the ask, thanks; sign-off (standard).

**Outreach email** (inbox; 30 s; 100-140 words; ask = chat or referral): `profile/voice/email_standard.md`. Its
intro is the orientation, the "what they want" line is the thesis, "what I've worked on" is the evidence, the
interest line is the link, the close is the ask.

**Follow-up** (inbox; 10 s; 40-70 words; same ask, softer): one sentence placing the earlier email (orientation),
one new reason or fact (evidence), the ask again with an out.

**LinkedIn note** (300 chars; 10 s; ask = connect): who I am and why them in one sentence (thesis), one proof,
the ask. LinkedIn message: the email shape at half length.

## 4. Draft, then check

1. Outline: write the thesis sentence first, then one line per later sentence naming its job (evidence, so what,
   ask). Only then write the prose.
2. Reader check, as the stranger in the Audience row: does sentence 1 tell me what this is and answer my
   question? Does every later sentence support it? Is there a jump with no introduction?
3. Voice: write the text alone to a scratch file and run `voice-measure --check <measure_as> <file>` when the tool
   exists; fix each drift line and re-check once.
4. Length, format and hard gates (`config/qa.yaml`).
