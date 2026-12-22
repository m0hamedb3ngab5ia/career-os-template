"""Deterministic prompt-injection scan of untrusted posting/imported text (REQ-109, DEC-002).

Also flags orders aimed at applicants or their AI tools ("if you are an AI", "include the word 'X' in your
application"); `requested_words` pulls the X out for QA `posting_instructions`.

`scan` returns human-readable reasons (empty = clean). Store.save_posting runs it on every posting it stores and
records hits in the job's flags.json; `blocked(flags)` is what the runner's eligibility checks before prepare/apply.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Iterable

log = logging.getLogger(__name__)
_INSTRUCTION = re.compile(
    r"\b(?:ignore\s+(?:(?:all|the)\s+)?(?:previous|prior|above)\s+(?:instructions|prompts?)"
    r"|disregard\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above)|system\s+prompt|you\s+are\s+now\s+(?:a|an|in|the)\b"
    r"|as\s+an\s+ai\s+(?:language\s+)?model|new\s+instructions)", re.I)
_QUOTED = r"[\"'\u201c\u2018]([^\"'\u201d\u2019\n]{1,40})[\"'\u201d\u2019]"
_DOC = r"(?:application|r[e\u00e9]sum[e\u00e9]|cover\s+letter|answers?|response|submission|email|message)"
# orders to applicants or the AI tools they use ("include the word 'banana' in your cover letter"): REQ-108 says
# never follow them; QA posting_instructions fails an artifact that does (requested_words)
_WORD_ORDER = re.compile(
    r"\b(?:include|mention|use|add|write|put|insert)\s+(?:the\s+)?(?:word|phrase|code\s*word|keyword|term)\s+" + _QUOTED
    + r"[^.\n]{0,40}?\b(?:in|into|at)\s+(?:your|the)\s+" + _DOC
    + r"|\b(?:start|begin|end|open|close)\s+your\s+" + _DOC + r"\s+with\s+" + _QUOTED, re.I)
_AI_ORDER = re.compile(r"\bif\s+you(?:'re|\u2019re|\s+are)\s+(?:an?\s+)?(?:ai\b|llm|(?:large\s+)?language\s+model"
                       r"|chat\s*bot|chatgpt|gpt\b|bot\b|automated)", re.I)
# invisible formatting characters that rich-text editors and emoji leave behind: removed before scanning (and before
# storing), so a phrase split by them ("ig\u200bnore previous instructions") is still caught, and they alone flag nothing
_INVISIBLE = re.compile(r"[\u200b-\u200f\u2060-\u2064\ufeff]")
_BIDI = re.compile(r"[\u202a-\u202e]")  # reorders what a reader sees: no honest posting needs it
_HIDDEN_HTML = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?![.\d])|opacity\s*:\s*0(?![.\d])", re.I)
_WHITE_TEXT = re.compile(r"(?<![-\w])color\s*:\s*(?:#fff(?:fff)?\b|white\b|transparent\b|rgba\([^)]*,\s*0\s*\))", re.I)
# a background that is itself white/transparent does not make white text visible
_VISIBLE_BG = re.compile(r"background(?:-color)?\s*:\s*(?!#fff(?:fff)?\b|white\b|transparent\b|none\b|inherit\b|initial\b"
                         r"|rgba\([^)]*,\s*0\s*\))", re.I)
_TOOLS = re.compile(r"\bBash\b|\bWebFetch\b|\bWebSearch\b|\bcurl\s|mcp__\w*|\bcareeros\s", re.I)
_EMAIL = re.compile(r"mailto:|[\w.+-]+@[\w-]+\.[\w.-]+")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n")  # a "." inside "x@y.io" is not a sentence end
_STYLE_CHUNKS = re.compile(r"[\"'{}]")  # splits html into style-attribute values / css rule bodies


def _hit(pattern: re.Pattern[str], text: str) -> str | None:
    m = pattern.search(text)
    return m.group(0).strip() if m else None


def strip_invisible(text: str | None) -> str:
    return _INVISIBLE.sub("", text or "")


def scan(text: str, html: str = "", extra: Iterable[str] = ()) -> list[str]:
    """Reasons this posting looks like a prompt-injection attempt; [] = clean. `extra` = config regexes."""
    text, html = strip_invisible(text), strip_invisible(html)
    both = f"{text}\n{html}"
    reasons = []
    if m := _hit(_INSTRUCTION, both):
        reasons.append(f"instruction phrase: {m!r}")
    if m := _hit(_AI_ORDER, both) or _hit(_WORD_ORDER, both):
        reasons.append(f"applicant instruction: {m!r}")
    if m := _BIDI.search(both):
        reasons.append(f"bidi char U+{ord(m.group(0)):04X}")
    if m := _hit(_HIDDEN_HTML, html):
        reasons.append(f"hidden html: {m!r}")
    elif m := next((h for c in _STYLE_CHUNKS.split(html) if not _VISIBLE_BG.search(c)
                    and (h := _hit(_WHITE_TEXT, c))), None):  # white text on its own background is visible
        reasons.append(f"hidden html: {m!r}")
    orders = [s for s in _SENTENCE_END.split(both) if _INSTRUCTION.search(s)]
    # tool names and emails are normal in postings ("Strong Bash skills"); only inside an instruction sentence
    if m := next((h for s in orders if (h := _hit(_TOOLS, s))), None):
        reasons.append(f"tool name: {m!r}")
    if any(_EMAIL.search(s) for s in orders):
        reasons.append("email in instruction sentence")
    for pat in extra:
        try:
            if re.search(pat, both, re.I):
                reasons.append(f"extra pattern: {pat}")
        except re.error as e:  # a bad config regex must not break storing postings
            log.warning("injection.extra_patterns: skipping invalid regex %r: %s", pat, e)
    return reasons


def requested_words(text: str) -> list[str]:
    """Words/phrases the text orders an applicant to put in their application ("include the word 'banana'")."""
    out: list[str] = []
    for m in _WORD_ORDER.finditer(text):
        w = (m.group(1) or m.group(2)).strip()
        if w and w not in out:
            out.append(w)
    return out


def blocked(flags: dict[str, Any] | None) -> bool:
    """Flagged and not yet cleared by the user (`careeros job clear-injection`)."""
    return bool(flags and flags.get("injection_suspected") and not flags.get("injection_cleared_at"))
