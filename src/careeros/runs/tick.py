"""`careeros tick` (called by launchd every schedule.tick_minutes) and `careeros run catch-up`.

A tick is idempotent: it takes `data/runs/tick.lock` without waiting (a tick already going means this one does
nothing), plans with schedule.plan_tick, runs what is due in order (scout, score, prepare, prune), and records
each job's last run in `data/runs/schedule.json`. A score/prepare run that finds the runner busy stays due for
the next tick. A score, prepare or apply slot
missed while the Mac slept runs once on wake (schedule.WAKE_CATCH_UP_HOURS); other missed slots never run by
themselves: with `schedule.missed_runs: ask` (Recommended) they go to
`data/runs/catch_up.json` (one record, the catch-up prompt); with `skip` they are only recorded in schedule.json.
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from typing import Any, Callable

from careeros import pay
from careeros.config import Settings
from careeros.runs import guard, locks
from careeros.runs.ranking import age_bucket
from careeros.runs.runner import RunBusy, _parse_dt
from careeros.runs.schedule import JOB_KINDS, WOKE, Decision, load_schedule, merge_catch_up, next_runs, plan_tick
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
            "prepare": batch("prepare"), "apply": lambda trigger: scheduled_apply(settings, cancel=cancel, echo=echo),
            "prune": prune}


SENT = ("applied", "needs_review", "screening", "interview", "offer", "rejected", "withdrawn", "ghosted")


def scheduled_apply(settings: Settings, *, cap: dict[str, Any] | None = None, create=None, drive=None, cancel=None,
                    echo: Callable[[str], None] = lambda s: None, now: datetime | None = None) -> tuple[str, str]:
    """Scheduled `apply`: today's remaining cap of ready jobs (newest posted first, then fit; with targets.yaml `pay:`,
    highest fit x pay first within each `pay.bucket_days` age bucket) as one batch that stops
    at submit. The batch driver re-checks LinkedIn and `runs.auto_submit` before each job, so essays, safety
    flags and any `manual` rule are staged for the user's yes, never submitted here. First `stuck.sweep` (gap 6)."""
    from careeros.runs import batches
    from careeros.runs.policy import current_cap
    from careeros.runs.service import READY
    from careeros.store import Store

    from careeros.runs import stuck

    try:  # gap 6: mechanically stuck jobs go back to queued, jobs waiting on the candidate get one Action Item
        stuck.sweep(settings, echo=echo)
    except Exception as e:  # noqa: BLE001 - a locked tracker must not cost the apply slot; doctor's stuck_jobs alarms
        echo(f"tick: stuck-job sweep failed: {type(e).__name__}: {e}"[:300])
    left = (cap or current_cap(settings))["remaining"]
    if left <= 0:
        return "ok", "daily cap reached"
    store = Store(settings)

    def newest(jid: str) -> tuple:
        p, sc = store._read(jid, "posting.json") or {}, store._read(jid, "score.json") or {}
        posted, fit = str(p.get("first_published") or p.get("posted_at") or ""), float(sc.get("fit") or 0)
        if not pay.enabled(settings):
            return posted, fit
        at = _parse_dt(posted)
        bucket = age_bucket(at, now or datetime.now(timezone.utc), pay.config(settings)["bucket_days"])
        return -bucket, pay.priority(settings, p, fit), posted

    def role(jid: str) -> tuple[str, str]:  # unknown company or title: its own id, never merged with another job
        p = store._read(jid, "posting.json") or {}
        co, title = (" ".join(str(p.get(k) or "").lower().split()) for k in ("company", "title"))
        return (co, title) if co and title else (jid, "")

    status = {j: store.get_status(j) for j in store.iter_job_ids()}
    taken = {role(j) for j, st in status.items() if st in SENT}  # same role already sent or staged at the company
    ids = []
    for j in sorted((j for j, st in status.items() if st in READY), key=newest, reverse=True):
        if len(ids) < left and role(j) not in taken:  # a repost under a second id is the same application
            ids.append(j)
            taken.add(role(j))
    # A slot that submits and stages nothing is `applied_0`, never `ok`: from 2026-12-13 "ok" hid runs that
    # applied to no one (freshness filter, empty queue), and `schedule status` showed them as fine.
    if not ids:
        return "applied_0", "no job ready to apply"
    try:
        b = (create or batches.create)(settings, ids, "submit", name="Scheduled apply")
    except ValueError as e:  # every pick excluded (LinkedIn, flagged): nothing to run
        why = re.findall(r"[^\s:;()]+: ([^;)]*(?:\([^)]*\))?[^;)]*)", str(e).partition("(")[2])
        return "applied_0", f"nothing runnable: {e}"[:300] + _left_out(why)
    b = (drive or batches.drive)(settings, b["id"], cancel=cancel, echo=echo)
    sel = b.get("selected") or []
    sub = len(batches.submitted_ids(settings, b))
    staged = sum(r.get("state") == "needs_you" for r in sel)
    failed = sum(r.get("state") == "failed" for r in sel)
    counts = f"submitted {sub}, staged {staged}, failed {failed}, excluded {len(b.get('excluded') or [])}"
    outcome = str(b["status"]) if b["status"] != "done" else "ok" if sub + staged else "applied_0"
    return outcome, (f"batch {b['id']}: {len(ids)} job(s), {b['status']}" + (f" ({b['reason']})" if b.get("reason")
                     else "") + f"; {counts}" + _left_out([str(e.get("reason")) for e in b.get("excluded") or []]))


