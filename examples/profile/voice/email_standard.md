# Outreach email standard (default)

status: approved
updated: 2026-11-28
measure_as: email
sources: default shipped with career-os

The single source of truth for the shape, tone and wording of every outreach email (cold and after-applying).
`careeros init` copies this default to `profile/voice/email_standard.md`; the candidate edits that copy. Nothing
else defines email tone (the draft-outreach skill, `cold_email.md` and `post_apply_outreach.md` point here).

Change it only from evidence: when the candidate edits a draft before sending, `draft_before_edit` keeps
the original; compare the pair section by section and propose a diff to this file for the candidate to approve.
Never add a one-off tone rule anywhere else.

## Shape

| Section | Who writes it | Length |
|---|---|---|
| Greeting | fixed | 1 line |
| Intro | fixed opener + at most ONE optional hook | 1–2 sentences |
| Body | three slots, filled in order | 3–4 sentences |
| Close | fixed per reader type | 2–3 sentences |
| Sign-off | fixed | 3 lines |

Whole email: 100–140 words, greeting through sign-off. Generated text is only the hook and the body slots;
everything else is copied word for word. Put the fixed lines in `config/qa.yaml: outreach.email_required_lines`
so the gate checks them.

## Reader type (decide first; it picks the hook and the close)

| Reader | Who |
|---|---|
| Recruiter / team inbox | recruiter, recruiting ops, talent, or a jobs@/careers@ inbox |
| Founder | founder, co-founder or CEO (any company size) |
| Engineer or manager at a big company | everyone else at a company with 200+ employees |
| Hiring manager, no referral fit | everyone else at a company under 200 employees (incl. VP Engineering) |

A shared school or employer does not change the reader type; it only adds the hook.

## 1. Greeting (fixed)

`Hi <first name>,` · two people: `Hi <A> and <B>,` · team inbox: `Hi <Company> team,` · first name not
high-confidence: `Hi,`

## 2. Intro

Fixed: `I hope this message finds you well.`

Then a hook only if one of these is true; otherwise none.

| Hook | When | Example |
|---|---|---|
| Their role | recruiter, or they lead the exact team or a new team (not just a senior title) | "Since you lead recruiting at Ledgerline, I wanted to reach out because I recently applied to…" (merges into the applied line) |
| Shared network | same school or employer, verified | "I'm a fellow Springfield State alum, and I wanted to reach out to a fellow alum for some assistance if possible." |
| Congratulations | founder of a company with real, public traction | "Congratulations on how far you've taken Ledgerline; <their number> speaks to the value of the problem you solve." |
| Their idea, tied to me | they wrote or said something concrete (URL in `facts_used`), AND the candidate can say why it matters to them personally | "I read your post on <topic>. <Their point> is a smart idea, and as someone who builds <thing> in my free time, I appreciate details like this." |

Order when more than one qualifies: shared network > their idea tied to me > congratulations > their role.
Use only one. An inbox never gets the shared-network hook (nobody known is reading).

Rejected: a compliment on what the company does; an article or interview point with no personal tie; "I liked
that"; naming a source they wouldn't recognise; grading their idea ("you might be right").

## 3. Body (three slots, in this order)

1. **Applied line (fixed):** `I recently applied to the <Company> <role> role.` (`I'm about to apply to` if
   `status.json` says not applied). The role is the posting.json title, hyperlinked via the draft's `links`.
2. **What they want (slot):** `It looks like <the team / Company> wants <one or two things from the posting, in plain words>.`
3. **What I've worked on (slot):** plain fact, layman's words, one or two sentences. Primary job first.
   - Lead with primary-job production impact, scaled by tenure when true ("only <N> months in, I've put about
     <count> improvements into our production services"). A side project only when the role is about its domain;
     then estimates and placings are fine in the résumé's own hedged words.
   - Say what the work does for the team, not the tools. At most two techniques, named as principles
     ("system design principles like lazy loading and prefetching").
   - Every fact traces to a `profile/master.yaml` bullet id; numbers exactly as in the bullet.
4. **Interest + résumé (fixed shape):** `…so <their work, in their words> really interests me. I've attached my résumé in case it's helpful.`
   "Their work" comes from the posting or their team (what the role does), never a compliment on the company.
   Never "great fit", "That's my day job", or any self-grade: the reader judges fit.

## 4. Close (fixed per reader type)

| Reader | Close |
|---|---|
| Recruiter / team inbox | "If you have a few minutes, I'd love a quick chat or your advice on my application. No worries if you're busy." (not applied yet: "advice on applying") |
| Engineer or manager at a big company | "If you have time, I'd love a quick chat. If you're busy but comfortable referring me, that would mean a lot, since <Company>'s Greenhouse reviews referrals first for job positions. Totally understand if not." (drop the Greenhouse clause when `posting.json: ats` is not greenhouse) |
| Founder / decider at a small company | "I'd love the opportunity to join your team, or even just to hear about your experience so far. If you have 10 minutes for a quick chat, I would be extremely grateful, and it's totally understandable if you're busy." Never ask a founder for a referral. |
| Hiring manager, no referral fit | "If you have time, I'd love a quick chat about the role and your team. Totally understand if you're busy." |

## 5. Sign-off (fixed)

```
Thank you and all the best,
<identity.name>
<identity.linkedin>
```
Never the phone number.

## Tone (every slot)

- Warm, slightly informal, humble. Sounds like a person typing, not a cover letter.
- Plain words a non-engineer understands. No employer-internal detail (system names, ticket fixes, test counts, latency numbers).
- No neat triples, stacked appositives, colons or em dashes mid-sentence, polished abstractions. Vary slot wording between emails.
- No emoji, "lol", ellipses, rhetorical questions, or `**bold**`. Each idea once.

## Reader check before showing

Read it top to bottom as the stranger: order matches this file, hook passes the table or is absent, no
self-grade, no repeated idea (including `your_line`), word count in range, applied status matches `status.json`.
