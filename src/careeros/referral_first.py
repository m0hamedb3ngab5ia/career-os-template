"""Referral asks for dream-list jobs (user 2026-12-14: apply now). Research: docs/research/referral-first.md.

A dream job applies like any other (same auto-submit rules, gates and preflight). The same day, in parallel, `tick`
raises one `referral` Action Item: a LinkedIn people search (1st degree, that company) plus any known names (old-format
export, or contacts.json `possible_referral`). Drafts only; every send is the candidate's. Nothing waits on it.
The one hold: the candidate says the referral came through (`careeros referral got`) before the job was applied, so
the apply run must not send a cold application next to it. State: `data/jobs/<id>/referral.json` (asked | referred).
Nothing here sends anything or opens LinkedIn. Called from `tick` (no Claude)."""
from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from typing import Any
from urllib.parse import quote

from careeros.config import Settings
from careeros.store import Store
from careeros.tracker import Tracker

READY_STATUSES = ("queued", "prepared", "needs_review")


def config(s: Settings) -> dict[str, Any]:
    raw = s.pipeline.get("referral_first")
    return {"enabled": not (isinstance(raw, dict) and raw.get("enabled") is False)}


def load(s: Settings, jid: str) -> dict[str, Any]:
    return Store(s)._read(jid, "referral.json") or {}


def _save(s: Settings, jid: str, st: dict[str, Any]) -> None:
    Store(s)._write(jid, "referral.json", st)


def _json(store: Store, jid: str, name: str) -> dict[str, Any]:
    try:
        return store._read(jid, name) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def search_url(company: str) -> str:
    """LinkedIn people search, 1st-degree only, for the candidate to open in their own browser (never fetched)."""
    return ("https://www.linkedin.com/search/results/people/"
            f"?keywords={quote(company, safe='')}&network=%5B%22F%22%5D")


def find_path(s: Settings, jid: str, company: str) -> list[dict[str, str]]:
    """People already known who could refer (an empty list proves nothing: the export may lack companies)."""
    from careeros.company_policy import Policy
    from careeros.network import load_network

    key = Policy.from_settings(s).company_key
    people = [{"name": c["name"], "why": f"1st-degree connection ({c.get('position') or 'works there'})",
               "url": c.get("url", "")}
              for c in load_network(s) if key(c.get("company") or "") == key(company)]
    contacts = _json(Store(s), jid, "contacts.json")
    people += [{"name": str(c.get("name") or ""), "why": str(c.get("note") or "alumni or ex-colleague"),
                "url": str(c.get("linkedin_url") or c.get("url") or "")}
               for c in contacts.get("contacts") or [] if isinstance(c, dict) and c.get("possible_referral")]
    return people


def _ask_sent(store: Store, jid: str) -> bool:
    return any(isinstance(d, dict) and d.get("sent") is True
               for d in _json(store, jid, "outreach.json").get("drafts") or [])


def _applied_since(store: Store, jid: str, since: date) -> bool:
    return any(h.get("status") == "applied" and str(h.get("at") or "")[:10] >= since.isoformat()
               for h in _json(store, jid, "status.json").get("history") or [])


def _item_id(jid: str, kind: str) -> str:
    return hashlib.sha1(f"{jid}|{kind}".encode()).hexdigest()[:8]


def _close(tr: Tracker, jid: str, kind: str, note: str) -> None:
    for i in tr.list_action_items(open_only=True):
        if str(i.get("ID")) == _item_id(jid, kind):
            tr.mark_action_done(str(i["ID"]), note=note)


def _ask_text(jid: str, title: str, company: str, path: list[dict[str, str]]) -> str:
    head = f"Referral ask (the application does not wait): {title} at {company}. "
    who = ", ".join(f"{p['name']} ({p['why']})" for p in path[:3]) + (f" +{len(path) - 3} more" if len(path) > 3 else "")
    ask = f"Ask {who}; more 1st-degree connections there: " if path else "Your 1st-degree connections there: "
    return (f"{head}{ask}{search_url(company)} . Draft with /draft-outreach {jid} "
            f"(/find-contacts {jid} for alumni and ex-colleagues); you send it.")


def mark_referred(s: Settings, jid: str, today: date | None = None, note: str = "") -> str:
    from careeros.tracker import add_action

    today = today or date.today()
    _save(s, jid, {**load(s, jid), "state": "referred", "referred_at": today.isoformat(), "note": note})
    _close(Tracker(settings=s), jid, "referral_first", "Referral came through.")
    store = Store(s)
    p = store.load_posting(jid)
    name = f"{p.title} at {p.company}" if p else f"job {jid}"
    if store.get_status(jid) == "applied":
        return f"Already applied to {name}: ask your referrer to attach the referral to that application."
    what = (f"Referral came through: submit {name} by hand (or confirm your referrer submitted it), "
            f"then `careeros job status {jid} applied`.")
    return add_action(s, what, "referral_ready", job_id=jid, priority="H", due=today.isoformat(),
                      id=_item_id(jid, "referral_ready"), dedupe=True)


def hold_reason(s: Settings, jid: str) -> str | None:
    """Why the apply run must leave this job alone (None = it may run)."""
    if config(s)["enabled"] and load(s, jid).get("state") == "referred":
        return "referral came through: submit by hand"
    return None


def tick(s: Settings, today: date | None = None) -> list[str]:
    """Raise and close referral asks for dream jobs. Returns Action Item lines added. Runs after the tick's batches,
    so a job applied in this tick (or since yesterday) still gets its ask; older applications never do."""
    from careeros.tracker import add_action

    if not config(s)["enabled"]:
        return []
    today = today or date.today()
    store, tr, lines = Store(s), Tracker(settings=s), []
    have = {str(i.get("ID")) for i in tr.list_action_items(open_only=False)}
    for jid in store.iter_job_ids():
        status = store.get_status(jid) or ""
        if status not in READY_STATUSES and load(s, jid):   # moved on: applying keeps the ask open
            _close(tr, jid, "referral_ready", f"Job moved to {status}.")
            if status != "applied":
                _close(tr, jid, "referral_first", f"Job moved to {status}.")
        if status not in (*READY_STATUSES, "applied"):
            continue
        if _ask_sent(store, jid):
            _close(tr, jid, "referral_first", "Ask sent.")
            continue
        iid = _item_id(jid, "referral_first")
        if iid in have or load(s, jid).get("state") == "referred":
            continue
        if status == "applied" and not _applied_since(store, jid, today - timedelta(days=1)):
            continue
        p = store.load_posting(jid)
        if not p or not s.is_dream(p.company):
            continue
        path = find_path(s, jid, p.company)
        _save(s, jid, {"state": "asked", "path": path})
        lines.append(add_action(s, _ask_text(jid, p.title, p.company, path), "referral", job_id=jid,
                                link=search_url(p.company), priority="H", due=today.isoformat(),
                                due_reason="Referred applicants reach interview ~40% vs ~3% cold (Ashby)", id=iid))
    return lines
