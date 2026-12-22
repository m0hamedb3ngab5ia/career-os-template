"""`run_batch`: execute_run plus the policies around it. The CLI and the scheduler call this, not the loop.

- retry: a job that failed on its own (failures.JOB_FAILURES) is retried once in a later run (it gets the
  ranking's retry bonus); when it reaches `runs.retry.max_attempts` it becomes an Action Item (deduped) and
  runs leave it alone. Its status never changes.
- prepare runs: the company gate is checked before each call (a blocked job is passed over, not skipped: the
  skill would record the deferral itself), and with `runs.prepare.stop_at_daily_cap` the run stops once the jobs
  ready to submit (queued) reach today's daily apply cap: preparing more than can be sent today is wasted work.
- board check (gap 10): batch prepare runs check each job is still on its Greenhouse/Ashby/Lever board just before
  it takes a slot; gone = `skipped` (`closed:` note), unreachable = carry on (`board_check` below).
- usage limit: with `runs.on_usage_limit: pause` a run that stops on usage_limit also pauses all runs (the same
  pause as `careeros run pause`) until the candidate runs `careeros run resume`; `stop` (Recommended) only stops.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable

from careeros.config import Settings
from careeros.runs.config import Budget, RunsConfig, load_runs_config
from careeros.runs.failures import JOB_FAILURES, Failures
from careeros.runs.policy import current_cap, load_prepare_config, load_retry_config
from careeros.runs.runner import SKILLS, execute_run
from careeros.runs.store import RunStore
from careeros.store import Store

READY = ("queued", "prepared")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def gate_check(settings: Settings, warnings: list[str] | None = None,
               echo: Callable[[str], None] = lambda s: None) -> Callable[[dict[str, Any]], str | None]:
    """Company gate before each prepare call. A deferral (company_cap, cooldown) only passes the job over (it
    competes again later); any other block (closed, not_similar, already_applied, ...) is a verdict and the job is
    recorded `skipped` with a note `company <reason>: <detail>`, as prepare-job would. Also warns (never blocks)
    when the company still has unscored `found` jobs: the fit-first slot ranking can't see them yet."""
    from careeros.company_policy import DEFERRED_REASONS, Policy, gate, load_records
    from careeros.tracker import set_status_both

    policy = Policy.from_settings(settings)
    warned: set[str] = set()

    def check(item: dict[str, Any]) -> str | None:
        records = load_records(settings)
        try:
            g = gate(item["job_id"], records=records, policy=policy)
        except KeyError:
            return None
        key = policy.company_key(g["company"])
        if key not in warned and g["allowed"]:
            unscored = [r.job_id for r in records if r.status == "found" and r.fit is None
                        and r.job_id != item["job_id"] and policy.company_key(r.company) == key]
            if unscored:
                warned.add(key)
                msg = (f"warning: {g['company']} still has {len(unscored)} unscored found job(s) "
                       f"({', '.join(unscored[:5])}); fit-first slots can't rank them yet: run `careeros run score` "
                       "to completion first if you want that")
                if warnings is not None:
                    warnings.append(msg)
                echo(f"    {msg}")
        if g["allowed"]:
            return None
        if g["reason"] not in DEFERRED_REASONS:
            set_status_both(settings, item["job_id"], "skipped", f"company {g['reason']}: {g['detail']}"[:200])
        return f"company gate: {g['reason']} ({g['detail']})"

    return check


def _free_held_jobs(settings: Settings, warnings: list[str], echo: Callable[[str], None]) -> None:
    """Before a prepare run: jobs held for a reason that is gone compete again (a company slot that opened, an
    injection flag today's scan no longer raises). Nobody has to run a command for it. Never stops the run."""
    from careeros.company_policy import requeue

    for what, free in (("company slot open again", lambda: [r["job_id"] for r in requeue(settings)[0]]),
                       ("injection flag lifted", Store(settings).rescan_injections)):
        try:
            if ids := free():
                echo(f"    {what}: {', '.join(ids)}")
        except Exception as e:  # noqa: BLE001 - a locked tracker must not cost the night's prepare run
            warnings.append(f"warning: check for '{what}' failed: {type(e).__name__}: {e}"[:300])


