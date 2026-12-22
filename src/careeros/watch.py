"""REQ-159 target watch. Watched companies = `companies.yaml: dream_list` (+ prestige auto-dream) plus any
`boards[]` entry with `watch: true`. After a tick scores jobs, a job at a watched company that is not hard-filtered
gets (a) one line in the next digest ("New at your target companies") and (b) when fit >= `notify.urgent_min_fit`
(default 85) one high-priority Today item (Detail marker `watch`, Dismiss works) plus one urgent email, each once.

Day one (freshness first, user 2026-11-28): `alert_day_one` runs right after a scout, before any scoring. A newly
stored posting at a watched company posted within `notify.day_one_hours` (24) gets the same Today item and urgent
email at once (key `job:<id>`, so the later fit-based alerts never email it twice). The `scout_targets` schedule job
scouts only these companies' boards, every hour (Recommended), so day-one postings are caught on day one."""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Callable

from careeros.config import Settings, normalize_company
from careeros.follow_ups import TYPE
from careeros.store import Store

WATCH = "watch"  # Detail marker; Action Item Type stays `follow_up` (no schema change)
DEFAULT_MIN_FIT = 85
DEFAULT_DAY_ONE_HOURS = 24


def _extra(s: Settings) -> set[str]:
    return {normalize_company(str(b["company"])) for b in s.companies.get("boards") or []
            if isinstance(b, dict) and b.get("watch") is True and b.get("company")}


def is_watched(s: Settings, company: str) -> bool:
    return s.is_dream(company) or normalize_company(company) in _extra(s)


def min_fit(s: Settings) -> int:
    try:
        return int((s.pipeline.get("notify") or {}).get("urgent_min_fit", DEFAULT_MIN_FIT))
    except (TypeError, ValueError):
        return DEFAULT_MIN_FIT


def scan_watch(s: Settings, *, send: Callable[..., str] | None = None) -> list[str]:
    """Returns the job ids newly surfaced this call. Each job is handled once (state `watch_seen` in notify.json)."""
    from careeros import notify
    from careeros.tracker import add_action

    if not s.merged_dream_list() and not _extra(s):
        return []
    store, st = Store(s), notify._state(s)
    if "watch_seen" not in st:  # first run: baseline existing jobs so rollout doesn't flood urgent emails
        notify._save(s, watch_seen=list(store.iter_job_ids()), watch_pending=[])
        return []
    seen = list(st.get("watch_seen") or [])
    pending = list(st.get("watch_pending") or [])
    new: list[str] = []
    for jid in store.iter_job_ids():
        if jid in seen:
            continue
        sc, p = store.load_score(jid), store.load_posting(jid)
        if not sc or not p or not is_watched(s, p.company):
            continue
        seen.append(jid)
        if sc.hard_filter_fails:
            continue
        new.append(jid)
        pending.append(jid)
        if sc.fit >= min_fit(s):
            add_action(s, f"New high-match job at {p.company}: {p.title} (fit {sc.fit}). Apply as soon as possible.",
                       TYPE, job_id=jid, detail=WATCH, priority="H", link=p.url or "",
                       due_reason="Postings at target companies fill fast", id=hashlib.sha1(f"{jid}|{WATCH}".encode()).hexdigest()[:8])
            (send or notify.send_urgent)(
                s, f"job:{jid}", f"Strong match at {p.company} (fit {sc.fit})",
                f"{p.title} at {p.company}\nFit: {sc.fit}\n{p.url or ''}\n\nApply as soon as possible.")
    notify._save(s, watch_seen=seen, watch_pending=pending)
    return new


def watched_companies(s: Settings) -> list[str]:
    """Board company names `scout_targets` scouts: every board whose company is watched."""
    return [str(b["company"]) for b in s.companies.get("boards") or []
            if isinstance(b, dict) and b.get("company") and is_watched(s, str(b["company"]))]


def _posted(p: Any) -> datetime | None:
    for v in (p.first_published, p.posted_at):
        try:
            d = datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None
        except ValueError:
            continue
        if d:
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    return None


def alert_day_one(s: Settings, job_ids: list[str], *, now: datetime | None = None,
                  send: Callable[..., str] | None = None) -> list[str]:
    """Today item + urgent email for each new posting (of `job_ids`, the ones a scout just stored) at a watched
    company posted within `notify.day_one_hours`. Once per job (state `day_one_seen`). Returns the ids alerted."""
    from careeros import notify
    from careeros.tracker import add_action

    now = now or datetime.now(timezone.utc)
    try:
        hours = float((s.pipeline.get("notify") or {}).get("day_one_hours", DEFAULT_DAY_ONE_HOURS))
    except (TypeError, ValueError):
        hours = DEFAULT_DAY_ONE_HOURS
    store, seen = Store(s), list(notify._state(s).get("day_one_seen") or [])
    out: list[str] = []
    for jid in job_ids:
        p = store.load_posting(jid) if jid not in seen else None
        posted = _posted(p) if p and is_watched(s, p.company) else None
        if posted is None or (now - posted).total_seconds() > hours * 3600:
            continue
        age = max(0, round((now - posted).total_seconds() / 3600))
        add_action(s, f"Posted {age}h ago at {p.company}: {p.title}. Day one: apply today, early applicants get read.",
                   TYPE, job_id=jid, detail=WATCH, priority="H", link=p.url or "",
                   due_reason="Day-one posting at a target company",
                   id=hashlib.sha1(f"{jid}|{WATCH}".encode()).hexdigest()[:8])
        if (s.pipeline.get("notify") or {}).get("day_one_email") is False:   # Today item + digest only, no email
            seen.append(jid)
            out.append(jid)
            continue
        res = (send or notify.send_urgent)(
            s, f"job:{jid}", f"New today at {p.company}",
            f"{p.title} at {p.company}\nPosted about {age}h ago (not scored yet).\n{p.url or ''}\n\n"
            "Day one at a target company: apply today.")
        if not str(res).startswith("error"):  # send_urgent keeps a failed key unsent: retried on the next scout
            seen.append(jid)
            out.append(jid)
    if out:
        notify._save(s, day_one_seen=seen)
    return out
