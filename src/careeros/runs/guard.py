"""Stall safeguards for the scheduled pipeline, run by every tick (2026-12-13..15 the apply slots paused on a
logged-out `claude`, then a sleeping Mac missed a whole day, and the candidate only learned it from an audit).

1. Pause alert: a slot of a claude kind that stops for a cause the candidate can fix (claude logged out, Chrome
   extension disconnected, an MCP login, the usage-limit pause) sends one urgent email to self (user 2026-12-15:
   email, not ntfy) naming the cause and the one fix command. Once per cause until it clears (a later slot of a
   claude kind runs fine, or the pause file is gone).
2. Catch-up on wake lives in `schedule.plan_tick` (WAKE_CATCH_UP_*).
3. Watchdog: apply enabled and no apply slot submitted or staged anything for WATCHDOG_HOURS -> one urgent email with the
   likeliest reason. Re-armed by the next slot that does.

State: `schedule.json: guard` = {causes: {cause: {fix, since, push}}, apply_ok_at, watchdog: {sent_at, push} | None}.
Alerts carry the cause and the one fix only: no job ids, titles, companies or counts (emails carry no detail).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Callable

from careeros.runs.schedule import CLAUDE_KINDS, WAKE_CATCH_UP_HOURS
from careeros.runs.store import RunStore

WATCHDOG_HOURS = 48
# (cause, pattern on the run's detail / pause reason, the one fix). First match wins: Chrome details mention MCP.
CAUSES = (
    ("claude_logged_out", r"not logged in|needs a login|/login|authentication_failed", "claude auth login"),
    ("chrome_disconnected", r"chrome|gmail_signed_out",
     "open Chrome with the Claude extension on (signed in to Gmail)"),
    ("mcp_login", r"mcp", "run `claude`, then /mcp"),
    ("usage_limit", r"usage.limit", "careeros run resume (once the limit resets)"),
)
LABELS = {"claude_logged_out": "claude CLI logged out", "chrome_disconnected": "Chrome extension not connected",
          "mcp_login": "an MCP server needs login", "usage_limit": "paused on the usage limit"}
BLOCKED = ("auth_required", "permission_denied", "doctor_failed", "usage_limit", "paused")
NOT_RUN = ("busy", "error")  # says nothing about the cause either way
Push = Callable[[Any, str, str], str]

def cause_of(text: str) -> tuple[str, str] | None:
    for cause, pat, fix in CAUSES:
        if re.search(pat, text or "", re.I):
            return cause, fix
    return None


def _latest_run_detail(rs: RunStore, kind: str) -> str:
    got = rs.list_runs(kind=kind, limit=1)
    return str(got[0].get("detail") or "") if got else ""


def _send(push: Push, settings: Any, title: str, body: str) -> str:
    try:
        return push(settings, title, body)
    except Exception as e:  # noqa: BLE001 - a failed push never stops the tick; retried next tick
        return f"error: {type(e).__name__}: {e}"[:200]


def _iso(v: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(v)) if v else None
    except ValueError:
        return None


def record_apply(state: dict[str, Any], status: str, now: datetime) -> None:
    """An apply slot (schedule or catch-up) that submitted or staged something (`ok`) re-arms the watchdog."""
    if status == "ok":
        g = state.setdefault("guard", {})
        g["apply_ok_at"], g["watchdog"] = now.isoformat(), None


def check(settings: Any, state: dict[str, Any], results: dict[str, dict[str, str]], now: datetime, *,
          apply_enabled: bool, pause: dict[str, Any] | None, push: Push | None = None) -> dict[str, Any]:
    """Update `state['guard']` after a tick's runs and send the pushes that are due. Returns the guard state."""
    if push is None:
        from careeros.notify import stall_email as push
    rs = RunStore(settings)
    g = state.setdefault("guard", {})
    causes: dict[str, Any] = g.setdefault("causes", {})
    found: dict[str, tuple[str, str]] = {}  # cause -> (fix, src)
    if pause:
        hit = cause_of(str(pause.get("reason") or ""))
        if hit:
            found[hit[0]] = (hit[1], "pause")
    ran_fine = False
    for kind, r in results.items():
        if kind not in CLAUDE_KINDS or r.get("status") in NOT_RUN:
            continue
        if r.get("status") in BLOCKED:
            hit = cause_of(f"{r.get('detail')} {_latest_run_detail(rs, kind)}")
            if hit:
                found[hit[0]] = (hit[1], "run")
        else:
            ran_fine = True
    for cause, e in list(causes.items()):  # clear what no longer holds
        if cause not in found and (e.get("src") == "pause" and not pause or e.get("src") == "run" and ran_fine):
            del causes[cause]
    for cause, (fix, src) in found.items():
        causes.setdefault(cause, {"fix": fix, "src": src, "since": now.isoformat(), "push": None})
    for cause, e in causes.items():  # a failed push is retried next tick
        fix = e["fix"]
        if not _done(e.get("push")):
            e["push"] = _send(push, settings, LABELS[cause], f"Cause: {LABELS[cause]}.\nFix: {fix}")
    if apply_enabled:
        record_apply(state, (results.get("apply") or {}).get("status", ""), now)
        ok_at = _iso(g.setdefault("apply_ok_at", now.isoformat())) or now
        g.setdefault("watchdog", None)
        if now - ok_at >= timedelta(hours=WATCHDOG_HOURS) and not _done((g["watchdog"] or {}).get("push")):
            why, fix = reason(state)
            g["watchdog"] = {"sent_at": now.isoformat(), "push": _send(
                push, settings, f"nothing applied in {WATCHDOG_HOURS}h",
                f"Cause: no apply slot submitted or staged anything in {WATCHDOG_HOURS}h. Likeliest: {why}.\nFix: {fix}")}
    return g


def _done(push_status: Any) -> bool:
    """Sent, or email not set up (nothing a retry fixes); an error retries next tick."""
    return str(push_status or "").startswith(("sent", "disabled", "no_email"))


def reason(state: dict[str, Any]) -> tuple[str, str]:
    """(likeliest cause, the one fix) for the watchdog, from schedule state. No counts or names."""
    causes = (state.get("guard") or {}).get("causes") or {}
    if causes:
        cause, e = next(iter(causes.items()))
        return LABELS[cause], e["fix"]
    st = ((state.get("jobs") or {}).get("apply") or {}).get("last_status")
    if st == "applied_0":
        return "the last apply slot found nothing to apply (queue empty or every job held back)", "careeros run catch-up"
    if st == "missed":
        return "apply slots missed while the Mac slept", "careeros run catch-up"
    return f"last apply slot status {st or 'none yet'}", "careeros schedule status"


def overview(state: dict[str, Any]) -> dict[str, Any]:
    g = state.get("guard") or {}
    return {"causes": g.get("causes") or {}, "apply_ok_at": g.get("apply_ok_at"), "watchdog": g.get("watchdog"),
            "wake_catch_up_hours": WAKE_CATCH_UP_HOURS["apply"], "watchdog_hours": WATCHDOG_HOURS}