def _skip_too_senior(settings: Settings, warnings: list[str], echo: Callable[[str], None]) -> None:
    """Before a prepare run: check scored jobs against today's years-of-experience rule, so one scored before the
    filter learned a wording is never prepared. score.json is kept, and a skip the user undid is never repeated."""
    from careeros.hard_filters import max_years, min_years_required
    from careeros.tracker import set_status_both

    store, cap = Store(settings), max_years(settings)
    code = f"yoe_gt_{cap}"
    for jid in store.iter_job_ids():
        try:
            st = store._read(jid, "status.json") or {}
            if st.get("status") != "scored" or any(
                    h.get("status") == "skipped" and "yoe_gt_" in str(h.get("note")) for h in st.get("history") or []):
                continue
            yrs = min_years_required((store._read(jid, "posting.json") or {}).get("description_text") or "")
            if yrs is not None and yrs > cap:
                set_status_both(settings, jid, "skipped", f"{code} (asks for {yrs}+ years, checked before prepare)")
                echo(f"    {jid}: asks for {yrs}+ years, skipped")
        except Exception as e:  # noqa: BLE001 - one bad job must not cost the night's prepare run
            warnings.append(f"warning: years check failed for {jid}: {type(e).__name__}: {e}"[:300])


GONE_NOTE = "closed: gone from its {ats} board {slug} (checked before prepare)"


def board_job_ids(ats: str, slug: str) -> set[str] | None:
    """The ats_job_ids a Greenhouse/Ashby/Lever board lists now; None for any other ATS. Network errors raise."""
    from careeros.scout import ADAPTERS

    if ats not in ("greenhouse", "ashby", "lever"):
        return None
    return {str(p.ats_job_id) for p in ADAPTERS[ats]().fetch({"slug": slug, "company": ""}) if p.ats_job_id}


def board_check(settings: Settings, warnings: list[str]) -> tuple[Callable[[dict[str, Any]], str | None], dict[str, Any]]:
    """Gap 10: just before a job takes a prepare slot, check its posting is still on its board (one fetch per
    board per run). Gone -> `skipped` with a `closed:` note and the slot goes to the next job. Unreachable board,
    unknown ATS, no slug, an EU-hosted board, an empty listing or an id Simplify could not read -> carry on: skip only when certain.
    A closed skip the user undid is never repeated. Returns (pre_attempt check, telemetry counts)."""
    from careeros.tracker import set_status_both

    store, boards = Store(settings), {}
    stats: dict[str, Any] = {"checked": 0, "gone": 0, "unknown": 0, "gone_pct": 0.0}  # live: run.json holds it

    def check(item: dict[str, Any]) -> str | None:
        stats["checked"] += 1
        try:
            return _check(item)
        finally:
            stats["gone_pct"] = round(100 * stats["gone"] / stats["checked"], 1)

    def _check(item: dict[str, Any]) -> str | None:
        jid = item["job_id"]
        p = store._read(jid, "posting.json") or {}
        hist = (store._read(jid, "status.json") or {}).get("history") or []
        ats, slug, aid = p.get("ats") or "", p.get("source_slug") or "", str(p.get("ats_job_id") or "")
        raw = p.get("raw") or {}
        eu = ".eu." in str(p.get("url") or "")  # EU boards: the adapters read the US API, a miss there proves nothing
        if (eu or not (ats and slug and aid) or aid == str(raw.get("simplify_id") or "")
                or any(h.get("status") == "skipped" and "checked before prepare" in str(h.get("note"))
                       and str(h.get("note")).startswith("closed:") for h in hist)):
            stats["unknown"] += 1
            return None
        key = (ats, slug)
        if key not in boards:
            try:
                boards[key] = board_job_ids(ats, slug) or None  # empty listing: a glitch, not proof
            except Exception as e:  # noqa: BLE001 - a network error never blocks preparing
                boards[key] = None
                warnings.append(f"warning: board check failed for {ats}/{slug}: {type(e).__name__}: {e}"[:300])
        if boards[key] is None:
            stats["unknown"] += 1
            return None
        if aid in boards[key]:
            return None
        stats["gone"] += 1
        set_status_both(settings, jid, "skipped", GONE_NOTE.format(ats=ats, slug=slug)[:200])
        return f"posting gone from its {ats} board"

    return check, stats