def _left_out(reasons: list[str]) -> str:
    """`; excluded by: filtered: age 3, ...`: why picked jobs did not run, as counts (the watchdog push quotes it)."""
    from collections import Counter

    tally = Counter(r.split(" (")[0].strip() for r in reasons if r.strip())  # the head only: details can name companies
    return "; excluded by: " + ", ".join(f"{r} {n}" for r, n in tally.most_common()) if tally else ""


def _run_one(action: Action, trigger: str) -> tuple[str, str]:
    try:
        return action(trigger)
    except (RunBusy, locks.LockBusy) as e:  # a batch, scout or prune holds the pipeline lock: stays due
        return "busy", str(e)
    except Exception as e:  # noqa: BLE001 - one job failing must not stop the tick or lose the state
        return "error", f"{type(e).__name__}: {e}"[:300]


def _tidy_apply_tabs(settings: Settings, out: dict[str, Any], echo: Callable[[str], None]) -> None:
    """Close apply-browser tabs of finished jobs and confirm late confirmation pages (`apply tidy`). Never clicks;
    a failure (no apply browser, no Playwright) never stops the tick."""
    try:
        from careeros.apply import browser, submit
        from careeros.store import Store
        from careeros.tracker import set_status_both

        res = submit.tidy(Store(settings), browser.cdp_url(settings),
                          set_status=lambda jid, st, note: set_status_both(settings, jid, st, note),
                          settings=settings)
        out["apply_tidy"] = res
        if res["confirmed"] or res["closed"]:
            echo(f"tick: apply tidy confirmed {len(res['confirmed'])}, closed {len(res['closed'])} tab(s)")
    except Exception as e:  # noqa: BLE001
        out["apply_tidy_error"] = f"{type(e).__name__}: {e}"


def _prune_actions(settings: Settings, state: dict[str, Any], now: datetime, out: dict[str, Any],
                   echo: Callable[[str], None]) -> None:
    """Once a day: close Action Items that no longer apply (`action prune`). A failure never stops the tick."""
    today = now.astimezone().date().isoformat()
    if state.get("last_action_prune") == today:
        return
    try:
        from careeros.action_prune import prune_actions

        res = prune_actions(settings)
        out["action_prune"] = {k: res[k] for k in ("closed", "by_rule")}
        state["last_action_prune"] = today
        if res["closed"]:
            echo(f"tick: pruned {res['closed']} stale action item(s)")
    except Exception as e:  # noqa: BLE001
        out["action_prune_error"] = f"{type(e).__name__}: {e}"[:300]


def _follow_ups(settings: Settings, out: dict[str, Any], echo: Callable[[str], None]) -> None:
    """Cheap and local (no Claude): raise/close follow-up nudges. A failure never stops the tick."""
    try:
        from careeros.follow_ups import raise_follow_ups

        from careeros.follow_ups import raise_reach_outs

        from careeros.high_odds import raise_reach_first, scan_fresh

        from careeros.referral_first import tick as referral_first

        added = (raise_follow_ups(settings) + raise_reach_outs(settings) + raise_reach_first(settings)
                 + referral_first(settings))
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


