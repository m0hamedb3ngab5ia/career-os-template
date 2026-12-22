"""Rejection notes (user 2026-12-12): what, if anything, a rejection teaches. inbox-sync records one
`rejection.json` per rejected job with a class and the email's own words; `report` turns them into the few signals
that are real at this volume: fast rejections (knockout answer or résumé screen), repeat companies, classes."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any

from careeros.store import Store

CLASSES = {
    "no_signal": "templated email, nothing to learn (most rejections)",
    "filled_or_closed": "role filled, paused or closed",
    "fit_gap": "the email or posting names a gap (years, skill, degree, location, sponsorship)",
    "knockout": "rejected within ~2 days: a form answer or the résumé screen cut it",
    "after_interview": "rejected after a screen or interview: review the prep notes",
    "company_pattern": "this company keeps saying no: cool down or change approach",
}
FAST_DAYS = 2
_STAGES = ("applied", "screening", "interview", "offer")


def _at(v: str) -> datetime:
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def facts(store: Store, job_id: str) -> dict[str, Any]:
    """Days from applied to rejected and the furthest stage reached, from status.json history."""
    hist = (store._read(job_id, "status.json") or {}).get("history") or []
    applied = next((h["at"] for h in hist if h.get("status") == "applied"), None)
    rejected = next((h["at"] for h in reversed(hist) if h.get("status") == "rejected"), None)
    stage = max((h["status"] for h in hist if h.get("status") in _STAGES), key=_STAGES.index, default="applied")
    days = (_at(rejected) - _at(applied)).days if applied and rejected else None
    p = store.load_posting(job_id)
    score = store._read(job_id, "score.json") or {}
    return {"job_id": job_id, "company": p.company, "title": p.title, "stage": stage, "days_to_reject": days,
            "tier": score.get("tier"), "fit": score.get("fit")}


def record(store: Store, job_id: str, *, cls: str, evidence: str, lesson: str | None = None) -> dict[str, Any]:
    if cls not in CLASSES:
        raise ValueError(f"class must be one of {', '.join(CLASSES)}, got {cls!r}")
    if not (evidence or "").strip():
        raise ValueError("evidence is required: quote the email's own words")
    rec = {**facts(store, job_id), "cls": cls, "evidence": (evidence or "")[:300], "lesson": lesson}
    store._write(job_id, "rejection.json", rec)
    store.append_log(job_id, f"rejection noted: {cls}" + (f"; lesson: {lesson}" if lesson else ""), component="rejections")
    return rec


def report(store: Store) -> dict[str, Any]:
    rows = []
    for st in sorted(store.jobs_dir.glob("*/status.json")):
        jid = st.parent.name
        if (store._read(jid, "status.json") or {}).get("status") != "rejected":
            continue
        rows.append(store._read(jid, "rejection.json") or {**facts(store, jid), "cls": None})
    companies = Counter(r["company"] for r in rows)
    return {
        "total": len(rows),
        "by_class": dict(Counter(r["cls"] for r in rows if r["cls"])),
        "unreviewed": [r["job_id"] for r in rows if not r["cls"]],
        "fast": [r["job_id"] for r in rows if r["days_to_reject"] is not None and r["days_to_reject"] <= FAST_DAYS],
        "repeat_companies": {c: n for c, n in companies.items() if n > 1},
        "lessons": [{"job_id": r["job_id"], "company": r["company"], "lesson": r["lesson"]} for r in rows if r.get("lesson")],
        "rows": rows,
    }