def _selectable(settings: Settings, kind: str, job_id: str) -> bool:
    from careeros import untrusted
    from careeros.runs.runner import eligibility, prepared_ok

    store = Store(settings)
    score = store._read(job_id, "score.json") or {}
    return eligibility(kind, store.get_status(job_id) or "found", (store.job_dir(job_id) / "score.json").exists(),
                       score, prepared_ok(settings, store, job_id, kind), injection=untrusted.blocked(store.load_flags(job_id))) is None


def daily_cap_stop(settings: Settings) -> Callable[..., tuple[str, str] | None]:
    def check(inflight: int = 0) -> tuple[str, str] | None:  # runs.parallel.prepare: jobs in flight will be ready
        cap = current_cap(settings)
        store = Store(settings)
        ready = sum(1 for j in store.iter_job_ids() if store.get_status(j) in READY)
        ready += inflight
        if ready >= cap["remaining"]:
            return "daily_cap", (f"{ready} application(s) ready to submit; today's cap leaves {cap['remaining']} "
                                 f"({cap['applied']}/{cap['cap']} sent)")
        return None

    return check


# The human `what` of the Action Item a failed run leaves; the run id and CLI hint go to its `detail`.
FAILED_WHAT = {k: f"Automation couldn't {v} for this job: retry or finish it by hand" for k, v in
               {"score": "score", "prepare": "prepare documents", "apply": "fill the application"}.items()}


def pause_after_usage_limit(settings: Settings, cfg: RunsConfig, run: dict[str, Any], at: datetime) -> bool:
    """`runs.on_usage_limit: pause`: a run that stopped on the usage limit pauses every later run until resumed."""
    if cfg.on_usage_limit != "pause" or run.get("stop_reason") != "usage_limit" or run.get("dry_run"):
        return False
    rs = RunStore(settings)
    rs.set_pause(None, "usage limit reached (runs.on_usage_limit: pause); `careeros run resume` when it resets", at)
    rs.log(run["id"], "runs paused until `careeros run resume` (runs.on_usage_limit: pause)")
    return True


def reset_failures(settings: Settings, kind: str, job_id: str) -> dict[str, Any]:
    """`careeros run reset-failures`: clear the job's failure count for `kind` (runs pick it up again) and mark
    done the open out-of-retries Action Items this module added for it. {kind, job_id, cleared, resolved: [ids]}."""
    from careeros.tracker import Tracker

    if kind not in SKILLS:
        raise ValueError(f"unknown run kind {kind!r}; use {', '.join(SKILLS)}")
    cleared = Failures(RunStore(settings)).clear(kind, job_id)
    prefix = f"careeros run: /{SKILLS[kind]} failed "
    resolved: list[str] = []
    try:
        tr = Tracker(settings=settings)
        for item in tr.list_action_items(open_only=True):
            # the prose sits in Detail since `what` became human; older items carry it in "What to do"
            if str(item.get("JobID") or "") == job_id \
                    and any(str(item.get(k) or "").startswith(prefix) for k in ("Detail", "What to do")) \
                    and tr.mark_action_done(str(item["ID"])) is not False:
                resolved.append(str(item["ID"]))
    except Exception:  # noqa: BLE001 - a locked or missing tracker must not undo the reset
        pass
    return {"kind": kind, "job_id": job_id, "cleared": cleared, "resolved": resolved}


