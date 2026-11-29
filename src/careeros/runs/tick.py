"""`careeros tick` (called by launchd every schedule.tick_minutes) and `careeros run catch-up`.

A tick is idempotent: it takes `data/runs/tick.lock` without waiting (a tick already going means this one does
nothing), plans with schedule.plan_tick, runs what is due in order (scout, score, prepare, prune), and records
each job's last run in `data/runs/schedule.json`. A score/prepare run that finds the runner busy stays due for
the next tick. Missed slots never run by themselves: with `schedule.missed_runs: ask` (Recommended) they go to
`data/runs/catch_up.json` (one record, the catch-up prompt); with `skip` they are only recorded in schedule.json.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from typing import Any, Callable

from careeros.config import Settings
from careeros.runs import locks
from careeros.runs.runner import RunBusy
from careeros.runs.schedule import JOB_KINDS, load_schedule, merge_catch_up, next_runs, plan_tick
from careeros.runs.atomic import write_json
from careeros.runs.store import RunStore

Action = Callable[[str], tuple[str, str]]  # trigger -> (status, detail)
TICK_LOCK_SECONDS = 12 * 3600
SOFT_CANCEL_KINDS = ("score", "prepare", "inbox_sync")  # they watch the cancel event and stop at a safe point


class CancelFlag(threading.Event):
    """The cancel event of `careeros run catch-up`. `soft` is True while a kind that watches it (a batch, the inbox
    sync) is running: a signal then only sets it. Otherwise (scout, prune, between kinds) the signal handler raises
    KeyboardInterrupt, since nothing would ever look at the flag."""

    soft = False  # a tick that runs score + prepare can take hours; a dead pid frees it sooner


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _read(path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write(path, data: Any) -> None:
    write_json(path, data, indent=2)


def load_state(rs: RunStore) -> dict[str, Any]:
    got = _read(rs.dir / "schedule.json")
    return got if isinstance(got, dict) else {"last_tick": None, "jobs": {}}


def load_catch_up(rs: RunStore) -> dict[str, Any] | None:
    got = _read(rs.dir / "catch_up.json")
    return got if isinstance(got, dict) and got.get("kinds") else None


def _save_catch_up(rs: RunStore, rec: dict[str, Any] | None) -> None:
    p = rs.dir / "catch_up.json"
    if rec and rec.get("kinds"):
        _write(p, rec)
    elif p.exists():
        p.unlink()


def scout_detail(summary: Any) -> str:
    t = summary.totals
    return f"fetched={t['fetched']} new={t['new']} stored={t['stored']}"


def default_actions(settings: Settings, echo: Callable[[str], None] = lambda s: None,
                    cancel: threading.Event | None = None) -> dict[str, Action]:
    """The real work behind each job kind. Tests pass their own. `cancel` (set by SIGTERM in `careeros run
    catch-up`) stops a batch or the inbox sync at its next safe point, like `careeros run` does."""
    from careeros.runs.config import budget_for, load_runs_config
    from careeros.runs.service import run_batch

    sched = load_schedule(settings)

    def _wait(trigger: str) -> float | None:
        """A scheduled job never waits (it would hold tick.lock; it stays due and the next tick retries).
        catch_up and manual runs wait runs.lock_wait_s (None = from config)."""
        return 0 if trigger == "schedule" else None

    def scout(trigger: str, only: list[str] | None = None) -> tuple[str, str]:
        from careeros.scout import run_scout, sync_to_tracker
        from careeros.store import Store
        from careeros.watch import alert_day_one

        with locks.pipeline_lock(settings, f"{trigger}:scout", note="scout", wait_s=_wait(trigger)):
            store = Store(settings)
            summary = run_scout(settings, store, only=only)
        sync_to_tracker(settings, store, summary)  # outside the lock: a locked tracker file never holds batches off
        try:  # an alert failure never fails a scout that already stored its jobs
            day_one = alert_day_one(settings, [j for b in summary.boards for j in b.stored_ids])
        except Exception as e:  # noqa: BLE001
            return "ok", scout_detail(summary) + f" day_one_error={type(e).__name__}: {e}"[:200]
        return "ok", scout_detail(summary) + (f" day_one={len(day_one)}" if day_one else "")

    def scout_targets(trigger: str) -> tuple[str, str]:
        from careeros.watch import watched_companies

        only = watched_companies(settings)
        return scout(trigger, only) if only else ("ok", "no watched companies with a board")

    def batch(kind: str) -> Action:
        def run(trigger: str) -> tuple[str, str]:
            cfg = load_runs_config(settings)
            rec = run_batch(settings, kind, budget_for(cfg, kind, preset=sched.jobs[kind].preset), cfg=cfg,
                            trigger=trigger, echo=echo, cancel=cancel)
            return str(rec["stop_reason"]), f"run {rec['id']}"
        return run

    def prune(trigger: str) -> tuple[str, str]:
        from careeros import retention

        from careeros.runs.storage import snapshot_after_prune

        with locks.pipeline_lock(settings, f"{trigger}:prune", note="prune", wait_s=_wait(trigger)):
            items = retention.plan(settings)
            freed = retention.execute(settings, items)
        detail = f"{len(items)} item(s), {retention.human_bytes(freed)} freed"
        try:
            snapshot_after_prune(settings, freed)
        except OSError as e:  # the prune worked; a missing snapshot only delays `careeros advise`
            detail += f"; snapshot skipped ({e})"
        return "ok", detail

    def inbox_sync(trigger: str) -> tuple[str, str]:
        from careeros.runs.service import run_skill

        job = sched.jobs["inbox_sync"]
        rec = run_skill(settings, "inbox_sync", "inbox-sync", mcp_servers=job.mcp_servers,
                        allowed_tools_extra=job.allowed_tools_extra, trigger=trigger, echo=echo,
                        cancel=cancel)
        return str(rec["stop_reason"]), f"run {rec['id']}"

    return {"scout": scout, "scout_targets": scout_targets, "inbox_sync": inbox_sync, "score": batch("score"),
            "prepare": batch("prepare"), "prune": prune}


def _run_one(action: Action, trigger: str) -> tuple[str, str]:
    try:
        return action(trigger)
    except (RunBusy, locks.LockBusy) as e:  # a batch, scout or prune holds the pipeline lock: stays due
        return "busy", str(e)
    except Exception as e:  # noqa: BLE001 - one job failing must not stop the tick or lose the state
        return "error", f"{type(e).__name__}: {e}"[:300]


def _follow_ups(settings: Settings, out: dict[str, Any], echo: Callable[[str], None]) -> None:
    """Cheap and local (no Claude): raise/close follow-up nudges. A failure never stops the tick."""
    try:
        from careeros.follow_ups import raise_follow_ups

        from careeros.follow_ups import raise_reach_outs

        from careeros.high_odds import raise_reach_first, scan_fresh

        added = raise_follow_ups(settings) + raise_reach_outs(settings) + raise_reach_first(settings)
        out["fresh"] = len(scan_fresh(settings))
        out["follow_ups"] = len(added)
        if added:
            echo(f"tick: {len(added)} follow-up(s)")
    except Exception as e:  # noqa: BLE001
        out["follow_ups_error"] = f"{type(e).__name__}: {e}"[:300]


def _watch(settings: Settings, out: dict[str, Any], echo: Callable[[str], None]) -> None:
    """REQ-159: surface newly scored jobs at watched companies (Today item + urgent email). Never stops the tick."""
    try:
        from careeros.watch import scan_watch

        new = scan_watch(settings)
        out["watch"] = len(new)
        if new:
            echo(f"tick: {len(new)} new job(s) at target companies")
    except Exception as e:  # noqa: BLE001
        out["watch_error"] = f"{type(e).__name__}: {e}"[:300]


def _notify(settings: Settings, out: dict[str, Any], echo: Callable[[str], None], now: datetime) -> None:
    """Daily email digest to self (REQ-155). A failure is logged in the tick result and retried next tick."""
    try:
        from careeros.notify import maybe_send_digest

        res = maybe_send_digest(settings, now.astimezone().replace(tzinfo=None))
        out["notify"] = res
        if res == "sent":
            echo("tick: digest emailed")
        from careeros.telemetry import maybe_send_dev_digest

        out["dev_digest"] = dev = maybe_send_dev_digest(settings, now.astimezone().replace(tzinfo=None))
        if dev == "sent":
            echo("tick: developer digest emailed")
    except Exception as e:  # noqa: BLE001
        out["notify"] = f"error: {type(e).__name__}: {e}"[:300]


def tick(settings: Settings, *, now: datetime | None = None, clock: Callable[[], datetime] | None = None,
         actions: dict[str, Action] | None = None, dry_run: bool = False,
         echo: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    """`last_tick` is stamped when the tick ENDS (`clock()`), so a long score run inside a tick never looks like
    the Mac was asleep to the next one. Each job also keeps a `since` anchor (first seen, then every run / missed /
    paused skip) so a first time-of-day slot held back by quiet hours or a busy runner is not lost."""
    clock = clock or ((lambda: now) if now is not None else _utcnow)
    now = clock()
    cfg = load_schedule(settings)
    rs = RunStore(settings)
    state = load_state(rs)
    paused = rs.pause_state(now) is not None
    decisions = plan_tick(cfg, state, now, paused=paused)
    out: dict[str, Any] = {"at": now.isoformat(), "dry_run": dry_run, "paused": paused,
                           "decisions": [d.to_dict() for d in decisions], "results": {}}
    if dry_run:
        return {**out, "status": "dry_run"}
    try:
        lk = locks.acquire(rs.dir / "tick.lock", owner="tick", ttl_seconds=TICK_LOCK_SECONDS, pid=os.getpid(),
                           now=now)
    except locks.LockBusy:
        return {**out, "status": "busy"}
    try:
        actions = actions if actions is not None else default_actions(settings, echo)
        jobs = state.setdefault("jobs", {})
        if cfg.missed_runs == "ask":
            _save_catch_up(rs, merge_catch_up(load_catch_up(rs), decisions, now))
        for d in decisions:
            entry = jobs.setdefault(d.kind, {})
            entry.setdefault("since", now.isoformat())
            if d.action == "missed":
                entry.update(last_run=now.isoformat(), since=now.isoformat(), last_status="missed",
                             last_detail=d.detail)
            elif d.action == "skip_paused":
                entry.update(last_run=now.isoformat(), since=now.isoformat(), last_status="paused",
                             last_detail="runs paused")
            elif d.action == "run":
                echo(f"tick: {d.kind}")
                status, detail = _run_one(actions[d.kind], "schedule")
                out["results"][d.kind] = {"status": status, "detail": detail}
                if status == "busy":
                    entry.update(last_status="busy", last_detail=detail)
                else:
                    entry.update(last_run=now.isoformat(), since=now.isoformat(), last_status=status,
                                 last_detail=detail)
        _follow_ups(settings, out, echo)
        _watch(settings, out, echo)
        _notify(settings, out, echo, now)
        state["last_tick"] = clock().isoformat()
        _write(rs.dir / "schedule.json", state)
    finally:
        locks.release(rs.dir / "tick.lock", lk.token)
    return {**out, "status": "ok"}


def run_catch_up(settings: Settings, *, actions: dict[str, Action] | None = None, now: datetime | None = None,
                 dismiss: bool = False, echo: Callable[[str], None] = lambda s: None,
                 cancel: threading.Event | None = None) -> dict[str, Any]:
    """Run each kind in the pending catch-up record once (trigger catch_up; quiet hours do not apply: the
    candidate asked for it). Kinds that found the runner busy stay pending. RuntimeError while paused.
    Holds tick.lock (status busy while a tick runs), and re-reads the record before saving, removing only the
    kinds it ran, so a slot missed meanwhile is never lost. `cancel` is passed to each batch; once it is set, the
    kinds not started yet stay pending."""
    now = now or _utcnow()
    rs = RunStore(settings)
    try:
        lk = locks.acquire(rs.dir / "tick.lock", owner="catch-up", ttl_seconds=TICK_LOCK_SECONDS, pid=os.getpid(),
                           now=now)
    except locks.LockBusy:
        return {"status": "busy", "ran": [], "left": [], "results": {}, "dismissed": False,
                "pending": load_catch_up(rs) is not None}
    try:
        rec = load_catch_up(rs)
        if dismiss:
            _save_catch_up(rs, None)
            return {"status": "ok", "dismissed": bool(rec), "ran": [], "left": []}
        if rec is None:
            return {"status": "ok", "ran": [], "left": [], "results": {}, "pending": False}
        if rs.pause_state(now):
            raise RuntimeError("runs are paused; `careeros run resume` first")
        actions = actions if actions is not None else default_actions(settings, echo, cancel)
        ran, left, results = [], [], {}
        try:
            for kind in JOB_KINDS:
                if kind not in rec["kinds"]:
                    continue
                if cancel is not None and cancel.is_set():
                    left.append(kind)
                    continue
                echo(f"catch-up: {kind}")
                if isinstance(cancel, CancelFlag):
                    cancel.soft = kind in SOFT_CANCEL_KINDS
                try:
                    status, detail = _run_one(actions[kind], "catch_up")
                finally:
                    if isinstance(cancel, CancelFlag):
                        cancel.soft = False
                results[kind] = {"status": status, "detail": detail}
                (left if status == "busy" else ran).append(kind)
        finally:  # also on an interrupt: what ran is done, the rest stays pending
            latest = load_catch_up(rs) or {"kinds": {}}
            latest["kinds"] = {k: v for k, v in latest["kinds"].items() if k not in ran}
            _save_catch_up(rs, latest)
        return {"status": "ok", "ran": ran, "left": left, "results": results, "pending": bool(latest["kinds"])}
    finally:
        locks.release(rs.dir / "tick.lock", lk.token)


def schedule_overview(settings: Settings, now: datetime | None = None) -> dict[str, Any]:
    now = now or _utcnow()
    rs = RunStore(settings)
    state = load_state(rs)
    nxt = next_runs(load_schedule(settings), state, now)
    return {"last_tick": state.get("last_tick"), "jobs": state.get("jobs") or {},
            "next": {k: (v.isoformat() if v else None) for k, v in nxt.items()}, "catch_up": load_catch_up(rs),
            "paused": rs.pause_state(now)}
