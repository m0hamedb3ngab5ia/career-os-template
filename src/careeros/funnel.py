"""Digest funnel (TODO gap 5): found -> scored -> prepared -> applied -> replied over a recent window, the biggest
jam (largest backlog, with its oldest age), results per source, and runs that stopped early or hit a cap.
Pure reads of `status.json` history, `posting.json` and run records; nothing is written."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from typing import Any

from careeros.config import Settings
from careeros.runs.store import RunStore
from careeros.store import Store

APPLIED = ("applied", "screening", "interview", "offer")
REPLIED = ("screening", "interview", "offer", "rejected")
PREPARED = ("prepared", "needs_review", "queued", *APPLIED)
CAPS = ("budget_reached", "daily_cap", "time_budget")   # clean stops that left work undone
OK_STOPS = ("completed",)   # paused/cancelled leave the queue unfinished: shown
STAGES = ("found", "scored", "prepared", "applied", "replied")
# backlog label by current status: what the jobs are waiting for
_WAIT = {"found": ("found", "unscored"), "scored": ("scored", "scored, not prepared"),
         "prepared": ("prepared", "prepared, not applied"), "needs_review": ("prepared", "prepared, not applied"), "queued": ("prepared", "prepared, not applied")}
FLAG_MIN = 5   # a source with this many jobs found in the window and 0 applied is flagged


def _dt(v: Any) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None
    except ValueError:
        return None
    return d.replace(tzinfo=timezone.utc) if d and d.tzinfo is None else d


def _first(hist: list[dict[str, Any]], pred) -> datetime | None:
    return next((t for e in hist if pred(e) and (t := _dt(e.get("at")))), None)


def _source(post: dict[str, Any]) -> str:
    raw = post.get("raw") or {}
    how = {"job_alert": "Alerts", "manual_add": "Manual"}.get(str(raw.get("source")))
    return how or str(raw.get("via") or post.get("ats") or "other").capitalize()


def _pct(k: int, n: int) -> int:
    return round(100 * k / n) if n else 0


def _jobs(s: Settings) -> list[dict[str, Any]]:
    store, out = Store(s), []
    for f in sorted(store.jobs_dir.glob("*/status.json")) if store.jobs_dir.exists() else []:
        if f.parent.name.startswith("_"):
            continue
        try:
            st = json.loads(f.read_text(encoding="utf-8"))
            post = json.loads((f.parent / "posting.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        hist = [e for e in st.get("history") or [] if isinstance(e, dict)]
        t = {"found": _first(hist, lambda e: e.get("status") == "found"),
             "scored": _first(hist, lambda e: e.get("status") == "scored"
                              or (e.get("status") == "skipped" and "score-job" in str(e.get("note") or ""))),
             "prepared": _first(hist, lambda e: e.get("status") in PREPARED),
             "applied": _first(hist, lambda e: e.get("status") in APPLIED)}
        t["replied"] = t["applied"] and _first(hist, lambda e: e.get("status") in REPLIED)
        for a, b in (("prepared", "applied"), ("scored", "prepared"), ("found", "scored")):   # a later stage implies the earlier
            t[a] = t[a] or t[b]
        out.append({"id": f.parent.name, "status": st.get("status"), "nodesc": bool((post.get("raw") or {}).get("needs_description")),
                    "source": _source(post), "t": t})
    return out


def compute(s: Settings, today: date, days: int = 7) -> dict[str, Any]:
    def recent(t: datetime | None) -> bool:
        return bool(t) and 0 <= (today - t.date()).days < days   # the last `days` days including today
    jobs = _jobs(s)
    cohort = [j for j in jobs if recent(j["t"]["found"])]   # jobs found in the window, and how far each got
    n_found = len(cohort)
    stages = [{"name": k, "n": (n := sum(bool(j["t"][k]) for j in cohort)), "pct": _pct(n, n_found)} for k in STAGES]
    # backlog = jobs sitting in a stage now; jam = the biggest one (ties: the oldest)
    wait: dict[str, list[int]] = {}
    for j in jobs:
        key = ("found", "found, no description (cannot be scored)") if j["status"] == "found" and j["nodesc"] \
            else _WAIT.get(str(j["status"]))
        if key:
            t0 = j["t"][key[0]]
            wait.setdefault(key[1], []).append((today - t0.date()).days if t0 else 0)
    backlogs = [{"label": k, "n": len(v), "oldest_days": max(v)} for k, v in wait.items()]
    jam = max(backlogs, key=lambda b: (b["n"], b["oldest_days"]), default=None)
    if jam:
        jam["text"] = f"{jam['n']} job{'s' if jam['n'] != 1 else ''} {jam['label']}, the oldest waiting {jam['oldest_days']} days"
    by: dict[str, dict[str, Any]] = {}
    for j in cohort:
        for k in ("found", "scored", "applied", "replied"):
            if j["t"][k]:
                r = by.setdefault(j["source"], {"source": j["source"], "found": 0, "scored": 0, "applied": 0, "replied": 0})
                r[k] += 1
    sources = sorted(by.values(), key=lambda r: (-r["found"], r["source"]))
    for r in sources:
        r["flag"] = r["found"] >= FLAG_MIN and r["applied"] == 0
    runs = []
    for r in RunStore(s).list_runs():
        d = _dt(r.get("started_at"))
        stop = str(r.get("stop_reason") or "")
        if recent(d) and stop and stop not in OK_STOPS and r.get("status") != "running" and not r.get("dry_run"):
            runs.append({"kind": r.get("kind"), "day": d.date().isoformat(), "stop": stop, "cap": stop in CAPS,
                         "why": str(r.get("detail") or stop.replace("_", " "))})
    runs.sort(key=lambda r: (r["day"], r["kind"]), reverse=True)
    return {"days": days, "stages": stages, "jam": jam, "sources": sources, "runs": runs}


def sections(f: dict[str, Any]) -> tuple[list[tuple[str, list[str]]], list[tuple[str, list[str]]]]:
    """(top, tail) of (heading, lines): top = biggest jam (only when something waits) + the path; tail = results per
    source + runs that stopped early."""
    path = " -> ".join(f"found {x['n']}" if x["name"] == "found" else f"{x['pct']}% {x['name']} ({x['n']})"
                       for x in f["stages"])
    src = [f"{r['source']}: {r['found']} found, {r['applied']} applied"
           + (" (many found, none applied)" if r["flag"] else "")
           + f" [found {r['found']} / scored {r['scored']} / applied {r['applied']} / replied {r['replied']}]"
           for r in f["sources"]]
    runs = [f"{r['day']} {r['kind']}: " + ("hit its cap" if r["cap"] else "stopped early") + f" ({r['why']})"
            for r in f["runs"]]
    top = [("Biggest jam", [f["jam"]["text"] + "."])] if f["jam"] else []
    return ([*top, (f"The path, last {f['days']} days (% of found, count in brackets)", [path])],
            [("Results per source", src or ["none found"]), ("Runs that stopped early or hit a cap", runs or ["none"])])