def run_batch(settings: Settings, kind: str, budget: Budget, *, cfg: RunsConfig | None = None,
              trigger: str = "manual", dry_run: bool = False, invoke=None, doctor=None,
              now: Callable[[], datetime] = _utcnow, clock: Callable[[], float] = time.monotonic, cancel=None,
              echo: Callable[[str], None] = lambda s: None, job_ids: list[str] | None = None,
              force: bool = False, run_id: str | None = None, force_tailor: bool = False) -> dict[str, Any]:
    """`job_ids`: run only those jobs (`careeros run <kind> --job <id>`); `force` reruns a done job. `apply`
    always needs `job_ids` (one explicit job): applications never run in bulk. JobNotRunnable / ValueError
    before anything is ranked, locked or called."""
    from careeros.tracker import add_action

    if kind == "apply" and not job_ids:
        raise ValueError("run apply needs --job <id>: applications never run in bulk")
    if force and not job_ids:
        raise ValueError("--force needs --job <id>: a batch never reruns finished jobs")
    if kind in ("apply", "prepare") and not dry_run:  # REQ-103/143: NotReady (CLI exit 7, API 409) first
        from careeros.readiness import PREPARE_GATE, require_ready
        require_ready(settings.root, only=PREPARE_GATE if kind == "prepare" else None)
    cfg = cfg or load_runs_config(settings)
    retry = load_retry_config(cfg.raw)
    fails = Failures(RunStore(settings))
    done_now: list[int] = []  # score: launches counted toward per_day (set below)
    max_attempts = retry["max_attempts"]

    def after(att: dict[str, Any]) -> None:
        jid, outcome = att["job_id"], att["outcome"]
        if outcome == "prefiltered" and done_now:  # decided in code, no session: gives back its per_day slot
            done_now[0] -= 1
            return
        if outcome == "ok":
            fails.clear(kind, jid)
            return
        if outcome not in JOB_FAILURES:
            return
        n = fails.record(kind, jid, outcome, att.get("detail") or "", att["run_id"], now())
        if retry["action_item"] and n < max_attempts and not _selectable(settings, kind, jid):
            # the failed call left files that make the job ineligible (e.g. a passing prepare.json with the
            # status never recorded): no run can retry it, so hand it over now
            detail = (f"careeros run: /{SKILLS[kind]} failed on job {jid} ({outcome}: "
                      f"{(att.get('detail') or '')[:120]}) and left it where no run picks it up again "
                      f"(see `careeros run show {att['run_id']}`)")
            add_action(settings, FAILED_WHAT.get(kind, "Automation couldn't finish this job: retry or finish it by hand"), "other", job_id=jid, priority="M", needs="laptop", dedupe=True,
                       detail=detail)
            echo(f"    {jid}: not selectable after the failure -> Action Item")
            return
        if n >= max_attempts and retry["action_item"]:
            detail = (f"careeros run: /{SKILLS[kind]} failed {n} times on job {jid} ({outcome}: "
                      f"{(att.get('detail') or '')[:120]}); see `careeros run show {att['run_id']}`")
            add_action(settings, FAILED_WHAT.get(kind, "Automation couldn't finish this job: retry or finish it by hand"), "other", job_id=jid, priority="M", needs="laptop", dedupe=True,
                       detail=detail)
            echo(f"    {jid}: out of retries -> Action Item")

    extra_stop = None
    pre_attempt = None
    board_stats: dict[str, Any] | None = None
    warnings: list[str] = []
    if kind in ("prepare", "apply"):
        pre_attempt = gate_check(settings, warnings, echo)
    if kind == "prepare":
        if not job_ids and not dry_run:
            _free_held_jobs(settings, warnings, echo)
            _skip_too_senior(settings, warnings, echo)
            # ponytail: the fetch runs inside the runner's mutex (pre_attempt), so with parallel prepare a slow board
            # (20 s timeout, 1 retry) delays other workers' status writes once per board per run; move it out if that bites
            on_board, board_stats = board_check(settings, warnings)
            gate = pre_attempt

            def pre_attempt(item: dict[str, Any]) -> str | None:  # noqa: F811 - company gate first, then the board
                return gate(item) or on_board(item)
        if load_prepare_config(cfg.raw)["stop_at_daily_cap"]:
            extra_stop = daily_cap_stop(settings)
    daily = kind == "score" and not job_ids  # REQ-135: --job / Score now neither count nor stop at the caps
    if daily:
        from dataclasses import replace

        from careeros.runs.scoring import DEFAULT_SCORING, avg_attempt_s, scored_today

        scfg, past = cfg.scoring or DEFAULT_SCORING, RunStore(settings).list_runs("score")
        left = max(0, scfg["per_day"] - scored_today(past, now()))
        budget = replace(budget, max_jobs=min(budget.max_jobs, scfg["per_scan"]))
        done_now.append(0)

        def pre_attempt(item: dict[str, Any]) -> str | None:  # noqa: F811 - counts launches toward per_day, so
            done_now[0] += 1  # jobs still in flight count too (runs.parallel.score); a locked job counts as well
            return None

        def extra_stop(inflight: int = 0) -> tuple[str, str] | None:
            if done_now[0] >= left:
                return "daily_cap", f"daily scoring limit reached ({scfg['per_day']}); next run tomorrow"
            return None
    run = execute_run(settings, kind, budget, cfg=cfg, trigger=trigger, dry_run=dry_run, invoke=invoke,
                      doctor=doctor, now=now, clock=clock, cancel=cancel, echo=echo,
                      retry_ids=fails.retry_ids(kind, max_attempts), skip_ids=fails.exhausted(kind, max_attempts),
                      extra_stop=extra_stop, after_attempt=after, pre_attempt=pre_attempt,
                      run_fields={"daily_scoring": True} if daily else  # saved even if the run raises
                      ({"board_check": board_stats} if board_stats is not None else None),
                      finalize=lambda r: pause_after_usage_limit(settings, cfg, r, now()),
                      job_ids=job_ids, force=force, run_id=run_id, force_tailor=force_tailor)
    if daily and dry_run:
        take = min(len(run["selected"]), left)
        avg = avg_attempt_s(past)
        run["selected"] = run["selected"][:take]
        run["scoring"] = {"queue": run["candidates"], "per_scan": scfg["per_scan"], "per_day": scfg["per_day"],
                          "left_today": left, "take": take,
                          "eta_minutes": None if avg is None else round(take * avg / 60)}
    if not dry_run:
        run["warnings"] = warnings
        rs = RunStore(settings)
        rs.save_run(run)
        for w in warnings:
            rs.log(run["id"], w)
    return run