def _reindex(settings: Settings, out: dict[str, Any]) -> None:
    """Sync data/careeros.db (the jobs table other tools read) every tick, not only while `careeros ui` runs: it
    went stale from 2026-11-16 and showed no application since. Incremental, ~0.4 s. Never stops the tick."""
    try:
        from careeros.ui.index import Index

        ix = Index(settings)
        try:
            res = ix.sync()
        finally:
            ix.close()
        out["index"] = {k: len(v) if isinstance(v, list) else v for k, v in res.items()}
    except Exception as e:  # noqa: BLE001
        out["index_error"] = f"{type(e).__name__}: {e}"[:300]


POST_APPLY_KINDS = ("scout", "inbox_sync")


def _post_apply(rs: RunStore) -> list[str] | None:
    """Job ids from `data/runs/post_apply.json` (written by a batch that submitted), None when absent."""
    got = _read(rs.dir / "post_apply.json")
    return list(got.get("job_ids") or []) if got else None


def _notify(settings: Settings, out: dict[str, Any], echo: Callable[[str], None], now: datetime) -> None:
    """Daily email digest to self (REQ-155). A failure is logged in the tick result and retried next tick."""
    try:
        from careeros.notify import deadline_urgents, maybe_send_digest

        out["deadline_urgent"] = deadline_urgents(settings, now.astimezone().date(), hm=now.astimezone().strftime("%H:%M"))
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
    try:  # freelance lead digest (config/freelance.yaml: enabled)
        from careeros.freelance import maybe_daily

        out["freelance"] = maybe_daily(settings, now.astimezone().replace(tzinfo=None))
    except Exception as e:  # noqa: BLE001
        out["freelance"] = f"error: {type(e).__name__}: {e}"[:300]
    try:  # whole-process retro: daily + every telemetry.retro_every applications (file + trend, no Action Items)
        from careeros.retro import maybe_retro

        out["retro"] = maybe_retro(settings, now.astimezone().replace(tzinfo=None))
    except Exception as e:  # noqa: BLE001
        out["retro"] = f"error: {type(e).__name__}: {e}"[:300]


def tick(settings: Settings, *, now: datetime | None = None, clock: Callable[[], datetime] | None = None,
         actions: dict[str, Action] | None = None, dry_run: bool = False,
         echo: Callable[[str], None] = lambda s: None, push=None) -> dict[str, Any]:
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
    post_apply = _post_apply(rs)
    if post_apply is not None and not paused:  # a batch just submitted: inbox-sync + scout run now (if enabled)
        decisions = [Decision(d.kind, "run", now) if d.kind in POST_APPLY_KINDS and d.action == "not_due" else d
                     for d in decisions]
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
                                 last_detail=(f"{d.detail}; " if d.detail.startswith(WOKE) else "") + detail)
        if post_apply is not None and not paused:
            out["post_apply"] = post_apply
            # keep the flag until each enabled post-apply kind ran (busy, quiet hours, missed: next tick retries)
            ran = {k for k, r in out["results"].items() if r.get("status") != "busy"}
            if all(d.kind in ran or d.action == "disabled" for d in decisions if d.kind in POST_APPLY_KINDS):
                (rs.dir / "post_apply.json").unlink(missing_ok=True)
        try:  # pause alert + watchdog (runs/guard.py); never stops the tick
            g = guard.check(settings, state, out["results"], now, apply_enabled=cfg.jobs["apply"].enabled,
                            pause=rs.pause_state(now), push=push)
            out["guard"] = {"causes": sorted(g.get("causes") or {}), "watchdog": g.get("watchdog")}
        except Exception as e:  # noqa: BLE001
            out["guard_error"] = f"{type(e).__name__}: {e}"[:300]
        _follow_ups(settings, out, echo)
        _tidy_apply_tabs(settings, out, echo)
        _prune_actions(settings, state, now, out, echo)
        _watch(settings, out, echo)
        _reindex(settings, out)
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
            if (results.get("apply") or {}).get("status") == "ok":  # re-arms the watchdog like a slot that applied
                state = load_state(rs)
                guard.record_apply(state, "ok", now)
                _write(rs.dir / "schedule.json", state)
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
            "paused": rs.pause_state(now), "guard": guard.overview(state)}
