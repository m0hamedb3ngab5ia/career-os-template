"""Close (never delete) open Action Items that no longer apply, with a note why. `careeros action prune`, and the
daily tick. Rules are conservative: an item without a job link is only ever closed as an exact duplicate; salary,
scam, assessments (a future due date, or the word in the text) and anything on an interview/offer job stay open."""
from __future__ import annotations

import re
from datetime import date
from typing import Any

from careeros.config import Settings
from careeros.store import Store
from careeros.tracker import Tracker

OVER = {"applied", "screening", "rejected", "skipped", "withdrawn", "ghosted"}   # the stage the item was about is over
GONE = {"rejected", "withdrawn", "ghosted"}                                      # the employer path is dead
REPLIED = {"screening", "interview", "offer"}                                    # they answered: a nudge is moot
LIVE = {"interview", "offer"}                                                    # never auto-close items on these
STAGE_TYPES = {"review", "qa_fail", "question", "bottleneck", "other", "captcha", "bot_detection", "injection_suspected"}
OUTREACH_TYPES = {"follow_up", "referral", "referral_ready", "send_linkedin", "send_email"}
_LIVE_WORDS = re.compile(r"assess|interview|offer|coding challenge|take-?home|outreach", re.I)


def _due(v: Any) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def _rule(it: dict[str, Any], status: str | None, today: date) -> tuple[str, str] | None:
    ty, job = str(it.get("Type") or ""), str(it.get("JobID") or "")
    if not job or ty == "salary" or status in LIVE or not status:
        return None
    due = _due(it.get("Due"))
    if (due and due >= today) or _LIVE_WORDS.search(str(it.get("What to do") or "")):
        return None
    if ty in STAGE_TYPES and status in OVER:
        return "stage_over", f"job is {status}"
    if ty in OUTREACH_TYPES and status in GONE:
        return "stage_over", f"job is {status}"
    if ty == "follow_up" and status in REPLIED:
        return "stage_over", f"job has a reply ({status})"
    return None


def plan(settings: Settings, today: date | None = None) -> list[dict[str, Any]]:
    today = today or date.today()
    store, items = Store(settings), Tracker(settings=settings).list_action_items(open_only=True)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for it in items:
        groups.setdefault((it.get("Type"), it.get("JobID") or "", str(it.get("What to do") or "").strip()), []).append(it)
    for g in groups.values():
        for it in sorted(g, key=lambda i: str(i.get("Created") or ""))[:-1]:   # keep the newest
            out.append({"id": str(it["ID"]), "type": it.get("Type"), "rule": "duplicate", "why": "same item added again"})
            seen.add(str(it["ID"]))
    for it in items:
        if str(it["ID"]) in seen:
            continue
        job = str(it.get("JobID") or "")
        r = _rule(it, store.get_status(job) if job else None, today)
        if r:
            out.append({"id": str(it["ID"]), "type": it.get("Type"), "rule": r[0], "why": r[1]})
    return out


def prune_actions(settings: Settings, today: date | None = None, dry_run: bool = False) -> dict[str, Any]:
    found = plan(settings, today)
    by_rule: dict[str, int] = {}
    for f in found:
        by_rule[f["rule"]] = by_rule.get(f["rule"], 0) + 1
    if not dry_run:
        tr = Tracker(settings=settings)
        for f in found:
            tr.mark_action_done(f["id"], note=f"Auto-closed by prune: {f['why']}.")
    return {"dry_run": dry_run, "closed": len(found), "by_rule": by_rule,
            "by_type": {t: sum(1 for f in found if f["type"] == t) for t in sorted({f["type"] for f in found})},
            "items": found}