def run_skill(settings: Settings, kind: str, skill: str, *, mcp_servers: list[str] | None = None,
              allowed_tools_extra: list[str] | None = None, trigger: str = "manual", invoke=None, doctor=None,
              now: Callable[[], datetime] = _utcnow, cancel=None,
              echo: Callable[[str], None] = lambda s: None, run_id: str | None = None,
              lock: str | None = None) -> dict[str, Any]:
    """One headless call of a skill that is not about a single job (the scheduled inbox_sync). Same runner lock,
    pause, doctor preflight and run records as a batch; `mcp_servers` must be logged in (auth_required if not).
    `lock` = an own lock (data/runs/<lock>.lock) instead of the runner lock: runs beside a batch, waits its turn
    behind a holder of the same lock (résumé review/edit). Stop reason: completed, a hard stop (usage_limit, auth_required, permission_denied, timeout, cancelled),
    paused, doctor_failed, or error (the call failed any other way)."""
    import os
    import uuid
    from dataclasses import replace

    from careeros.runs import locks
    from careeros.runs.headless import build_command, classify, parse_result_line
    from careeros.runs.headless import invoke as default_invoke
    from careeros.runs.runner import RunBusy, close_run, default_doctor
    from careeros.runs.store import iso

    base = load_runs_config(settings)
    cfg = replace(base, required_mcp_servers=list(dict.fromkeys([*base.required_mcp_servers, *(mcp_servers or [])])),
                  allowed_tools=list(dict.fromkeys([*base.allowed_tools, *(allowed_tools_extra or [])])))
    if invoke is None:
        def invoke(cmd, cwd, env, timeout_s, stream_path):  # noqa: E306
            return default_invoke(cmd, cwd, env, timeout_s, stream_path, cancel=cancel)
    if doctor is None and cfg.preflight_doctor:
        doctor = default_doctor
    rs = RunStore(settings)
    start = now()
    timeout_s = float(cfg.job_timeout_minutes.get(kind, 20)) * 60
    rid = run_id or f"{start.astimezone().strftime('%Y%m%d-%H%M%S')}-{kind}-{uuid.uuid4().hex[:4]}"
    lock_path = rs.dir / f"{lock}.lock" if lock else rs.runner_lock_path
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lk = locks.acquire_waiting(lock_path, owner=f"run:{rid}", ttl_seconds=timeout_s + 600,
                                   wait_s=timeout_s + 600 if lock else 0, pid=os.getpid(), now=start,
                                   note=f"{kind} ({trigger})")
    except locks.LockBusy as e:
        raise RunBusy(e.holder) from None
    try:
        run = rs.new_run(kind, trigger, {"preset": None, "max_jobs": 1, "max_minutes": timeout_s / 60}, start,
                         run_id=rid, dry_run=False, cmd=build_command(cfg, f"/{skill}", kind=kind),
                         counters={"candidates": 1, "attempted": 0, "ok": 0, "failed": 0, "locked": 0, "gated": 0},
                         **({"lock": lock} if lock else {}))
    except BaseException:
        locks.release(lock_path, lk.token)
        raise
    status, stop, detail = "done", "completed", ""
    try:
        pause = rs.pause_state(start)
        fails = [] if pause else (doctor(settings.root) if doctor else [])
        if pause:
            stop, detail = "paused", f"paused ({pause.get('reason') or 'careeros run pause'})"
        elif fails:
            stop, detail = "doctor_failed", "; ".join(fails)[:500]
        else:
            n, stream_path = rs.next_attempt(rid)
            sid = str(uuid.uuid4())
            env = {**os.environ, "CAREEROS_RUN_ID": rid, "CAREEROS_ROOT": str(settings.root)}
            t0 = now()
            echo(f"[{n}] {kind}: /{skill}")
            res = invoke(build_command(cfg, f"/{skill}", session_id=sid, kind=kind), str(settings.root), env, timeout_s,
                         stream_path)
            outcome, detail = classify(res, cfg, kind, "")
            run["counters"]["attempted"] = 1
            run["counters"]["ok" if outcome == "ok" else "failed"] = 1
            att = {"n": n, "run_id": rid, "job_id": None, "stage": kind, "session_id": res.session_id or sid,
                   "outcome": outcome, "detail": detail,
                   "result": parse_result_line(res.result_text) if res.saw_result else None,
                   "started_at": iso(t0), "ended_at": iso(now()), "duration_s": round(res.duration_s, 1),
                   "stream": f"attempts/{n:03d}.stream.jsonl", "headless": res.summary()}
            rs.save_attempt(rid, att)
            run["attempts"].append(n)
            rs.log(rid, f"attempt {n} {kind} -> {outcome}" + (f": {detail}" if detail else ""))
            if outcome != "ok":
                stop = outcome if outcome in ("usage_limit", "auth_required", "permission_denied", "timeout",
                                              "cancelled") else "error"
    except BaseException as e:
        status, stop, detail = "failed", "error", f"{type(e).__name__}: {e}"[:500]
        raise
    finally:
        end = now()
        run.update(status=status, stop_reason=stop, detail=detail, ended_at=iso(end),
                   duration_s=round((end - start).total_seconds(), 1))
        # under the lock: no run starts unpaused in between
        close_run(rs, run, lambda r: pause_after_usage_limit(settings, cfg, r, now()),
                  lambda: locks.release(lock_path, lk.token))
    return run
