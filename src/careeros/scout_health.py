"""Scout source health (TODO gap 11): one JSONL line per scout run with each board's outcome, next to
`scout_last.json`, so a source that keeps failing (e.g. Handshake with the apply browser down) reaches the telemetry
digest instead of only `launchd.out.log`. Company names, ATS, status, a short error and counts; never job data."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from careeros.config import Settings
from careeros.runs.atomic import write_text

MAX_RUNS = 200  # ponytail: fixed cap (~a few weeks of scouts); make it config if someone needs longer history
FAILED = ("error", "bad_slug")
NEVER = "custom scraper not implemented"


def path(s: Settings) -> Path:
    return Path(s.paths["seen_file"]).with_name("scout_runs.jsonl")


def config(s: Settings) -> tuple[int, int]:
    """(runs looked at, failures in a row that flag a source) from `telemetry.scout_runs` / `scout_streak`."""
    c = s.pipeline.get("telemetry") or {}
    return max(1, int(c.get("scout_runs") or 20)), max(1, int(c.get("scout_streak") or 3))


def load(s: Settings) -> list[dict[str, Any]]:
    try:
        lines = path(s).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for x in lines:
        try:
            r = json.loads(x)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


def record(s: Settings, summary: Any, *, at: str) -> None:
    """Append this run's per-board outcomes; keep the newest MAX_RUNS runs."""
    run = {"at": at, "boards": [{"company": b.company, "ats": b.ats, "status": b.status,
                                 "error": " ".join(str(b.error or "").split())[:120], "fetched": b.fetched,
                                 "new": b.new} for b in summary.boards]}
    rows = [json.dumps(r) for r in load(s)[-(MAX_RUNS - 1):]] + [json.dumps(run)]
    write_text(path(s), "\n".join(rows) + "\n")


def failing(s: Settings) -> list[dict[str, Any]]:
    """Sources that failed at least once in the last `scout_runs` runs: percent, counts, current streak, last error.
    Skipped boards (disabled source, custom) are not runs of that source. Flagged (streak >= `scout_streak`) first."""
    n_runs, k = config(s)
    seen: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for run in load(s)[-n_runs:]:
        for b in run.get("boards") or []:
            if b.get("status") == "ok" or b.get("status") in FAILED:
                seen.setdefault((str(b.get("company")), str(b.get("ats"))), []).append(b)
    out = []
    for (company, ats), rs in seen.items():
        bad = [r for r in rs if r.get("status") in FAILED]
        if not bad:
            continue
        streak = len(rs) - max((i + 1 for i, r in enumerate(rs) if r.get("status") not in FAILED), default=0)
        out.append({"company": company, "ats": ats, "source": f"{company} ({ats})", "failed": len(bad),
                    "runs": len(rs), "pct": round(100 * len(bad) / len(rs)), "streak": streak,
                    "flagged": streak >= k, "error": bad[-1].get("error") or bad[-1].get("status")})
    return sorted(out, key=lambda f: (not f["flagged"], -f["pct"], f["source"]))


def headline(f: dict[str, Any]) -> str:
    return f"{f['source']}: {f['pct']}% of the last {f['runs']} runs failed ({f['failed']} of {f['runs']})"


def detail(f: dict[str, Any]) -> str:
    streak = f"failed the last {f['streak']} runs in a row; " if f["flagged"] else ""
    return f"{streak}last error: {f['error']}"


def failing_lines(s: Settings) -> list[str]:
    return [f"{headline(f)}; {detail(f)}" for f in failing(s)]


def never_checked(s: Settings) -> list[str]:
    """Boards whose latest outcome is "no scraper exists": reported once, not as a failure every run. Latest per board
    across runs, since partial scouts (`--only`, tick targets) leave boards out."""
    last: dict[str, dict[str, Any]] = {}
    for run in load(s):
        for b in run.get("boards") or []:
            last[f"{b.get('company')} ({b.get('ats')})"] = b
    return [k for k, b in last.items() if b.get("status") == "skipped" and b.get("error") == NEVER]
