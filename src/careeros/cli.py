from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

from careeros import pay
from careeros.bootstrap import EDIT_HINTS, InitError, copy_examples, link_private
from careeros.config import ConfigError, Settings, SetupError, find_repo_root, get_settings
from careeros.models import ACTION_NEEDS, ACTION_TYPES, CHANNELS, STATUSES, TrackerRow
from careeros.outreach import OutreachPolicy, check_contacts, manual_action_text, mark_contact
from careeros.scout import run_scout
from careeros.store import Store
from careeros.tracker import Tracker, parse_field_args


def _settings(args: argparse.Namespace) -> Settings:
    return get_settings(Path(args.root)) if getattr(args, "root", None) else get_settings()


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve() if getattr(args, "root", None) else find_repo_root()
    try:
        rep = link_private(root, Path(args.link)) if args.link else copy_examples(root)
    except InitError as e:
        print(f"init: {e}", file=sys.stderr)
        return 1
    for line in rep.lines():
        print(line)
    if args.link:
        print(f"\nprofile/ and config/ now live in {Path(args.link).expanduser().resolve()} (keep that repo private).")
        return 0
    if any(what == "copied" for _, what in rep.actions):
        print("\nExample candidate \"Alex Example\" copied. Replace it with your own data (lines marked # INSERT):")
        for path, what in EDIT_HINTS:
            print(f"  {path:<34} {what}")
        print("\nThen run `careeros doctor` until it shows no FAIL (walkthrough: docs/GETTING_STARTED.md).")
        print("Optional: personal notes for Claude in CLAUDE.local.md (gitignored). Then: careeros scout --sync")
    else:
        print("\nnothing copied; existing profile/ and config/ left untouched")
    return 0


def cmd_view(args: argparse.Namespace) -> int:
    from careeros import view

    path = view.write(_settings(args).root)
    print(path)
    if args.open:
        import subprocess
        subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", str(path)], check=False)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Setup checklist (see careeros.doctor). Exit 1 on any FAIL. Needs no setup itself."""
    from careeros.doctor import PASS, WARN, Check, exit_code, format_report, run_doctor

    try:
        root = Path(args.root).resolve() if getattr(args, "root", None) else find_repo_root()
    except FileNotFoundError as e:
        print(f"  FAIL  setup                  {e}")
        return 1
    from careeros.readiness import items as readiness_items

    checks = run_doctor(root)
    # REQ-102: the readiness must-haves doctor itself does not check; WARN, not FAIL (score/prepare still run)
    checks += [Check(PASS if i["done"] else WARN, "readiness", i["label"] + ("" if i["done"] else ": apply blocked"))
               for i in readiness_items(root, checks=list(checks)) if i["must"] and i["id"] in ("master_resume", "legal_answers",
                                                                          "salary_answer", "master_synced")]
    out = format_report(checks, quiet=args.quiet, root=root)
    if out:
        print(out)
    return exit_code(checks)


def _not_ready(e: Exception) -> int:
    """REQ-103: an apply path refused while a readiness must-have is open (exit 7)."""
    print(f"{e}; nothing ran. Fix them: careeros doctor (or the Profile page)", file=sys.stderr)
    return 7


def _ready_guard(s) -> int | None:
    from careeros.readiness import NotReady, require_ready
    try:
        require_ready(s.root)
    except NotReady as e:
        return _not_ready(e)
    return None


def _pipeline_busy(e: Exception) -> int:
    print(f"{e}. Nothing was changed.", file=sys.stderr)
    return 6


def _announce_wait(holder: dict, wait_s: float) -> None:
    print(f"waiting up to {wait_s:.0f}s for {holder.get('owner')} ({holder.get('note') or '-'})…", flush=True)


def cmd_scout(args: argparse.Namespace) -> int:
    """Holds the pipeline lock (data/runs/runner.lock) so it never writes while a batch reads; exit 6 = busy."""
    from careeros.runs import locks

    s = _settings(args)
    try:
        with locks.pipeline_lock(s, "cli:scout", note="scout", on_wait=_announce_wait):
            return _scout(s, args)
    except locks.PipelineBusy as e:
        return _pipeline_busy(e)


def _scout(s: Settings, args: argparse.Namespace) -> int:
    store = Store(s)
    summary = run_scout(s, store, only=args.only)
    t = summary.totals
    print()
    print(f"scout done: fetched={t['fetched']} new={t['new']} stored={t['stored']} "
          f"filtered(title={t['filtered_title']} location={t['filtered_location']} blocklist={t['filtered_blocklist']} "
          f"flagged={t['filtered_flagged']} ghost={t['filtered_ghost']} "
          f"work_mode={t['filtered_work_mode']} age={t['filtered_age']})")
    if summary.bad_slugs:
        print("\nbad slugs (404) — fix in config/companies.yaml:")
        for b in summary.bad_slugs:
            print(f"  - {b.company}: {b.ats}/{b.slug}")
    if summary.errors:
        print("\nerrors:")
        for b in summary.errors:
            print(f"  - {b.company}: {b.error}")
    if args.sync and t["stored"]:
        from careeros.scout import sync_to_tracker

        print(f"tracker: {sync_to_tracker(s, store, summary)}")
    return 0


def cmd_tracker_init(args: argparse.Namespace) -> int:
    s = _settings(args)
    tr = Tracker(settings=s)
    existed = tr.path.exists()
    tr.init(force=args.force)
    print(f"{'exists' if existed and not args.force else 'created'}: {tr.path}")
    return 0


def cmd_tracker_sync(args: argparse.Namespace) -> int:
    from careeros.tracker import sync_all

    out = sync_all(_settings(args))
    pend = out["pending"]
    print(f"synced {out['synced']} jobs -> {out['path']}" + (f" ({pend} ops queued, file locked)" if pend else ""))
    return 0


def cmd_tracker_contacts(args: argparse.Namespace) -> int:
    """Contacts sheet = every outreach.json: reached or not, email delivered/bounced/held, follow-up due."""
    from careeros.follow_ups import contact_rows
    s = _settings(args)
    rows = contact_rows(Store(s), s)
    Tracker(settings=s).sync_contacts(rows)
    print(f"contacts sheet: {len(rows)} rows synced")
    return 0


def cmd_tracker_flush(args: argparse.Namespace) -> int:
    tr = Tracker(settings=_settings(args))
    print(f"flushed {tr.flush_pending()} queued ops; {tr.pending_count()} remaining")
    return 0


def cmd_tracker_applied_count(args: argparse.Namespace) -> int:
    """Applications (DateApplied within --days) to <company>, or to all companies when omitted; 0 without a tracker."""
    tr = Tracker(settings=_settings(args))
    print(tr.applied_count(args.company, days=args.days) if tr.path.exists() else 0)
    return 0


def cmd_tracker_show(args: argparse.Namespace) -> int:
    """One Jobs row as JSON (header -> value), or `null` when there is no tracker or no such row."""
    tr = Tracker(settings=_settings(args))
    row = tr.get_job(args.job_id) if tr.path.exists() else None
    print(json.dumps(row, default=str))
    return 0


def cmd_tracker_upsert(args: argparse.Namespace) -> int:
    try:
        data = parse_field_args(args.field or [])
    except ValueError as e:
        print(f"tracker upsert: {e}", file=sys.stderr)
        return 2
    if not data:
        print("tracker upsert: give at least one --field key=value", file=sys.stderr)
        return 2
    s = _settings(args)
    if "status" in data and (locked := _job_lock_guard(s, args.job_id, args)) is not None:
        return locked
    if "status" in data:  # keep status.json in step, or the next `tracker sync` reverts the row
        store = Store(s)
        if store.exists(args.job_id):
            store.set_status(args.job_id, data["status"], "via tracker upsert")
    tr = Tracker(settings=s)
    res = tr.upsert_job({"job_id": args.job_id, **data})
    print(f"{args.job_id}: {res} ({', '.join(sorted(data))})")
    return 0


def cmd_jobs_recredit(args: argparse.Namespace) -> int:
    """Credit missing skills the profile evidences (match.synonyms / match.implies) on low-fit skips; dry run
    unless --write."""
    from careeros.skill_evidence import recredit

    rows = recredit(_settings(args), min_fit=args.min_fit, write=args.write, job_ids=args.job_ids or None)
    flips = [r for r in rows if r["old_decision"] != r["decision"]]
    if args.json:
        print(json.dumps({"jobs": rows, "flipped": len(flips), "written": args.write}, indent=2))
        return 0
    for r in rows:
        why = ", ".join(f"{k} <- {v}" for k, v in r["credited"].items()) or "current thresholds"
        print(f"{r['job_id']}: fit {r['old_fit']} -> {r['fit']}, {r['old_decision']} -> {r['decision']}; {why}")
    print(f"{sum(bool(r['credited']) for r in rows)} gain evidenced skills; {len(flips)} flip to prepare"
          + ("" if args.write else " (dry run; --write to save)"))
    return 0


def cmd_jobs_list(args: argparse.Namespace) -> int:
    s = _settings(args)
    store = Store(s)
    wanted = args.status or []
    jobs = store.list_jobs(wanted[0] if len(wanted) == 1 else None)
    if len(wanted) > 1:
        jobs = [j for j in jobs if j["status"] in wanted]
    if getattr(args, "order", None) == "urgent":
        from careeros.company_policy import Policy, load_records, order_jobs

        jobs = order_jobs(jobs, records=load_records(s, store=store), policy=Policy.from_settings(s))
    money: dict[str, str] = {}
    if pay.enabled(s):  # rank by pay: default order is fit x pay; `--order urgent` keeps deadlines first
        posts = {j["job_id"]: store._read(j["job_id"], "posting.json") or {} for j in jobs}
        money = {jid: pay.label(s, p) for jid, p in posts.items()}
        if getattr(args, "order", None) != "urgent":
            jobs = sorted(jobs, key=lambda j: (-pay.priority(s, posts[j["job_id"]], j["fit"]), j["job_id"]))
    if args.json:
        print(json.dumps([{**j, "pay": money[j["job_id"]]} if money else j for j in jobs], indent=2))
        return 0
    if not jobs:
        print("no jobs" + (f" with status={','.join(args.status)}" if args.status else ""))
        return 0
    head = f" {'pay':<13}" if money else ""
    print(f"{'id':<12} {'status':<13} {'fit':>3}{head} {'company':<20} {'title':<45} location")
    for j in jobs:
        fit = "" if j["fit"] is None else str(j["fit"])
        urgent = f"  URGENT closes {j['closes_at']}" if j.get("urgent") and j.get("closes_at") else (
            "  URGENT" if j.get("urgent") else "")
        cell = f" {money[j['job_id']]:<13}" if money else ""
        print(f"{j['job_id']:<12} {j['status']:<13} {fit:>3}{cell} {j['company'][:20]:<20} {j['title'][:45]:<45} "
              f"{j['location'][:30]}{urgent}")
    print(f"\n{len(jobs)} jobs")
    return 0


def cmd_job_add(args: argparse.Namespace) -> int:
    import json as _json

    from careeros import job_import as ji

    s = _settings(args)
    try:
        if args.from_alert:
            raw = sys.stdin.read() if args.from_alert == "-" else Path(args.from_alert).read_text(encoding="utf-8")
            rows = ji.add_alerts(s, _json.loads(raw))
        elif args.url:
            rows = [ji.add_url(s, args.url)]
        else:
            print("give a URL or --from-alert <file|->", file=sys.stderr)
            return 2
    except (ji.ImportError_, ValueError) as e:
        print(str(e), file=sys.stderr)
        return 1
    for r in rows:
        print(f"{r['status']:<8} {r.get('job_id', '-'):<12} {r.get('company', '')} - {r.get('title', r.get('reason', ''))}")
    return 0


def cmd_job_describe(args: argparse.Namespace) -> int:
    from careeros import job_import as ji

    text = sys.stdin.read() if args.text_file == "-" else Path(args.text_file).read_text(encoding="utf-8")
    try:
        r = ji.describe(_settings(args), args.job_id, text)
    except ji.ImportError_ as e:
        print(str(e), file=sys.stderr)
        return 1
    print(f"{r['status']:<8} {r['job_id']:<12} {r['company']} - {r['title']}")
    return 0


def cmd_job_show(args: argparse.Namespace) -> int:
    store = Store(_settings(args))
    p = store.load_posting(args.job_id)
    if not p:
        print(f"job {args.job_id} not found", file=sys.stderr)
        return 1
    print(f"{p.company} — {p.title}")
    print(f"id: {p.job_id}   status: {store.get_status(p.job_id) or 'found'}   ats: {p.ats}/{p.source_slug}")
    print(f"location: {p.location or '?'}   remote: {p.remote}   posted: {p.posted_at or '?'}")
    if p.salary_min or p.salary_max:
        print(f"salary: {p.salary_min} - {p.salary_max} {p.salary_currency or ''}")
    if p.departments:
        print(f"departments: {', '.join(p.departments)}")
    print(f"url: {p.url}")
    print(f"dir: {store.job_dir(p.job_id)}")
    sc = store.load_score(p.job_id)
    if sc:
        print(f"score: category={sc.category} fit={sc.fit} tier={sc.tier} fails={sc.hard_filter_fails}")
    if args.full:
        print("\n" + p.description_text)
    else:
        print("\n" + p.description_text[:800] + ("..." if len(p.description_text) > 800 else ""))
    from careeros.apply.snapshot import latest

    snap = latest(store.job_dir(p.job_id))
    if snap:
        print(f"submitted: {snap['frozen_at']} ({snap['reason']}) -> {snap['dir']}")
    log = store.read_log(p.job_id)
    if log:
        print("\nlog:\n" + log.rstrip())
    return 0


def _add_action(s: Settings, what: str, type: str, job_id: str = "", company: str = "", role: str = "",
                link: str = "", priority: str = "M", needs: str = "anytime", dedupe: bool = False,
                due: str | None = None, due_reason: str | None = None) -> str:
    from careeros.tracker import add_action

    return add_action(s, what, type, job_id=job_id, company=company, role=role, link=link, priority=priority,
                      needs=needs, dedupe=dedupe, due=due, due_reason=due_reason)


def cmd_action_add(args: argparse.Namespace) -> int:
    if "assessment" in args.what.lower() and not args.due:
        # assessment links expire (often 48-72h); an undated item never shows as urgent
        print("assessment action items need --due YYYY-MM-DD: the deadline from the email, its portal page "
              "or the link expiry; if truly none is found, email date + 2 days", file=sys.stderr)
        return 2
    print(_add_action(_settings(args), args.what, args.type, job_id=args.job or "", company=args.company or "",
                      role=args.role or "", link=args.link or "", priority=args.priority, needs=args.needs,
                      dedupe=getattr(args, "dedupe", False), due=args.due, due_reason=args.due_reason))
    return 0


SAFETY_HARD_EXIT = 3
GHOST_SKIP_EXIT = 4
COMPANY_BLOCKED_EXIT = 3


def _policy_inputs(s: Settings):
    from careeros.company_policy import Policy, load_records

    return Policy.from_settings(s), load_records(s)


def cmd_company_slots(args: argparse.Namespace) -> int:
    """Per-company slot use (cap window, reservations, cooldown) and how its candidate roles rank."""
    from careeros.company_policy import rank_candidates, slots

    policy, records = _policy_inputs(_settings(args))
    sl = slots(args.company, records=records, policy=policy)
    ranked = rank_candidates(args.company, records=records, policy=policy)
    if args.json:
        print(json.dumps({**sl, "candidates": ranked}, indent=2))
        return 0
    print(f"{args.company}: {sl['used']}/{sl['allowed']} used in {sl['window_days']} days "
          f"(submitted {sl['submitted']}, reserved {sl['reserved']}); {sl['remaining']} left"
          + (f"; cooldown until {sl['cooldown_until']}" if sl["cooldown_until"] else ""))
    for c in ranked:
        flag = "ALLOW" if c["allowed"] else "wait "
        extra = (" URGENT" if c["urgent"] else "") + (f" closes {c['closes_at']}" if c["closes_at"] else "")
        print(f"  {flag} {c['job_id']:<12} {c['status']:<12} {str(c['fit'] or ''):>3} {c['reason']:<12} "
              f"{(c['title'] or '')[:40]}{extra}")
    return 0


def cmd_company_gate(args: argparse.Namespace) -> int:
    """Exit 0 = may prepare/submit now, 3 = blocked (company_cap | cooldown | not_similar | closed |
    unscored | already_applied), 1 = unknown job. Read-only: the calling skill records the decision."""
    from careeros.company_policy import gate

    policy, records = _policy_inputs(_settings(args))
    try:
        g = gate(args.job_id, records=records, policy=policy)
    except KeyError:
        print(f"job {args.job_id} not found", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(g, indent=2))
    else:
        print(f"{args.job_id}: {'ALLOWED' if g['allowed'] else 'BLOCKED'} ({g['reason']}"
              + (", urgent" if g["urgent"] else "") + f") {g['detail']}")
    return 0 if g["allowed"] else COMPANY_BLOCKED_EXIT


def cmd_company_active(args: argparse.Namespace) -> int:
    """Other live applications at a company and the recruiter transparency note (inbox-sync)."""
    from careeros.company_policy import active_applications, transparency_note

    policy, records = _policy_inputs(_settings(args))
    act = active_applications(args.company, records=records, exclude_job=args.exclude, policy=policy)
    note = transparency_note(args.company, records=records, exclude_job=args.exclude, policy=policy)
    if args.json:
        print(json.dumps({"company": args.company, "active": act, "note": note}, indent=2))
    else:
        print(note or f"no other active applications at {args.company}")
    return 0


def cmd_company_find_board(args: argparse.Namespace) -> int:
    """Probe Greenhouse/Ashby/Lever for each company name; print `boards:` lines to paste."""
    from concurrent.futures import ThreadPoolExecutor

    from careeros.scout.find_board import find_board

    names = list(args.names)
    if args.file:
        names += [ln.strip() for ln in Path(args.file).read_text().splitlines() if ln.strip()]
    known = {str(b.get("company", "")).lower() for b in (_settings(args).boards or [])}
    todo = [n for n in dict.fromkeys(names) if n.lower() not in known]
    with ThreadPoolExecutor(8) as ex:
        hits = list(ex.map(find_board, todo))
    found = [h for h in hits if h]
    if args.json:
        print(json.dumps({"found": found, "missing": [n for n, h in zip(todo, hits) if not h],
                          "already": len(names) - len(todo)}, indent=2))
        return 0
    for h in found:
        print(f"  - {{company: {h['company']}, ats: {h['ats']}, slug: {h['slug']}}}   # {h['jobs']} jobs")
    print(f"# {len(found)} found, {len(todo) - len(found)} not on greenhouse/ashby/lever, "
          f"{len(names) - len(todo)} already in boards", file=sys.stderr)
    return 0


def cmd_company_requeue(args: argparse.Namespace) -> int:
    """Jobs skipped as `company_cap` / `cooldown` whose gate is open now -> status `scored` (re-run
    /prepare-job on them). Other skips, and deferred jobs whose posting retention pruned, are never touched."""
    from careeros.company_policy import requeue

    requeued, waiting = requeue(_settings(args), company=args.company, dry_run=args.dry_run)
    if args.json:
        print(json.dumps({"requeued": requeued, "still_deferred": waiting, "dry_run": args.dry_run}, indent=2))
        return 0
    verb = "would requeue" if args.dry_run else "requeued"
    for it in requeued:
        print(f"{verb} {it['job_id']} {it['company']} — {it['title']} (was {it['was']})"
              + (" URGENT" if it["urgent"] else "") + f"; next: /prepare-job data/jobs/{it['job_id']}")
    for it in waiting:
        print(f"still deferred {it['job_id']} {it['company']} — {it['title']}: {it['reason']}"
              + (f" until {it['until']}" if it["until"] else ""))
    if not requeued and not waiting:
        print("no deferred jobs")
    return 0


def _set_status_both(s: Settings, job_id: str, status: str, note: str) -> None:
    from careeros.tracker import set_status_both

    set_status_both(s, job_id, status, note)


def cmd_safety_check(args: argparse.Namespace) -> int:
    """Posting gate: scam + company risk + ghost checks -> data/jobs/<id>/safety.json with a verdict
    (pass | review | skip | block), every flag's reason code, evidence and timestamp, and a `runs` trail.
    Exit 0 = pass or review (review turns auto-submit off), 3 = block (Action Item `scam_suspected`,
    needs_review, company recorded in the registry), 4 = skip (dead posting, status skipped)."""
    from careeros.safety import registry
    from careeros.safety.ghost import check_ghost, load_signals
    from careeros.safety.scam import apply_levels, auto_submit_allowed, check_posting, registrable_domain, verdict

    s = _settings(args)
    store = Store(s)
    p = store.load_posting(args.job_id)
    if not p:
        print(f"job {args.job_id} not found", file=sys.stderr)
        return 1
    if (store._read(p.job_id, "posting.json") or {}).get("pruned"):
        print(f"job {p.job_id}: posting.json was pruned by retention (description is only a preview); "
              "refusing to run the safety check. Re-fetch the posting first.", file=sys.stderr)
        return 1
    reg_path = registry.default_path(s)
    flags = check_posting(p, s, registry=registry.load(reg_path), verified=registry.load(registry.verified_path(s)))
    flags += check_ghost(p, store.history_for(p), load_signals(s), s, company_history=store.load_history())
    flags = apply_levels(flags, s)
    v = verdict(flags)
    ok, why = auto_submit_allowed(p, s)
    concerns = [f.code for f in flags if f.level != "info"]
    prev = store._read(p.job_id, "safety.json") or {}
    now = datetime.now().isoformat(timespec="seconds")
    result = {"job_id": p.job_id, "checked_at": now, "verdict": v, "flags": [f.to_dict() for f in flags],
              "auto_submit_allowed": ok and v == "pass",
              "auto_submit_reason": why or ", ".join(dict.fromkeys(concerns)),
              "runs": (prev.get("runs") or []) + [{"at": now, "verdict": v, "codes": [f.code for f in flags]}]}
    store._write(p.job_id, "safety.json", result)
    for f in flags:
        print(f"  {f.level.upper():<6} {f.code:<32} {f.detail}")
    codes = "; ".join(dict.fromkeys(f.code for f in flags if f.level == v))
    if v == "block":
        registry.add_or_bump(reg_path, p.company, domain=registrable_domain(p.apply_url or p.url), reason=codes,
                             job_id=p.job_id, confidence="high",
                             evidence=[u for f in flags if f.level == "block" for u in f.evidence])
        print(_add_action(s, f"scam gate BLOCK: {codes} at {p.company} ({p.apply_url or p.url}); see safety.json",
                          "scam_suspected", job_id=p.job_id, link=p.apply_url or p.url, priority="H", needs="phone",
                          dedupe=True))
        _set_status_both(s, p.job_id, "needs_review", f"safety block: {codes}"[:200])
        store.append_log(p.job_id, f"safety block: {codes}", component="safety")
        print(f"{p.job_id}: BLOCK ({codes})")
        return SAFETY_HARD_EXIT
    if v == "skip":
        _set_status_both(s, p.job_id, "skipped", f"ghost job: {codes}"[:200])
        store.append_log(p.job_id, f"safety skip: {codes}", component="safety")
        print(f"{p.job_id}: SKIP ({codes})")
        return GHOST_SKIP_EXIT
    store.append_log(p.job_id, f"safety {v}" + (f": {', '.join(concerns)}" if concerns else ""), component="safety")
    print(f"{p.job_id}: {v.upper()}" + (f" ({', '.join(dict.fromkeys(concerns))}; auto-submit off)" if v == "review" else ""))
    return 0


def cmd_safety_ghost_items(args: argparse.Namespace) -> int:
    """One `ghost_job` Action Item per dream company for scored jobs worth preparing; --close-stale closes old ones."""
    from careeros.safety.ghost_items import close_stale_ghost_items, raise_ghost_items

    s = _settings(args)
    if args.close_stale:
        r = close_stale_ghost_items(s, dry_run=args.dry_run)
        print(f"ghost items: {'would close' if args.dry_run else 'closed'} {r['closed']} old per-job items "
              f"({r['covered']} still flagged, now listed on their company's item)")
    if not args.dry_run:
        for line in raise_ghost_items(s):
            print(line)
    return 0


def cmd_safety_fields(args: argparse.Namespace) -> int:
    """Form gate: JSON list of visible labels (stdin with `-`). Exit 3 on any blocked field."""
    from careeros.safety.scam import apply_levels, check_form_fields

    s = _settings(args)
    store = Store(s)
    if not store.exists(args.job_id):
        print(f"job {args.job_id} not found", file=sys.stderr)
        return 1
    raw = sys.stdin.read() if args.labels_json == "-" else Path(args.labels_json).read_text(encoding="utf-8")
    labels = [str(x) for x in json.loads(raw or "[]")]
    flags = [f for f in apply_levels(check_form_fields(labels, status=store.get_status(args.job_id),
                                                       page_url=args.page_url or ""), s) if f.level == "block"]
    if not flags:
        print(f"{args.job_id}: {len(labels)} field(s) ok")
        return 0
    for f in flags:
        print(f"  BLOCK  {f.code:<26} {f.detail}")
    what = "; ".join(f"{f.code}: {f.detail}" for f in flags)[:300]
    print(_add_action(s, f"scam gate (form): {what}", "scam_suspected", job_id=args.job_id, link=args.page_url or "",
                      priority="H", needs="phone", dedupe=True))
    _set_status_both(s, args.job_id, "needs_review", f"safety block (form): {what}"[:200])
    return SAFETY_HARD_EXIT


def cmd_apply_fill(args: argparse.Namespace) -> int:
    """Stage data/jobs/<id>/fill_plan.json in the browser (Playwright); never submits."""
    from careeros.apply import browser, gh_fill

    s = _settings(args)
    if (nr := _ready_guard(s)) is not None:
        return nr
    store = Store(s)
    plan = store._read(args.job_id, "fill_plan.json")
    if not plan:
        print(f"job {args.job_id}: no fill_plan.json; run `careeros apply plan {args.job_id}` first", file=sys.stderr)
        return 1
    if (locked := _job_lock_guard(s, args.job_id, args)) is not None:
        return locked
    t0 = time.monotonic()

    def done(code: int, summary: dict | None = None, problems: list[str] = ()) -> int:
        from careeros import telemetry

        try:  # telemetry never changes the fill's outcome
            telemetry.append(s, telemetry.fill_record(args.job_id, plan, summary=summary, refusals=problems,
                                                      exit_code=code, total_s=time.monotonic() - t0))
            for line in telemetry.maybe_analyze(s, datetime.now().date()) or []:
                print(f"telemetry: {line}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"telemetry skipped: {type(e).__name__}: {e}"[:200], file=sys.stderr)
        return code

    if problems := gh_fill.plan_problems(plan):
        print(f"job {args.job_id}: refusing to fill: " + "; ".join(problems), file=sys.stderr)
        return done(SAFETY_HARD_EXIT if plan.get("blocked") else 2, problems=problems)
    profile_dir = browser.profile_dir(s)
    try:
        summary = gh_fill.run(plan, store.job_dir(args.job_id), cdp=args.cdp or s.paths.get("apply_cdp"), profile_dir=profile_dir, url=args.url)
    except gh_fill.MissingPlaywright as e:
        print(e, file=sys.stderr)
        return done(2, problems=["missing playwright: "])
    except Exception as e:  # browser/CDP crash: record the class (never the message: it can quote a value), re-raise
        done(1, problems=[f"fill crashed: {type(e).__name__}"])
        raise
    summary["consent_left"] = [f["label"] for f in gh_fill.consent_fields(plan)]
    print(json.dumps(summary, indent=2))
    return done(1 if summary["failed"] else 0, summary)


def cmd_apply_submit(args: argparse.Namespace) -> int:
    """The user's explicit per-job Submit: every gate (apply.submit.preflight), the verbatim words recorded on the
    ApplySession (`approve_submit`), then one click on the staged tab and the outcome (applied / bot hand-off /
    needs_review). Exit 0 applied, 2 refused (nothing clicked), 3/4 safety block/skip, 1 clicked but unconfirmed."""
    s = _settings(args)
    if (nr := _ready_guard(s)) is not None:
        return nr
    store = Store(s)
    jid = args.job_id
    if not store.exists(jid):
        print(f"job {jid} not found", file=sys.stderr)
        return 1
    from careeros.runs import locks
    from careeros.runs.store import RunStore

    lock_path = RunStore(s).job_lock_path(jid)
    try:  # held for the whole preflight -> click -> session write: two runs can never both click
        lk = locks.acquire(lock_path, owner="apply-submit", ttl_seconds=600, token=_lock_token(args))
    except locks.LockBusy as e:
        print(f"job {jid}: refusing to submit: locked by {e.holder.get('owner')} until {e.holder.get('expires_at')}",
              file=sys.stderr)
        return 2
    try:
        return _apply_submit_locked(s, store, args)
    finally:
        if not lk.reentrant:
            locks.release(lock_path, lk.token)


def _apply_submit_locked(s: Settings, store: Store, args: argparse.Namespace) -> int:
    from careeros.apply import browser, gh_fill, submit
    from careeros.apply.session import ApplySession, bot_text_type

    jid, words = args.job_id, (args.approved or "").strip()
    auto = bool(getattr(args, "auto", False))
    jd = store.job_dir(jid)
    try:
        override = Tracker(settings=s).read_overrides().get(jid)
    except Exception:  # noqa: BLE001 - no tracker yet: score.json's tier decides
        override = None
    tier = override if str(override or "").upper() in ("A", "B", "C") else (store._read(jid, "score.json") or {}).get("tier")
    p = store.load_posting(jid)
    sess: ApplySession | None = None
    try:
        if auto:
            ok, why = submit.auto_verdict(store, s, jid, tier)
            if not ok:
                raise submit.Refused(why)
            words = why
        rec = submit.preflight(store, jid, words, args.cdp or browser.cdp_url(s), override=tier)
        sess = ApplySession.load(jd) or ApplySession.start(jid, p.ats, apply_url=p.apply_url or p.url, tier=tier)
        sess.tier = tier
        if auto:
            fs = json.loads((jd / "fill_summary.json").read_text(encoding="utf-8"))
            left = [str(x.get("label") if isinstance(x, dict) else x) for x in fs.get("skipped") or []]
            if left and (missing := sess.check_complete([{"label": lb, "value": ""} for lb in left],
                                                        s.paths["standard_answers"], company=p.company)):
                raise submit.Refused(f"fill skipped fields with a stored answer: {', '.join(missing)[:200]}; "
                                     "fill them in the open tab first")
            sess.auto_submit = True
            sess.step("auto_submit", ok=True, note=words)
        else:
            sess.approve_submit(words)
        with submit.staged_page(args.cdp or rec.get("cdp") or browser.cdp_url(s), rec["tab_id"]) as page:
            if page is None:
                raise submit.Refused(f"not staged: the apply-browser tab is gone; run `careeros apply fill {jid}`")
            kind, text = submit.click_once(sess, jd, page)
    except (submit.Refused, RuntimeError, ValueError) as e:  # every path here is before the click
        if sess is not None:
            sess.step("submit_refused", ok=False, note=str(e)[:200])
            sess.save(jd)
        print(f"job {jid}: refusing to submit: {getattr(e, 'reason', e)}", file=sys.stderr)
        return getattr(e, "code", 2)
    except gh_fill.MissingPlaywright as e:
        print(e, file=sys.stderr)
        return 2
    link, short = p.apply_url or p.url, submit.excerpt(text)
    if kind == "confirmed":
        sess.finish("submitted", reason=words if auto else f"approved: {words}", confirmation_text=short)
        sess.save(jd)
        _set_status_both(s, jid, "applied", (words if auto else f"approved: {words}")[:200])  # also freezes the docs
        closed = browser.close(jd, rec.get("cdp") or args.cdp or browser.cdp_url(s))
        print(f"{jid}: submitted once, confirmation seen; status -> applied" + ("; tab closed" if closed else ""))
        return 0
    if kind == "verification":
        what = ("Enter the security code Greenhouse emailed you in the apply-browser tab at the laptop; "
                "do not rerun apply submit")
        sess.finish("blocked", reason="verification_code", action_item={"type": "review", "what": what})
        sess.save(jd)
        print(_add_action(s, what, "review", job_id=jid, link=link, priority="H", needs="laptop"))
        _set_status_both(s, jid, "needs_review", "verification_code")
        print(f"{jid}: {what}", file=sys.stderr)
        return 1
    if kind == "bot":
        typ = bot_text_type(text) or "captcha_visible"
        what = (f"{typ} at {p.company} ({p.ats}) after Submit. Open the apply-browser tab, complete the check and "
                "submit there; do not rerun apply submit.")
        sess.finish("blocked", reason=f"bot_detection:{typ}", action_item={"type": "bot_detection", "what": what})
        sess.save(jd)
        print(_add_action(s, what, "bot_detection", job_id=jid, link=link, priority="H", needs="laptop"))
        _set_status_both(s, jid, "needs_review", f"bot_detection:{typ}")
        print(f"{jid}: bot check after the one click: {what}", file=sys.stderr)
        return 1
    what = f"Check whether the application went through before resubmitting; page after Submit: {short}"
    sess.finish("needs_review", reason=f"no confirmation detected: {short}", action_item={"type": "review", "what": what})
    sess.save(jd)
    print(_add_action(s, what, "review", job_id=jid, link=link, priority="H", needs="laptop"))
    _set_status_both(s, jid, "needs_review", "no confirmation detected after Submit")
    print(f"{jid}: clicked once, no confirmation seen; check the tab by hand (no second click)", file=sys.stderr)
    return 1


def cmd_rejection_add(args: argparse.Namespace) -> int:
    from careeros import rejections

    try:
        rec = rejections.record(Store(_settings(args)), args.job_id, cls=args.cls, evidence=args.evidence,
                                lesson=args.lesson)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    print(f"{args.job_id}: {rec['cls']}, {rec['days_to_reject']} day(s) after applying, stage {rec['stage']}")
    return 0


def cmd_rejection_report(args: argparse.Namespace) -> int:
    from careeros import rejections

    rep = rejections.report(Store(_settings(args)))
    if args.json:
        print(json.dumps(rep, indent=2, default=str))
        return 0
    print(f"{rep['total']} rejection(s); by class {rep['by_class'] or '{}'}")
    if rep["fast"]:
        print(f"fast (<= {rejections.FAST_DAYS} days, check answers/résumé): {', '.join(rep['fast'])}")
    if rep["repeat_companies"]:
        print("repeat companies: " + ", ".join(f"{c} x{n}" for c, n in rep["repeat_companies"].items()))
    for le in rep["lessons"]:
        print(f"lesson {le['job_id']} ({le['company']}): {le['lesson']}")
    if rep["unreviewed"]:
        print(f"unreviewed ({len(rep['unreviewed'])}): {', '.join(rep['unreviewed'])}")
    return 0


def cmd_apply_interstitial(args: argparse.Namespace) -> int:
    """Is this page an agreement interstitial (policy/attestation + Agree, no submit)? Exit 0 = click the printed
    button (the runner allowed auto-submit: CAREEROS_AUTO_SUBMIT=1), 3 = stop and hand off, 1 = not one."""
    from careeros.apply.interstitial import agreement_action

    text = Path(args.text_file).read_text(encoding="utf-8", errors="replace")
    got = agreement_action(text, args.button or [], auto_submit=os.environ.get("CAREEROS_AUTO_SUBMIT") == "1")
    if got is None:
        print(json.dumps({"action": "none"}))
        return 1
    action, detail = got
    print(json.dumps({"action": action, "button": detail} if action == "click" else {"action": action, "reason": detail}))
    return 0 if action == "click" else SAFETY_HARD_EXIT


def cmd_apply_tidy(args: argparse.Namespace) -> int:
    """After applying: confirm jobs whose apply tab now shows the confirmation page, close tabs of finished jobs,
    list clicked-but-unconfirmed jobs (exit 1 when any: run the inbox check for them). Never clicks."""
    from careeros.apply import browser, submit

    s = _settings(args)
    res = submit.tidy(Store(s), args.cdp or browser.cdp_url(s),
                      set_status=lambda jid, st, note: _set_status_both(s, jid, st, note), settings=s)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"confirmed {len(res['confirmed'])}, closed {len(res['closed'])} tab(s)")
        for jid in res["unconfirmed"]:
            print(f"unconfirmed: {jid} (submit clicked, no confirmation seen; check the inbox, never click again)")
    return 1 if res["unconfirmed"] else 0


def cmd_apply_approve_draft(args: argparse.Namespace) -> int:
    """Record the candidate's approval (given in chat or in person) of AI drafts in fill_plan.json (DEC-010)."""
    from careeros.runs.locks import _guard

    s = _settings(args)
    store = Store(s)
    p = store.job_dir(args.job_id) / "fill_plan.json"
    if (args.question is None) == (not args.all):
        print("give one question (a label substring) or --all", file=sys.stderr)
        return 1
    with _guard(p):  # same lock as `apply plan`
        try:
            plan = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print(f"job {args.job_id}: no fill_plan.json; run `careeros apply plan {args.job_id}` first", file=sys.stderr)
            return 1
        drafts = [f for f in plan["fields"] if f.get("source") == "ai_draft" and not f.get("reviewed")]
        if not args.all:
            drafts = [f for f in drafts if args.question.lower() in f["label"].lower()]
            if len(drafts) != 1:  # never approve a guess
                print(f"job {args.job_id}: {len(drafts)} unreviewed drafts match {args.question!r}"
                      + (": " + "; ".join(f["label"] for f in drafts) if drafts else ""), file=sys.stderr)
                return 1
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        for f in drafts:
            f.update(reviewed=True, needs_review=False, approved_by="candidate", approved_at=now)
        store._write(args.job_id, "fill_plan.json", plan)
        left = any(f.get("source") == "ai_draft" and not f.get("reviewed") for f in plan["fields"])
    for f in drafts:
        print(f"approved: {f['label']}")
    if not left:  # REQ-105: the plan's one review Action Item is done once no draft waits
        tr = Tracker(settings=s)
        for it in tr.list_action_items(open_only=True):
            if str(it.get("JobID") or "") == args.job_id and str(it.get("Type") or "") == "review" \
                    and str(it.get("What to do") or "").startswith("fill plan: review"):
                tr.mark_action_done(it["ID"], "drafts approved by the candidate")
    return 0


def cmd_apply_plan(args: argparse.Namespace) -> int:
    """Greenhouse question schema -> data/jobs/<id>/fill_plan.json (answers from profile + standard_answers)."""
    import yaml

    import requests

    from careeros.apply import ashby_schema
    from careeros.apply.gh_schema import build_plan, carry_over, fetch_questions, normalize
    from careeros.runs.locks import _guard
    from careeros.scout.base import BoardNotFound, FetchError

    s = _settings(args)
    if (nr := _ready_guard(s)) is not None:
        return nr
    store = Store(s)
    posting = store._read(args.job_id, "posting.json")
    if not posting:
        print(f"job {args.job_id} not found", file=sys.stderr)
        return 1
    if (locked := _job_lock_guard(s, args.job_id, args)) is not None:
        return locked
    ats = posting.get("ats")
    if ats not in ("greenhouse", "ashby") or not posting.get("source_slug") or not posting.get("ats_job_id"):
        print(f"job {args.job_id}: fill plans need a greenhouse or ashby posting with source_slug + ats_job_id",
              file=sys.stderr)
        return 2
    board, ats_id = posting["source_slug"], str(posting["ats_job_id"])
    if ats == "ashby":
        fetch, norm, build = ashby_schema.fetch_form, ashby_schema.normalize, ashby_schema.build_plan
    else:
        fetch, norm, build = fetch_questions, normalize, build_plan
    try:
        data = (json.loads(Path(args.schema_json).read_text(encoding="utf-8")) if args.schema_json
                else fetch(board, ats_id))
        norm_fields = norm(data)
    except ValueError as e:
        print(f"job {args.job_id}: {e}", file=sys.stderr)
        return 1
    except (BoardNotFound, FetchError, requests.RequestException) as e:
        print(f"job {args.job_id}: could not fetch questions for {board}/{ats_id}: {e}", file=sys.stderr)
        return 1
    jd = store.job_dir(args.job_id)
    files = {k: str(jd / f"{k}.pdf") if (jd / f"{k}.pdf").exists() else None for k in ("resume", "cover_letter")}
    transcript = Path(s.paths["profile"]).parent / "documents" / "transcript.pdf"  # profile/documents/transcript.pdf
    files["transcript"] = str(transcript) if transcript.exists() else None
    profile = yaml.safe_load(Path(s.paths["profile"]).read_text(encoding="utf-8")) or {}
    try:  # this job's /answer-question drafts (REQ-105); missing or damaged = none
        a = jd / "answers.json"
        drafts = json.loads(a.read_text(encoding="utf-8")) if a.stat().st_size <= 1_000_000 else []
    except (OSError, ValueError):
        drafts = []
    plan = build(norm_fields, profile=profile, answers_path=s.paths["standard_answers"],
                      company=posting.get("company") or "", files=files,
                      drafts=drafts if isinstance(drafts, list) else [])
    plan = {"job_id": args.job_id, "ats": ats, "board": board, "ats_job_id": ats_id,
            **({"apply_url": posting.get("apply_url") or posting.get("url")} if ats == "ashby" else {}),
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"), **plan}
    blocked = [f["label"] for f in plan["fields"] if f["source"] == "pause:sensitive"]
    if blocked:  # SSN/bank/passport...: hard stop like the form gate, never auto-filled
        plan["blocked"] = blocked
    with _guard(jd / "fill_plan.json"):  # same lock as the UI's row edits
        try:
            old = json.loads((jd / "fill_plan.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = None
        merged = carry_over(old, plan)  # keep this job's edits/skips
        from careeros.apply.knockout import knockout_risk
        risk = knockout_risk(merged["fields"])  # warning only: answers are never changed
        merged.pop("knockout_risk", None)
        if risk:
            merged["knockout_risk"] = risk
        path = store._write(args.job_id, "fill_plan.json", merged)
    if blocked:
        what = "; ".join(blocked)[:300]
        print(f"  BLOCK  sensitive_field {what}")
        _add_action(s, f"scam gate (form): sensitive_field: {what}", "scam_suspected", job_id=args.job_id,
                    priority="H", needs="phone", dedupe=True)
        _set_status_both(s, args.job_id, "needs_review", f"safety block (form): sensitive_field: {what}"[:200])
        return SAFETY_HARD_EXIT
    fields = plan["fields"]
    if merged.get("knockout_risk"):
        print("  WARN knockout_risk: " + ", ".join(merged["knockout_risk"])
              + " (a negative answer here can auto-reject; check before submitting)")
    review = [f for f in fields if f["needs_review"]]
    paused = [f["label"] for f in review if str(f["source"]).startswith("pause:")
              or (f["source"] == "unanswered" and f.get("required"))]  # REQ-106: required unknowns ask too
    if paused:  # legal/salary/EEO with no stored answer: never guessed
        print(f"paused for your answer ({len(paused)}): " + "; ".join(paused))  # Action Items have no detail column
        _add_action(s, f"fill plan: {args.job_id}", "question", job_id=args.job_id,
                    company=posting.get("company") or "", dedupe=True)
    drafts = [f for f in fields if f["source"] == "ai_draft" and not f.get("reviewed")]
    if drafts:  # DEC-010: AI text never reaches an employer unreviewed
        print(f"AI drafts to review ({len(drafts)}): " + "; ".join(f["label"] for f in drafts))
        _add_action(s, f"fill plan: review {len(drafts)} drafts: {args.job_id}", "review", job_id=args.job_id,
                    company=posting.get("company") or "", dedupe=True)
    if args.json:
        print(json.dumps(plan, indent=2))
    else:
        print(f"{args.job_id}: {len(fields)} fields, {sum(f['value'] is not None for f in fields)} answered, "
              f"{len(review)} needs_review -> {path}")
    return 0


def cmd_safety_verify(args: argparse.Namespace) -> int:
    from careeros.safety import registry

    s = _settings(args)
    try:
        e = registry.add_verified(registry.verified_path(s), args.company, risk=args.risk, domain=args.domain or "",
                                  signals=args.signal or [], evidence=args.evidence or [])
    except ValueError as err:
        print(f"safety verify: {err}", file=sys.stderr)
        return 2
    print(f"verified: {e['company']} risk={e['risk']} signals={len(e['signals'])} -> {registry.verified_path(s)}")
    return 0


def cmd_safety_signal(args: argparse.Namespace) -> int:
    """Record a hiring freeze / layoffs report (or `none` after a clean check) for ghost-job detection."""
    from careeros.safety.ghost import default_signals_path, save_signal

    s = _settings(args)
    e = save_signal(s, args.company, args.kind, args.date, args.source, scope=args.scope or "")
    print(f"signal: {args.company} {e['kind']} {e['date']} scope={e['scope'] or '-'} -> {default_signals_path(s)}")
    return 0


def cmd_safety_flag(args: argparse.Namespace) -> int:
    from careeros.safety import registry

    s = _settings(args)
    e = registry.add_or_bump(registry.default_path(s), args.company, domain=args.domain or "",
                             reason=args.reason or "manual", notes=args.notes or "", confidence=args.confidence,
                             evidence=args.evidence or [], days=args.days)
    print(f"flagged: {e['company']} {e.get('domain') or ''} ({e['confidence']}, until {e['expires_at'][:10]}) "
          f"-> {registry.default_path(s)}")
    return 0


def cmd_safety_clear(args: argparse.Namespace) -> int:
    from careeros.safety import registry

    s = _settings(args)
    e = registry.clear(registry.default_path(s), args.company, note=args.note or "")
    if e is None:
        print(f"{args.company}: not in the flagged registry", file=sys.stderr)
        return 1
    print(f"cleared: {e['company']} ({e['review_note']})")
    return 0


JOB_LOCKED_EXIT = 6
DAILY_CAP_EXIT = 3


def _lock_token(args: argparse.Namespace) -> str | None:
    import os

    return getattr(args, "lock_token", None) or getattr(args, "token", None) or os.environ.get("CAREEROS_LOCK_TOKEN")


def _job_lock_guard(s: Settings, job_id: str, args: argparse.Namespace) -> int | None:
    """None when this command may change the job; JOB_LOCKED_EXIT (after printing why) when a run or a skill
    holds its lock. Matching --lock-token / CAREEROS_LOCK_TOKEN, a stale lock or --force let it through."""
    from careeros.runs import locks
    from careeros.runs.store import RunStore

    if getattr(args, "force", False):
        return None
    st = locks.status(RunStore(s).job_lock_path(job_id))
    if st["state"] != "held" or (_lock_token(args) and _lock_token(args) == st.get("token")):
        return None
    print(f"job {job_id} is locked by {st.get('owner')} until {st.get('expires_at')} ({st.get('note') or '-'}); "
          "not changed. Wait for it, pass --lock-token <token>, or --force", file=sys.stderr)
    return JOB_LOCKED_EXIT


def cmd_job_clear_injection(args: argparse.Namespace) -> int:
    """The user read a posting flagged as a possible prompt injection and says it is safe (REQ-109)."""
    store = Store(_settings(args))
    if not store.exists(args.job_id):
        print(f"job {args.job_id} not found", file=sys.stderr)
        return 1
    flags = store.load_flags(args.job_id)
    if not flags.get("injection_suspected"):
        print(f"job {args.job_id} is not flagged; nothing to clear")
        return 0
    store.clear_injection(args.job_id)
    print(f"job {args.job_id}: injection flag cleared; prepare/apply allowed")
    return 0


def cmd_job_lock(args: argparse.Namespace) -> int:
    """Take the per-job lock (exit 6 if someone else holds it). The token from CAREEROS_LOCK_TOKEN (set by
    `careeros run` for the skill it calls) re-enters the runner's lock: `reentrant: true`, nothing changes."""
    import os

    from careeros.runs import locks
    from careeros.runs.config import load_runs_config
    from careeros.runs.store import RunStore

    s = _settings(args)
    if not Store(s).exists(args.job_id):
        print(f"job {args.job_id} not found", file=sys.stderr)
        return 1
    minutes = args.ttl_minutes if args.ttl_minutes is not None else load_runs_config(s).job_lock_minutes
    try:
        lk = locks.acquire(RunStore(s).job_lock_path(args.job_id), owner=args.owner, ttl_seconds=minutes * 60,
                           token=_lock_token(args), note=args.note or "")
    except locks.LockBusy as e:
        h = e.holder
        print(f"job {args.job_id} is locked by {h.get('owner')} until {h.get('expires_at')} ({h.get('note') or '-'})",
              file=sys.stderr)
        return JOB_LOCKED_EXIT
    out = {"job_id": args.job_id, "acquired": not lk.reentrant, "reentrant": lk.reentrant,
           "stale_taken": lk.stale_taken, "token": lk.token, "owner": lk.info.get("owner"),
           "expires_at": lk.info.get("expires_at")}
    if args.json:
        print(json.dumps(out))
    else:
        print(f"{args.job_id}: " + ("already held by this run (reentrant)" if lk.reentrant else
                                    f"locked by {args.owner} until {out['expires_at']}") + f"; token {lk.token}")
    return 0


def cmd_job_unlock(args: argparse.Namespace) -> int:
    from careeros.runs import locks
    from careeros.runs.store import RunStore

    ok = locks.release(RunStore(_settings(args)).job_lock_path(args.job_id), _lock_token(args), force=args.force)
    print(f"{args.job_id}: " + ("unlocked" if ok else "not unlocked (no lock, or the token does not match)"))
    return 0 if ok else 1


def cmd_job_filters(args: argparse.Namespace) -> int:
    from careeros.hard_filters import hard_filters, pay_exempts_location, write_skip

    s = _settings(args)
    store = Store(s)
    posting = store._read(args.job_id, "posting.json")
    if not posting:
        print(f"job {args.job_id} not found", file=sys.stderr)
        return 1
    fails = hard_filters(s, posting)
    if not fails:
        print(json.dumps({"job_id": args.job_id, "hard_filter_fails": [],
                          "pay_exempts_location": pay_exempts_location(s, posting)}))
        return 0
    print(json.dumps(write_skip(s, args.job_id, posting, fails, store)))
    return 3


def cmd_job_check(args: argparse.Namespace) -> int:
    """Exit 0 = free (or a stale lock anyone may take), 6 = held."""
    from careeros.runs import locks
    from careeros.runs.store import RunStore

    st = locks.status(RunStore(_settings(args)).job_lock_path(args.job_id))
    st.pop("token", None)
    if args.json:
        print(json.dumps({"job_id": args.job_id, **st}))
    else:
        print(f"{args.job_id}: {st['state']}" + (f" by {st.get('owner')} until {st.get('expires_at')}"
                                                 if st["state"] != "free" else ""))
    return JOB_LOCKED_EXIT if st["state"] == "held" else 0


def cmd_job_status(args: argparse.Namespace) -> int:
    """Set a job's status in both data/jobs/<id>/status.json and the tracker row."""
    s = _settings(args)
    store = Store(s)
    if not store.exists(args.job_id):
        print(f"job {args.job_id} not found", file=sys.stderr)
        return 1
    if (locked := _job_lock_guard(s, args.job_id, args)) is not None:
        return locked
    if args.referral_contact and not args.channel:
        print("--referral-contact needs --channel", file=sys.stderr)
        return 2
    store.set_status(args.job_id, args.status, args.note, channel=args.channel,
                     referral_contact_id=args.referral_contact)
    tr = Tracker(settings=s)
    tr.set_status(args.job_id, args.status, args.note)
    pend = tr.pending_count()
    print(f"{args.job_id}: status -> {args.status}" + (f" (tracker op queued, file locked)" if pend else ""))
    return 0


def cmd_yield_report(args: argparse.Namespace) -> int:
    from careeros.yield_data import yield_rows

    rows = yield_rows(Store(_settings(args)))
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    print(f"{'channel':<9} {'n':>4} {'interviews':>10} {'rate':>6}  95% (Wilson)  censored")
    for r in rows:
        rate = "-" if r["rate"] is None else f"{r['rate']:.0%}"
        lo, hi = r["ci95"]
        print(f"{r['channel']:<9} {r['n']:>4} {r['interviews']:>10} {rate:>6}  {lo:.1%}-{hi:.1%}  {r['censored']:>8}")
    return 0


def cmd_job_freeze(args: argparse.Namespace) -> int:
    """Freeze an as-submitted copy of the job's documents (and the form values, if given)."""
    from careeros.apply.snapshot import freeze

    s = _settings(args)
    store = Store(s)
    if not store.exists(args.job_id):
        print(f"job {args.job_id} not found", file=sys.stderr)
        return 1
    if (locked := _job_lock_guard(s, args.job_id, args)) is not None:
        return locked
    answers = None
    if args.answers_json:
        raw = sys.stdin.read() if args.answers_json == "-" else Path(args.answers_json).read_text(encoding="utf-8")
        try:
            answers = json.loads(raw)
        except json.JSONDecodeError as e:
            print(f"job freeze: --answers-json is not valid JSON: {e}", file=sys.stderr)
            return 2
        if not isinstance(answers, (list, dict)):
            print("job freeze: --answers-json must be a JSON list of {label, value, source} or an object",
                  file=sys.stderr)
            return 2
    try:
        out = freeze(store.job_dir(args.job_id), reason=args.reason, answers_entered=answers)
    except ValueError as e:
        print(f"job freeze: {e}", file=sys.stderr)
        return 2
    store.append_log(args.job_id, f"frozen as-submitted copy -> {out.relative_to(store.job_dir(args.job_id))}",
                     component="snapshot")
    print(f"{args.job_id}: frozen -> {out}")
    return 0


def cmd_action_list(args: argparse.Namespace) -> int:
    tr = Tracker(settings=_settings(args))
    items = [i for i in tr.list_action_items(open_only=not args.all)
             if (not getattr(args, "type", None) or i.get("Type") == args.type)
             and (not getattr(args, "job", None) or str(i.get("JobID") or "") == args.job)]
    if not items:
        print("no open action items")
        return 0
    for it in items:
        print(f"[{it['ID']}] {it['Priority']} {it['Type']:<15} {(it.get('Needs') or 'anytime'):<8} {it['Company'] or '':<18} {it['What to do']}"
              + (f" — {it['Detail']}" if it.get('Detail') else ""))
    return 0


def cmd_action_done(args: argparse.Namespace) -> int:
    s = _settings(args)
    tr = Tracker(settings=s)
    if getattr(args, "answer", None) is not None:
        from careeros.learning import learn_from_action

        try:
            learned = learn_from_action(s, tr, args.id, args.answer, scope=args.scope, company=args.company)
        except (LookupError, ValueError) as e:
            print(f"action item {args.id}: {e}", file=sys.stderr)
            return 1
        print(f"learned {learned['scope']} answer {learned['key']!r}" + (f" for {learned['company']}" if learned["company"] else ""))
    ok = tr.mark_action_done(args.id)
    if ok is None:
        print(f"action item {args.id}: queued (tracker locked); run `careeros tracker flush`")
        return 0
    print("done" if ok else f"action item {args.id} not found")
    return 0 if ok else 1


def cmd_action_prune(args: argparse.Namespace) -> int:
    from careeros.action_prune import prune_actions

    res = prune_actions(_settings(args), dry_run=args.dry_run)
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    verb = "would close" if args.dry_run else "closed"
    print(f"{verb} {res['closed']} stale action item(s)" + (": " + ", ".join(f"{k} {v}" for k, v in res["by_rule"].items()) if res["closed"] else ""))
    for t, n in res["by_type"].items():
        print(f"  {t}: {n}")
    return 0


def cmd_learn_answer(args: argparse.Namespace) -> int:
    from careeros.learning import learn_answer

    try:
        e = learn_answer(_settings(args), question=args.question, answer=args.answer, job_id=args.job, key=args.key,
                         match=args.match, scope=args.scope, company=args.company, eeo=args.eeo)
    except ValueError as err:
        print(f"learn answer: {err}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(e, indent=2))
    else:
        where = "eeo" if e["scope"] == "eeo" else ("company_answers." + e["company"] if e["company"] else "answers")
        print(f"learned {e['key']!r} -> profile/standard_answers.yaml: {where}"
              + (" (+ answers.json)" if e.get("answers_json") else ""))
    return 0


def cmd_learn_lesson(args: argparse.Namespace) -> int:
    from careeros.learning import learn_lesson

    try:
        e = learn_lesson(_settings(args), text=args.text, ats=args.ats, company=args.company, job_id=args.job,
                         tags=tuple(args.tag))
    except ValueError as err:
        print(f"learn lesson: {err}", file=sys.stderr)
        return 1
    print(json.dumps(e, indent=2) if args.json else f"lesson {e['id']} added to profile/apply_lessons.yaml")
    return 0


def cmd_learn_list(args: argparse.Namespace) -> int:
    from careeros.learning import lessons_for

    items = lessons_for(_settings(args), ats=args.ats, company=args.company)
    if args.json:
        print(json.dumps(items, indent=2))
        return 0
    if not items:
        print("no lessons")
        return 0
    for x in items:
        scope = "/".join(v for v in (x["ats"], x["company"]) if v) or "general"
        print(f"[{x['id']}] {scope:<22} {x['text']}")
    return 0


# --- résumé store (TASK-007) -------------------------------------------------------------------------------------
def cmd_resume_questions(args: argparse.Namespace) -> int:
    from careeros.runs.skip_insights import load_scores, unlock_questions
    from careeros.skill_evidence import credit

    s = _settings(args)
    m = s.pipeline.get("match") or {}
    min_fit = float((s.targets.get("thresholds") or {}).get("min_fit_to_prepare", 70))
    qs = unlock_questions(load_scores(s.paths["jobs_dir"]), min_fit,
                          lambda sk: credit(sk, s.profile, m.get("synonyms") or {}, m.get("implies") or {}), top=args.top)
    if args.json:
        print(json.dumps({"questions": qs}, indent=2, ensure_ascii=False))
        return 0
    if not qs:
        print("no open questions: every must-have of prepared and near-miss jobs is in your profile")
        return 0
    print("Questions only you can answer. A yes needs a true bullet in profile/master.yaml; nothing is claimed for you.")
    for i, q in enumerate(qs, 1):
        print(f"{i}. {q['question']}")
    return 0


def cmd_resume_list(args: argparse.Namespace) -> int:
    from careeros.resumes import list_resumes

    rows = list_resumes(_settings(args).root)
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    for r in rows:
        print(f"{r['rid']:<30} {r['type']:<9} v{r['latest']:<3} {r['at'][:10]}  {r['name']}")
    if not rows:
        print("no résumés (careeros resume add <file>)")
    return 0


def cmd_resume_add(args: argparse.Namespace) -> int:
    from careeros.resumes import add

    path = Path(args.file)
    try:
        m = add(_settings(args).root, path.name, path.read_bytes(), name=args.name, type=args.type)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(m, indent=2, ensure_ascii=False) if args.json else f"added {m['rid']} v1 ({m['type']})")
    return 0


def _percent(v: str) -> int:
    n = int(v) if v.lstrip("-").isdigit() else -1
    if not 0 <= n <= 100:
        raise argparse.ArgumentTypeError(f"must be a whole number 0-100, got {v!r}")
    return n


def cmd_resume_match(args: argparse.Namespace) -> int:
    """Every résumé's match score for one job, best first (REQ-111/115, DEC-003)."""
    from careeros.match import matches
    from careeros.ui.services.jobs import job_dir_for

    s = _settings(args)
    d = job_dir_for(s, args.job_id)
    if d is None:
        print(f"error: no job {args.job_id!r}", file=sys.stderr)
        return 1
    out = matches(s, d, args.threshold)
    if not args.json and not out["scored"]:
        print(out["hint"])
        return 0
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    for r in out["resumes"]:
        mark = "*" if r["rid"] == out["best"] else " "
        print(f"{mark} {r['score']:>3}  {r['rid']:<30} v{r['version']:<3} {r['name']}"
              + (f"  missing: {', '.join(r['missing'])}" if r["missing"] else ""))
    if not out["resumes"]:
        print("no résumés (careeros resume add <file>)")
    print(f"threshold {out['threshold']}")
    return 0


def cmd_resume_pick(args: argparse.Namespace) -> int:
    """reuse / tweak / tailor for one job -> resume_choice.json; prepare-job obeys it (REQ-112/113)."""
    from careeros.match import pick
    from careeros.ui.services.jobs import job_dir_for

    s = _settings(args)
    d = job_dir_for(s, args.job_id)
    if d is None:
        print(f"error: no job {args.job_id!r}", file=sys.stderr)
        return 1
    c = pick(s, d, args.threshold)
    print(json.dumps(c, indent=2, ensure_ascii=False) if args.json else f"{c['action']}: {c['reason']}")
    return 0


def cmd_resume_shortlist(args: argparse.Namespace) -> int:
    """Deterministic bullet shortlist for tailor-resume -> JOB/bullet_shortlist.json; --compare vs QA-passed résumés."""
    from careeros import bullet_index
    from careeros.ui.services.jobs import job_dir_for

    s = _settings(args)
    if args.compare:
        out = bullet_index.compare(s, Path(s.paths["jobs_dir"]))
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
        for r in out["jobs"]:
            print(f"{r['job_id']:<24} shortlist {r['shortlist']:.0%} ({r['shortlist_bullets']} bullets)  "
                  f"résumé {r['resume']:.0%} ({r['resume_bullets']} bullets)")
        print(f"mean required coverage: shortlist {out['mean_shortlist']}, résumé {out['mean_resume']}; "
              f"shortlist worse on {len(out['shortlist_worse'])} of {len(out['jobs'])}")
        return 0
    d = job_dir_for(s, args.job_id) if args.job_id else None
    if d is None:
        print(f"error: no job {args.job_id!r}", file=sys.stderr)
        return 1
    out = bullet_index.write(s, d)
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    print(f"{out['totals']['bullets']} bullets, {out['totals']['words']} words -> {d / 'bullet_shortlist.json'}")
    print(f"uncovered required: {', '.join(out['uncovered']['required']) or 'none'}; "
          f"skills without evidence: {', '.join(out['skills_without_evidence']) or 'none'}")
    return 0


def cmd_resume_propose_master(args: argparse.Namespace) -> int:
    """extract-master hands its proposed master.yaml here (REQ-099); written only on approve."""
    from careeros import master_sync

    try:
        st = master_sync.propose(_settings(args).root, Path(args.file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(st["diff"] or "no change from profile/master.yaml")
    print("proposal pending: approve or reject it in Profile › Résumés")
    return 0


def cmd_resume_keep_master(args: argparse.Namespace) -> int:
    """Keep master.yaml as is and mark it synced with the master résumé (closes readiness `master_synced`)."""
    from careeros import master_sync

    try:
        master_sync.keep(_settings(args).root)
    except LookupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print("master.yaml kept; marked synced with the master résumé")
    return 0
def cmd_resume_look_check(args: argparse.Namespace) -> int:
    """REQ-143: exit 7 until the master résumé look is approved (prepare-job Step 0)."""
    from careeros.readiness import PREPARE_GATE, NotReady, require_ready

    try:
        require_ready(_settings(args).root, only=PREPARE_GATE)
    except NotReady as e:
        return _not_ready(e)
    print("master résumé look approved")
    return 0


def cmd_resume_approve_look(args: argparse.Namespace) -> int:
    """Approve how the master résumé looks (closes readiness `resume_look_approved`); says where its PDF is."""
    from careeros import master_sync

    root = _settings(args).root
    try:
        rec = master_sync.approve_look(root)
    except LookupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"master résumé look approved ({rec['rid']} v{rec['version']})")
    d = root / "profile" / "resumes" / rec["rid"]
    pdf = next(iter(sorted(d.glob("cache/*.pdf")) + sorted(d.glob(f"v{rec['version']}/original.pdf"))), None)
    print(f"rendered PDF: {pdf}" if pdf else "no rendered PDF yet (open the résumé in the UI to render one)")
    return 0


def cmd_resume_import_save(args: argparse.Namespace) -> int:
    """extract-master hands an uploaded résumé's resume.json here (DEC-019): guarded, then v2; refused -> failed."""
    from careeros import resume_import

    try:
        st = resume_import.save(_settings(args).root, args.rid, json.loads(Path(args.file).read_text(encoding="utf-8")))
    except (OSError, ValueError, LookupError) as e:  # ImportRefused is a ValueError: the guard's reason
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"imported as v{st['n']}; not carried over: {len(st['dropped'])} line(s)")
    return 0


def cmd_resume_feedback(args: argparse.Namespace) -> int:
    """review/edit skills (REQ-094..097): feedback | review-save | apply-edit | redraft. No hand edit here: the
    edit-resume run may call this CLI, and a hand edit is unguarded (UI PUT .../text only)."""
    from careeros import resume_feedback as fb

    s = _settings(args)
    root, c = s.root, args.resume_cmd
    try:
        if c == "feedback":
            out = fb.load(root, args.rid)
        elif c == "review-save":
            out = fb.save_review(root, args.rid, json.loads(Path(args.file).read_text(encoding="utf-8")))
        elif c == "apply-edit":
            out = fb.apply(root, args.rid, args.item, Path(args.file).read_text(encoding="utf-8"), base=int(args.base))
        else:
            out = fb.redraft(root, args.rid, args.item, args.suggestion)
    except (OSError, ValueError, LookupError) as e:  # fb.Rejected is a ValueError: guard reasons
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0
def cmd_resume_rule_add(args: argparse.Namespace) -> int:
    """edit-resume (REQ-138): the one way a headless run saves a general rule to profile/resume_feedback.md."""
    from careeros import resume_feedback as fb

    try:
        out = fb.add_rule(_settings(args).root, args.heading, args.rule)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def cmd_resume_annotate(args: argparse.Namespace) -> int:
    """review-resume / edit-resume (DEC-016, TASK-030): read the draft + annotations, write AI suggestions, comments
    and replies (author=ai). The AI only proposes: accepting one is the user's action in the UI."""
    import os

    from careeros import annotations as ann
    from careeros import resumes as store

    root, c = _settings(args).root, args.resume_cmd
    try:
        if c == "annotations":
            out = {**store.get_draft(root, args.rid), "items": ann.list_items(root, args.rid)}
        elif c == "annotate":
            if args.kind == "comment" and args.proposed is not None:
                raise ValueError("a comment takes --text, not --proposed")
            out = ann.create(root, args.rid, kind=args.kind, target_id=args.target, text=args.text or "",
                             proposed=args.proposed, author="ai", run=os.environ.get("CAREEROS_RUN_ID"))
        else:
            out = ann.reply(root, args.rid, args.aid, args.text, author="ai", run=os.environ.get("CAREEROS_RUN_ID"))
    except (OSError, ValueError, LookupError, store.Refused) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0
# --- end résumé store ---------------------------------------------------------------------------------------------


def cmd_creds_set(args: argparse.Namespace) -> int:
    """Password from --password-stdin (first line) or a hidden prompt; never from argv, never echoed."""
    import getpass

    from careeros.credentials import set_credential

    pw = None
    if args.password_stdin:
        pw = sys.stdin.readline().rstrip("\r\n") or None
    elif not args.no_password:
        if not sys.stdin.isatty():
            print("creds set: stdin is not a terminal: pass --password-stdin or --no-password", file=sys.stderr)
            return 1
        pw = getpass.getpass(f"password for {args.site} (hidden, empty = keep): ") or None
    try:
        set_credential(_settings(args), args.site, username=args.username, password=pw, notes=args.notes)
    except (ValueError, RuntimeError) as err:
        print(f"creds set: {err}", file=sys.stderr)
        return 1
    print(f"saved {args.site.strip().lower()}" + (" (password stored)" if pw else ""))
    return 0


def cmd_creds_get(args: argparse.Namespace) -> int:
    from careeros.credentials import get_credential

    try:
        c = get_credential(_settings(args), args.site)
    except KeyError:
        print(f"creds get: no credentials for {args.site!r} (careeros creds set {args.site})", file=sys.stderr)
        return 1
    except (ValueError, RuntimeError) as err:
        print(f"creds get: {err}", file=sys.stderr)
        return 1
    if args.reveal:
        if not c["password"]:
            print(f"creds get: no password stored for {c['site']}", file=sys.stderr)
            return 1
        print(c["password"])
        return 0
    info = {"site": c["site"], "username": c["username"], "notes": c["notes"], "has_password": bool(c["password"])}
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        print(f"site: {info['site']}\nusername: {info['username'] or ''}\nnotes: {info['notes'] or ''}\n"
              f"password: {'******** (stored; --reveal prints it)' if info['has_password'] else '(none)'}")
    return 0


def cmd_creds_list(args: argparse.Namespace) -> int:
    from careeros.credentials import credentials_path, list_credentials

    s = _settings(args)
    try:
        items = list_credentials(s)
    except ValueError as err:
        print(f"creds list: {err}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(items, indent=2))
    elif not items:
        print(f"no credentials in {credentials_path(s)}")
    for x in [] if args.json else items:
        print(f"{x['site']:<20} {x['username'] or '':<32} {'secret' if x['has_secret'] else 'no secret':<9} "
              f"{x['backend']:<8} {x['notes'] or ''}".rstrip())
    return 0


def cmd_creds_rm(args: argparse.Namespace) -> int:
    from careeros.credentials import remove_credential

    try:
        ok = remove_credential(_settings(args), args.site)
    except (ValueError, RuntimeError) as err:
        print(f"creds rm: {err}", file=sys.stderr)
        return 1
    print(f"removed {args.site}" if ok else f"no credentials for {args.site!r}", file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def cmd_prune(args: argparse.Namespace) -> int:
    """--yes holds the pipeline lock (never deletes beside a batch); exit 6 = busy. A dry run only reads."""
    from contextlib import nullcontext

    from careeros.runs import locks

    s = _settings(args)
    dry = args.dry_run or not args.yes
    try:
        with nullcontext() if dry else locks.pipeline_lock(s, "cli:prune", note="prune", on_wait=_announce_wait):
            return _prune(s, args, dry)
    except locks.PipelineBusy as e:
        return _pipeline_busy(e)


def _prune(s: Settings, args: argparse.Namespace, dry: bool) -> int:
    from careeros import retention

    items = retention.plan(s)
    summary = retention.summarize(items)
    if args.json:
        freed = 0 if dry else retention.execute(s, items)
        if not dry:
            _snapshot_after_prune(s, freed)
        print(json.dumps({"dry_run": dry, "items": [i.to_dict() for i in items], "summary": summary,
                          "freed_bytes": freed}, indent=2))
        return 0
    if not items:
        if not dry:
            _snapshot_after_prune(s, 0)
        print("prune: nothing to remove")
        return 0
    for i in items:
        if i.run_id:
            what = "delete the whole run" if i.action == "delete_run" else f"delete {len(i.paths)} run log file(s)"
            print(f"run {i.run_id}  {what}  ({retention.human_bytes(i.bytes)})")
            continue
        what = (f"{len(i.paths)} screenshot(s): " + ", ".join(Path(p).name for p in i.paths[:4])
                + (" ..." if len(i.paths) > 4 else "")) if i.action == "delete_screenshots" else "trim posting.json to a stub"
        print(f"{i.job_id}  {what}  ({retention.human_bytes(i.bytes)})")
    total = (f"{summary['jobs']} job(s), " + (f"{summary['runs']} run(s), " if summary.get("runs") else "")
             + f"{summary['files']} file(s), {retention.human_bytes(summary['bytes'])}")
    if dry:
        print(f"\ndry run: would free {total}. Re-run with --yes to apply.")
        return 0
    freed = retention.execute(s, items)
    _snapshot_after_prune(s, freed)
    print(f"\npruned {total}; freed {retention.human_bytes(freed)}")
    return 0


def _snapshot_after_prune(s: Settings, freed: int) -> None:
    from careeros.runs.storage import snapshot_after_prune

    try:
        snapshot_after_prune(s, freed)
    except OSError as e:  # a snapshot must never make a prune fail
        print(f"prune: storage snapshot skipped ({e})", file=sys.stderr)


def _contacts_path(args: argparse.Namespace) -> tuple[Settings, Path | None]:
    s = _settings(args)
    f = Store(s).job_dir(args.job_id) / "contacts.json"
    if not f.exists():
        print(f"no contacts.json for job {args.job_id}; run /find-contacts first", file=sys.stderr)
        return s, None
    return s, f


def cmd_outreach_check(args: argparse.Namespace) -> int:
    s, f = _contacts_path(args)
    if f is None:
        return 1
    rows = check_contacts(json.loads(f.read_text(encoding="utf-8")), OutreachPolicy.from_settings(s))
    print(json.dumps({"job_id": args.job_id, "manual": sum(r["manual"] for r in rows),
                      "action_text": manual_action_text(rows), "contacts": rows}, indent=2))
    return 0


def cmd_outreach_targets(args: argparse.Namespace) -> int:
    """High-yield jobs for /find-contacts -> /draft-outreach (no outreach.json yet), best fit first."""
    from careeros.email_guess import outreach_targets

    s = _settings(args)
    store = Store(s)
    min_fit = args.min_fit if args.min_fit is not None else OutreachPolicy.from_settings(s).min_fit
    jobs = store.list_jobs()
    done = {j["job_id"] for j in jobs if (store.job_dir(j["job_id"]) / "outreach.json").exists()}
    out = outreach_targets(jobs, s.targets.get("tiers") or {}, min_fit, args.status or ["applied", "queued"],
                           done)[: args.top]
    if args.json:
        print(json.dumps(out, indent=2))
        return 0
    for j in out:
        print(f"{j['job_id']:<12} {j['status']:<10} {j['fit'] or '':>3} {j['tier'] or '-':<2} "
              f"{j['company'][:20]:<20} {j['title'][:45]}")
    print(f"\n{len(out)} outreach targets (min fit {min_fit}); next: /find-contacts then /draft-outreach per job")
    return 0


def cmd_outreach_emails(args: argparse.Namespace) -> int:
    """Fill contacts.json: Apollo.io (who + email, `creds set apollo`) -> Hunter.io (pattern, `creds set hunter`) ->
    pattern guesses. Keys are optional; credits used go to the job log. Never sends."""
    import urllib.error

    from careeros.credentials import get_credential
    from careeros.email_guess import (apollo_contacts, apollo_search_url, apply_to_contacts, company_domain,
                                      hunter_domain_search)
    from careeros.runs.atomic import write_json

    def key_for(site: str) -> str | None:
        try:
            return get_credential(s, site).get("password")
        except (KeyError, RuntimeError, ValueError):
            return None

    s = _settings(args)
    store = Store(s)
    p = store.load_posting(args.job_id)
    if not p:
        print(f"outreach emails: no posting for job {args.job_id}", file=sys.stderr)
        return 1
    f = store.job_dir(args.job_id) / "contacts.json"
    data = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {
        "job_id": args.job_id, "company": p.company, "contacts": []}
    domain, conf = (args.domain, "high") if args.domain else company_domain(s, p.company, p.url)
    if conf == "low" and data.get("domain") and data.get("domain_confidence") in ("high", "medium"):
        domain, conf = data["domain"], data["domain_confidence"]  # researched beats the `<name>.com` guess
    used = []
    apollo = None
    akey = None if args.no_apollo else key_for("apollo")
    if akey and conf != "high":
        print(f"apollo.io: skipped, domain {domain} is a guess (credits would go to the wrong company); "
              "rerun with --domain <company email domain>")
        akey = None
    if akey:
        try:
            apollo = apollo_contacts(akey, domain, enrich=args.enrich)
            print(f"apollo.io: {len(apollo)} people with email (search 0 credits, enrich <= {args.enrich} credits)")
            used.append(f"apollo search 0cr + enrich {len(apollo)}/{args.enrich}cr")
        except urllib.error.HTTPError as e:
            print(f"apollo.io: refused ({e.code}); free API needs a work-email account. Open search_urls.apollo_* "
                  "in contacts.json and paste names/emails back in chat")
            used.append(f"apollo search refused {e.code}")
        except (OSError, ValueError) as e:
            print(f"apollo.io: no answer ({type(e).__name__}); open search_urls.apollo_* by hand")
            used.append("apollo search failed")
    data.setdefault("search_urls", {}).update({"apollo_recruiter": apollo_search_url(p.company, "recruiter"),
                                               "apollo_hiring_manager": apollo_search_url(p.company, "engineering manager")})
    key = None if args.no_hunter else key_for("hunter")
    hunter = None
    if key:
        used.append("hunter domain search 1")
        hunter = hunter_domain_search(key, **({"domain": domain} if conf in ("high", "medium") else {"company": p.company}))
        print("hunter.io: " + (f"pattern {hunter.get('pattern')}, {len(hunter.get('emails') or [])} addresses"
                               if hunter else "no answer (quota, key or network); pattern guesses only"))
    else:
        print("no hunter key (optional: careeros creds set hunter --password-stdin); pattern guesses only")
    from careeros.email_guess import learned_pattern
    out = apply_to_contacts(data, domain, conf, hunter, apollo=apollo,
                            learned=learned_pattern(store.jobs_dir.parent / "email_patterns.json", domain))
    write_json(f, out)
    store.append_log(args.job_id, "outreach emails: " + ("; ".join(used) or "no provider keys, 0 credits"),
                     component="outreach")
    print(f"{len(out['contacts'])} contacts, domain {out['domain']} ({out['domain_confidence']}) -> {f}")
    return 0


NETWORK_OPEN = ["scored", "queued", "prepared", "needs_review"]


def cmd_network_import(args: argparse.Namespace) -> int:
    from careeros.network import find_export, import_csv, load_network, network_path

    s = _settings(args)
    src = Path(args.csv).expanduser() if args.csv else find_export(Path.home() / "Downloads")
    if src is None:
        print("network import: no Connections.csv or LinkedIn export .zip in ~/Downloads", file=sys.stderr)
        return 1
    try:
        n = import_csv(s, src)
    except (OSError, ValueError) as e:
        print(f"network import: {e}", file=sys.stderr)
        return 1
    with_co = sum(bool(c["company"]) for c in load_network(s))
    print(f"imported {n} connections ({with_co} with a company) -> {network_path(s)}")
    if not with_co:
        print("WARNING: LinkedIn export has no companies; matching uses search links", file=sys.stderr)
    return 0


def cmd_referral(args: argparse.Namespace) -> int:
    """Referral asks for dream-list jobs (`careeros/referral_first.py`)."""
    from careeros import referral_first as rf

    s = _settings(args)
    store = Store(s)
    if args.referral_cmd == "list":
        rows = [(jid, rf.load(s, jid)) for jid in store.iter_job_ids()]
        rows = [(jid, st) for jid, st in rows if st]
        for jid, st in rows:
            p = store.load_posting(jid)
            who = ", ".join(x["name"] for x in st.get("path") or []) or "-"
            print(f"{jid:<12} {st['state']:<9} "
                  f"{(p.company if p else '')[:20]:<20} {(p.title if p else '')[:40]:<40} {who}")
        print(f"\n{len(rows)} referral asks")
        return 0
    if not store.load_posting(args.job_id):
        print(f"referral: no job {args.job_id}", file=sys.stderr)
        return 1
    print(rf.mark_referred(s, args.job_id, note=args.note or ""))
    return 0


def cmd_network_match(args: argparse.Namespace) -> int:
    """Jobs where the candidate has a 1st-degree connection at the company (referral asks)."""
    from careeros.company_policy import Policy
    from careeros.network import load_network, match_jobs, referral_action_text

    s = _settings(args)
    conns = load_network(s)
    if not conns:
        print("no network yet: export LinkedIn Connections.csv, then `careeros network import <csv>`", file=sys.stderr)
        return 1
    wanted = set(args.status or NETWORK_OPEN)
    jobs = [j for j in Store(s).list_jobs() if (j["job_id"] == args.job if args.job else j["status"] in wanted)]
    matches = match_jobs(jobs, conns, Policy.from_settings(s).company_key)
    if args.actions:
        for m in matches:
            print(_add_action(s, referral_action_text(m), "referral", job_id=m["job_id"],
                              link=m["connections"][0]["url"], dedupe=True),
                  file=sys.stderr if args.json else sys.stdout)  # --json keeps stdout one JSON document
    if args.json:
        print(json.dumps(matches, indent=2))
    elif not args.actions:
        for m in matches:
            who = "; ".join(f"{c['name']} ({c['position']})" for c in m["connections"][:3])
            more = f" +{len(m['connections']) - 3}" if len(m["connections"]) > 3 else ""
            print(f"{m['job_id']:<12} {m['status']:<12} {m['fit'] or '':>3} {m['company'][:20]:<20} "
                  f"{m['title'][:40]:<40} {who}{more}")
        print(f"\n{len(matches)} jobs with a connection")
    return 0


def cmd_outreach_mark(args: argparse.Namespace) -> int:
    if args.degree is None and args.mutuals is None:
        print("outreach mark: give --degree and/or --mutuals", file=sys.stderr)
        return 2
    _, f = _contacts_path(args)
    if f is None:
        return 1
    try:
        c = mark_contact(f, args.name, degree=args.degree, mutuals=args.mutuals)
    except KeyError:
        print(f"no contact named {args.name!r} in {f}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"outreach mark: {e}", file=sys.stderr)
        return 2
    print(f"{c.get('name')}: degree={c.get('linkedin_degree')} mutuals={c.get('mutuals')}")
    return 0


def cmd_outreach_sent(args: argparse.Namespace) -> int:
    """Record a send the candidate did by hand: canonical `sent_at` on the drafts (career-os never sends)."""
    import json
    from datetime import date

    path = Store(_settings(args)).job_dir(args.job_id) / "outreach.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        drafts = [d for d in data["drafts"] if isinstance(d, dict)]
    except (OSError, ValueError, KeyError, TypeError):
        print(f"outreach sent: no readable drafts in {path}", file=sys.stderr)
        return 1
    hit = [d for d in drafts if not args.contact or str(d.get("contact") or "").lower() == args.contact.lower()]
    if not hit:
        print(f"outreach sent: no draft for contact {args.contact!r}", file=sys.stderr)
        return 1
    when = args.date or date.today().isoformat()
    for d in hit:
        d.update(sent=True, sent_by="candidate", sent_at=when)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(f"marked {len(hit)} draft(s) sent on {when}")
    return 0


def cmd_outreach_email_result(args: argparse.Namespace) -> int:
    """Delivered or bounced: learns the company's address format (data/email_patterns.json) and, on a bounce, moves the
    draft to the next untried guess. `5.2.1` (account inactive) means the format is right but the person left: hold."""
    import json
    from datetime import date

    from careeros.email_guess import email_candidates, learned_pattern, pattern_of, record_email_result

    store = Store(_settings(args))
    path = store.job_dir(args.job_id) / "outreach.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        hit = [d for d in data["drafts"] if isinstance(d, dict)
               and str(d.get("contact") or "").lower() == args.contact.lower()]
    except (OSError, ValueError, KeyError, TypeError):
        hit = []
    if len(hit) != 1 or not hit[0].get("to"):
        print(f"outreach email-result: no single draft with an address for {args.contact!r}", file=sys.stderr)
        return 1
    d, f = hit[0], store.jobs_dir.parent / "email_patterns.json"
    addr, name = str(d["to"]), str(d["contact"])
    inactive = bool(args.bounced and "5.2.1" in args.bounced)
    record_email_result(f, addr, name, ok=args.delivered or inactive)
    if args.bounced:
        # one record per bounce, read by the retro (rate, by pattern) and by bounce recovery (next address/contact)
        d.setdefault("bounced", []).append({"to": addr, "date": date.today().isoformat(), "error": args.bounced,
                                            "pattern": pattern_of(addr, name)})
        d.update(sent=False, gmail_draft_url=None)
        dom = addr.partition("@")[2]
        lp = learned_pattern(f, dom) or {}
        tried = {b.get("to") for b in d["bounced"]}
        nxt = [a for a in email_candidates(name, dom, lp.get("works"))
               if a not in tried and pattern_of(a, name) not in (lp.get("failed") or [])]
        if inactive or not nxt:
            d.update(hold=True, hold_reason="mailbox inactive: likely left; find a new contact" if inactive
                     else "every address guess bounced")
            print(f"{name}: held ({d['hold_reason']})")
        else:
            d.update(to=nxt[0], to_confidence="low")
            print(f"{name}: next try {nxt[0]}")
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


def cmd_outreach_kit(args: argparse.Namespace) -> int:
    """Send kit (markdown) for the given jobs, or every job with an unsent draft: links + copy blocks."""
    import json

    from careeros import high_odds as ho

    store = Store(_settings(args))
    ids = args.job_ids or sorted(p.parent.name for p in store.jobs_dir.glob("*/outreach.json"))
    kits = []
    for jid in ids:
        d = store.job_dir(jid)
        try:
            out = json.loads((d / "outreach.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            if args.job_ids:
                print(f"outreach kit: no readable drafts for {jid}", file=sys.stderr)
            continue
        try:
            contacts = json.loads((d / "contacts.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            contacts = {}
        p = store.load_posting(jid)
        kit = ho.send_kit(jid, p.title if p else "", out, contacts)
        if kit:
            kits.append(kit)
    print("\n\n".join(kits) if kits else "outreach kit: nothing unsent")
    return 0


def _outreach_ctx(s: Any) -> tuple[str, str, str]:
    """(from address, Keychain app password, candidate name) for Gmail drafts and sends."""
    import yaml

    from careeros import notify

    frm = notify.config(s)["email"]
    if not frm:
        raise SystemExit("set config/pipeline.yaml: notify.email and run `careeros notify setup` first")
    try:
        ident = (yaml.safe_load(Path(s.paths["profile"]).read_text(encoding="utf-8")) or {}).get("identity") or {}
    except OSError:
        ident = {}
    return frm, notify.keychain_password(frm), str(ident.get("name") or "Resume")


def _job_resume(job_dir: Path) -> Path | None:
    """The résumé that went with the application: the newest frozen submission, else the job's resume.pdf."""
    sub = sorted(job_dir.glob("submitted/*/resume.pdf"))
    return sub[-1] if sub else (job_dir / "resume.pdf" if (job_dir / "resume.pdf").exists() else None)


def cmd_outreach_panel(args: argparse.Namespace) -> int:
    """Send panel (markdown): every unsent email draft with Read / Mail app (iPhone or Mac) / Gmail draft / auto-send.
    `--gmail` first puts each unheld draft in Gmail Drafts with the résumé attached (once per draft)."""
    import imaplib
    import json

    from careeros import notify
    from careeros import outreach_send as osend

    s = _settings(args)
    store = Store(s)
    ids = args.job_ids or sorted(p.parent.name for p in store.jobs_dir.glob("*/outreach.json"))
    try:
        ctx = _outreach_ctx(s) if args.gmail else None
    except notify.NotifyError as e:  # no app password in the Keychain
        print(f"outreach panel: {e}", file=sys.stderr)
        return 1
    rows, index = [], {}
    for jid in ids:
        path = store.job_dir(jid) / "outreach.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        p = store.load_posting(jid)
        for d in data.get("drafts") or []:
            if not isinstance(d, dict) or d.get("sent") or not d.get("to") or not isinstance(d.get("email"), dict):
                continue
            if ctx and osend.mail_link(d) and not d.get("gmail_draft_url"):  # unheld and QA-passed only
                try:
                    _hunter_check(s, store, jid, d)
                except osend.SendError as e:  # switched or held: no Gmail draft to a dead address; row still shown
                    print(f"outreach panel: {e}", file=sys.stderr)
                else:
                    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")  # keep paid check
                    try:
                        d["gmail_draft_url"] = osend.gmail_draft(ctx[0], ctx[1], d, _job_resume(store.job_dir(jid)),
                                                                 ctx[2])
                    except (osend.SendError, imaplib.IMAP4.error, OSError) as e:
                        print(f"outreach panel: Gmail draft for {d.get('contact')} failed: {e}", file=sys.stderr)
                        return 1
                # saved per draft, so a later failure never loses a link (a rerun would duplicate the Gmail draft)
                path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            n = len(rows) + 1
            rows.append({"n": n, "job_id": jid, "company": p.company if p else "", "title": p.title if p else "",
                         "url": p.url if p else "", "draft": d, "gmail": d.get("gmail_draft_url")})
            index[str(n)] = {"job_id": jid, "contact": d.get("contact")}
    (store.jobs_dir.parent / "outreach_panel.json").write_text(json.dumps(index, indent=2), encoding="utf-8")
    print(osend.panel(rows) if rows else "outreach panel: nothing unsent")
    return 0


def _outreach_followup(args: argparse.Namespace, s: Any, store: Store, path: Path, data: dict, d: dict) -> int:
    """`outreach send --followup 7d|14d`: the follow-up text as a reply in the first email's Gmail thread (no résumé)."""
    import imaplib
    import json
    import smtplib

    from careeros import notify
    from careeros import outreach_send as osend
    from careeros.follow_ups import after_days, second_after_days

    kind, days = args.followup, {"after_days": after_days(s), "second_after_days": second_after_days(s)}
    try:
        cs = json.loads((store.job_dir(args.job_id) / "contacts.json").read_text(encoding="utf-8")).get("contacts") or []
    except (OSError, ValueError, AttributeError):
        cs = []
    replied = any(isinstance(c, dict) and c.get("replied") and str(c.get("name") or "").lower() == args.contact.lower()
                  for c in cs)
    try:
        if getattr(args, "dry_run", False):
            notes = osend.followup_check(d, kind, replied=replied, **days)
            m = osend.build_followup("(you)", d, kind, d.get("message_id"))
            print(f"[dry run] To: {m['To']}\nSubject: {m['Subject']}\nThreading: "
                  + (f"In-Reply-To {m['In-Reply-To']}" if m["In-Reply-To"] else "looked up in Sent Mail at send time")
                  + f"\n\n{m.get_content()}")
            for n in notes:
                print(f"note: {n}")
            return 0
        if not args.yes:
            print(osend.WARNING + " Re-run with --yes to send.", file=sys.stderr)
            return 1
        frm, pw, _ = _outreach_ctx(s)
        notes = osend.send_followup(frm, pw, d, kind, yes=True, replied=replied, **days)
    except (osend.SendError, notify.NotifyError, smtplib.SMTPException, imaplib.IMAP4.error, OSError) as e:
        print(f"outreach send: {e}", file=sys.stderr)
        return 1
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"sent {kind} follow-up to {d['to']} ({args.contact})")
    for n in notes:
        print(f"note: {n}")
    return 0


def _hunter_check(s: Settings, store: Store, jid: str, d: dict) -> None:
    """The one address gate for outreach (send, Gmail draft, `outreach qa`): outreach_send.require_verified. Trusted
    sources come from contacts.json (public page, Hunter/Apollo hit) and `data/email_patterns.json` (a pattern that
    delivered at this domain); otherwise one Hunter check on `to` only. Results teach email_patterns.json like a
    delivery or bounce. Raises SendError (draft held, LinkedIn fallback) when the address is not verified."""
    from careeros import outreach_send as osend
    from careeros.credentials import get_credential
    from careeros.email_guess import hunter_verify, learned_pattern, pattern_of, record_email_result

    try:
        key = get_credential(s, "hunter").get("password")
    except (KeyError, RuntimeError, ValueError):
        key = None
    try:
        root = json.loads((store.job_dir(jid) / "contacts.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        root = None
    contacts = root.get("contacts") if isinstance(root, dict) else None
    name, to = str(d.get("contact") or ""), str(d.get("to") or "")
    mine = next((c for c in contacts if isinstance(c, dict) and str(c.get("name") or "").lower() == name.lower()),
                {}) if isinstance(contacts, list) else {}
    real = bool(to) and str(mine.get("email") or "").lower() == to.lower() and (
        mine.get("email_confidence") == "verified" or bool(mine.get("email_source")))
    trusted = real or d.get("to_confidence") == "verified"
    f = store.jobs_dir.parent / "email_patterns.json"
    learned = learned_pattern(f, to.partition("@")[2]) or {}
    seen: dict[str, str | None] = {}

    def verify(addr: str) -> str | None:
        seen[addr] = hunter_verify(key, addr) if key else None
        return seen[addr]

    try:
        osend.require_verified(d, verify, trusted=trusted, pattern=pattern_of(to, name) if to else None,
                               learned_works=learned.get("works"))
    finally:
        for addr, st in seen.items():
            if st in ("valid", "invalid"):
                record_email_result(f, addr, name, ok=st == "valid")
        if seen:
            store.append_log(jid, f"hunter verify {len(seen)} x 0.5cr: " +
                             ", ".join(f"{a} {st}" for a, st in seen.items()), component="outreach")


def cmd_outreach_send(args: argparse.Namespace) -> int:
    """Send one approved draft now from the candidate's Gmail (résumé attached). Needs --yes; prints the warning."""
    import json
    import smtplib

    from careeros import notify
    from careeros import outreach_send as osend

    s = _settings(args)
    store = Store(s)
    path = store.job_dir(args.job_id) / "outreach.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    hit = [d for d in data.get("drafts") or [] if isinstance(d, dict)
           and str(d.get("contact") or "").lower() == args.contact.lower()]
    if len(hit) != 1:
        print(f"outreach send: no single draft for contact {args.contact!r}", file=sys.stderr)
        return 1
    if getattr(args, "followup", None):
        return _outreach_followup(args, s, store, path, data, hit[0])
    if hit[0].get("hold") and hit[0].get("hold_kind") != osend.HOLD_KIND:  # our own hold is re-judged below
        print(f"outreach send: {args.contact} is held ({hit[0].get('hold_reason') or 'unverified'}); fix the draft first",
              file=sys.stderr)
        return 1
    if not args.yes:
        print(osend.WARNING + " Re-run with --yes to send.", file=sys.stderr)
        return 1
    try:
        _hunter_check(s, store, args.job_id, hit[0])
    except osend.SendError as e:  # address switched or draft held: saved so the candidate sees why
        print(f"outreach send: {e}", file=sys.stderr)
        return 1
    finally:  # a paid check is kept even if Gmail fails below
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        frm, pw, name = _outreach_ctx(s)
        osend.send_now(frm, pw, hit[0], _job_resume(store.job_dir(args.job_id)), name, yes=True)
    except (osend.SendError, notify.NotifyError, smtplib.SMTPException, OSError) as e:  # one line; nothing recorded
        print(f"outreach send: {e}", file=sys.stderr)
        return 1
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"sent to {hit[0]['to']} ({args.contact})")
    return 0


def cmd_outreach_qa(args: argparse.Namespace) -> int:
    """REQ-162: gate every draft (length, banned phrases, sourced fact, bullet id, ask); stamp qa_pass/ready.
    `--line TEXT --contact NAME` records the candidate's own sentence. Prints a compose link per ready email."""
    import json

    from careeros import high_odds as ho

    s = _settings(args)
    path = Store(s).job_dir(args.job_id) / "outreach.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(f"outreach qa: no readable drafts in {path}", file=sys.stderr)
        return 1
    if args.line:
        hit = [d for d in data.get("drafts") or [] if isinstance(d, dict)
               and (not args.contact or str(d.get("contact") or "").lower() == args.contact.lower())]
        for d in hit:
            d["your_line"] = args.line.strip()
    ocfg = s.qa.get("outreach") if isinstance(s.qa.get("outreach"), dict) else {}
    probs = ho.gate_outreach(data, [str(b) for b in (s.qa.get("banned_phrases") or [])],
                             int(ocfg.get("after_apply_max_words") or ho.MAX_WORDS),
                             [str(x) for x in (ocfg.get("email_required_lines") or [])],
                             [str(x) for x in (ocfg.get("linkedin_banned_phrases") or [])])
    from careeros import outreach_send as osend
    for d in data.get("drafts") or []:  # every send link needs `ready`: an unverified address never gets one
        if isinstance(d, dict) and d.get("qa_pass") and not d.get("sent") and d.get("to") and (
                not d.get("hold") or d.get("hold_kind") == osend.HOLD_KIND):
            try:
                _hunter_check(s, Store(s), args.job_id, d)
            except osend.SendError as e:
                probs.append(str(e))
            d["ready"] = ho.draft_ready(d)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    for d in data.get("drafts") or []:
        if isinstance(d, dict):
            url = ho.compose_url(d)
            print(f"{d.get('contact')}: {'ready' if d.get('ready') else 'not ready'}"
                  + "" + (f"\n  send: {url}\n  iphone: {ho.compose_url(d, mail=True)}" if url else ""))
    for p in probs:
        print(f"  problem: {p}")
    return 1 if probs else 0


def cmd_notify(args: argparse.Namespace) -> int:
    """Email digest to yourself (REQ-155). The app password lives only in the macOS Keychain."""
    from careeros import notify

    s = _settings(args)
    try:
        if args.notify_cmd == "setup":
            email = (args.email or input("Your email address (the digest goes to you only): ")).strip()
            print("Paste a Gmail app password when `security` asks (it is stored in the Keychain, nowhere else).")
            notify.store_password(email)
            print(f"saved. Now set pipeline.yaml notify: {{enabled: true, email: {email}}}, then `careeros notify test`.")
            return 0
        c = notify.config(s)
        if args.notify_cmd == "digest":
            secs, today = notify.build_sections(s), datetime.now().date()
            print(notify.subject_for(secs) + "\n\n" + notify.render_text(secs, today, notify.footer(c)) if secs else "nothing to send: every section is empty")
            if secs and args.html:
                Path(args.html).write_text(notify.render_html(secs, today, notify.footer(c)), encoding="utf-8")
                print(f"\nHTML preview: {args.html}")
            return 0
        if not c["email"]:
            print("notify: set notify.email in config/pipeline.yaml first", file=sys.stderr)
            return 1
        notify.smtp_send(c, "career-os test", "If you can read this, the daily digest will reach you.",
                         notify.keychain_password(c["email"]))
        print(f"test email sent to {c['email']}")
        return 0
    except (notify.NotifyError, OSError) as e:
        print(f"notify: {e}", file=sys.stderr)
        return 1


def cmd_telemetry(args: argparse.Namespace) -> int:
    """Developer digest: where jobs get stuck (fill telemetry + pipeline stops). Separate from `notify digest`."""
    from careeros import notify, telemetry

    s = _settings(args)
    today = datetime.now().date()
    if args.telemetry_cmd == "analyze":
        raised = telemetry.maybe_analyze(s, today, force=True)
        print("\n".join(raised) if raised else "no recurring fill bottleneck to raise")
        return 0
    if args.telemetry_cmd == "retro":
        from careeros import retro

        if args.write:
            print(f"retro: {retro.maybe_retro(s, datetime.now(), force=True)} -> {retro.out_dir(s)}")
        else:
            print(retro.render(retro.compute(s, today), retro.last(s)), end="")
        return 0
    subject, body = telemetry.digest(s, today)
    print(subject + "\n\n" + body)
    if args.send:
        c = notify.config(s)
        if not c["email"]:
            print("telemetry: set notify.email in config/pipeline.yaml first", file=sys.stderr)
            return 1
        try:
            notify.smtp_send(c, *telemetry.digest_email(s, today)[:2], notify.keychain_password(c["email"]),
                             html=telemetry.digest_email(s, today)[2])
        except (notify.NotifyError, OSError) as e:
            print(f"telemetry: {e}", file=sys.stderr)
            return 1
        print(f"sent to {c['email']}")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    s = _settings(args)
    store = Store(s)
    jobs = store.list_jobs()
    print(f"jobs in data: {len(jobs)}   seen ids: {len(store.load_seen())}")
    by_status = Counter(j["status"] for j in jobs)
    print("by status: " + ", ".join(f"{k}={v}" for k, v in sorted(by_status.items(), key=lambda kv: STATUSES.index(kv[0]) if kv[0] in STATUSES else 99)))
    by_company = Counter(j["company"] for j in jobs)
    print("top companies: " + ", ".join(f"{k}={v}" for k, v in by_company.most_common(10)))
    by_cat = Counter(j["category"] or "unscored" for j in jobs)
    print("by category: " + ", ".join(f"{k}={v}" for k, v in by_cat.most_common()))
    tr = Tracker(settings=s)
    if tr.path.exists():
        cfg = tr.get_config()
        print(f"tracker: {tr.path}  rows={len(tr.list_jobs())}  open actions={len(tr.list_action_items())}  "
              f"last_scout={cfg.get('last_scout') or '-'}  last_sync={cfg.get('last_sync') or '-'}"
              + (f"  QUEUED={tr.pending_count()}" if tr.pending_count() else ""))
    else:
        print(f"tracker: not created ({tr.path}); run `careeros tracker init`")
    return 0


# --- runs (careeros.runs) -------------------------------------------------------------------------------

RUN_BUSY_EXIT = 5


def _fmt_minutes(sec: float | None) -> str:
    if sec is None:
        return "-"
    return f"{sec / 60:.0f}m" if sec >= 60 else f"{sec:.0f}s"


def _run_state(rs, run: dict) -> str:
    from careeros.runs.status import run_state

    return run_state(rs, run)


def _print_queue(items: list, limit: int) -> None:
    for r in items[:limit]:
        print(f"  {r['rank']:>3}. {r['job_id']:<12} {str(r.get('company') or '')[:18]:<18} "
              f"{str(r.get('title') or '')[:36]:<36} {r['score']:>6g}  {r['why']}")


@contextmanager
def _cancel_on_signals(hard: bool = False):
    """SIGINT/SIGTERM set a cancel event instead of killing the process, so a run stops at its next safe point
    (stop reason cancelled) and its headless `claude` child is ended with it, never orphaned. With `hard` (catch-up),
    the event is a CancelFlag and a signal raises KeyboardInterrupt when nothing watches the flag (scout, prune,
    between kinds) or when it is the second one."""
    import signal

    from careeros.runs.tick import CancelFlag

    cancel = CancelFlag()
    cancel.soft = not hard

    def handler(*_):
        if hard and (cancel.is_set() or not cancel.soft):
            cancel.set()
            raise KeyboardInterrupt
        cancel.set()

    old = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            old[sig] = signal.signal(sig, handler)
        except ValueError:  # not the main thread
            pass
    try:
        yield cancel
    finally:
        for sig, h in old.items():
            signal.signal(sig, h)


def _run_kind(args: argparse.Namespace, kind: str) -> int:
    from careeros.runs.config import budget_for, load_runs_config
    from careeros.runs.runner import CLEAN_STOPS, JobNotRunnable, RunBusy
    from careeros.readiness import NotReady
    from careeros.runs.service import run_batch

    s = _settings(args)
    cfg = load_runs_config(s)
    job_ids = args.job or None
    if job_ids and len(job_ids) > 1 and kind != "score":
        print(f"run {kind}: --job takes one job id", file=sys.stderr)
        return 2
    max_jobs = args.max_jobs if args.max_jobs is not None or not job_ids else len(job_ids)
    try:
        budget = budget_for(cfg, kind, preset=args.preset, max_jobs=max_jobs, max_minutes=args.max_minutes)
    except ValueError as e:
        print(f"run {kind}: {e}", file=sys.stderr)
        return 2
    echo = (lambda line: None) if args.json else print
    try:
        with _cancel_on_signals() as cancel:
            rec = run_batch(s, kind, budget, cfg=cfg, trigger=args.trigger, dry_run=args.dry_run, cancel=cancel,
                            echo=echo, job_ids=job_ids, force=args.force, run_id=args.run_id,
                            force_tailor=getattr(args, "force_tailor", False))
    except RunBusy as e:
        print(f"run {kind}: {e}; not started", file=sys.stderr)
        return RUN_BUSY_EXIT
    except NotReady as e:
        if args.json:
            print(json.dumps({"error": str(e), "kind": kind, "code": "not_ready", "items": e.items}, indent=2))
        return _not_ready(e)
    except JobNotRunnable as e:
        if args.json:
            print(json.dumps({"error": str(e), "kind": kind, "reasons": e.reasons}, indent=2))
        else:
            done = ("already", "status scored", "status queued", "status needs_review", "status prepared")
            hint = (" (--force reruns a job this stage already finished)" if kind != "apply"
                    and any(r.startswith(done) for r in e.reasons.values()) else "")
            print(f"{e}; not started{hint}", file=sys.stderr)
        return 2
    except ValueError as e:  # `run apply` without --job, `--force` without --job
        if args.json:
            print(json.dumps({"error": str(e), "kind": kind}))
        print(f"run {kind}: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(rec, indent=2, default=str))
    elif rec.get("dry_run"):
        b = rec["budget"]
        print(f"dry run: {kind} would take {len(rec['selected'])} of {rec['candidates']} candidate(s) "
              f"(preset {b['preset']}: max {b['max_jobs']} jobs, {b['max_minutes']:g} min)")
        if rec.get("scoring"):
            from careeros.runs.scoring import dry_run_line
            print(dry_run_line(rec["scoring"]))  # REQ-135: queue size, cap left, ETA
        _print_queue(rec["selected"], len(rec["selected"]))
        if rec["excluded"]:
            print(f"excluded: " + ", ".join(f"{e['job_id']} ({e['reason']})" for e in rec["excluded"][:10]))
        if rec.get("prefiltered"):
            print(f"prefiltered (hard filters, no session): " + ", ".join(
                f"{e['job_id']} ({', '.join(e['why'])})" for e in rec["prefiltered"][:10]))
    else:
        c = rec["counters"]
        print(f"run {rec['id']}: {rec['stop_reason']} — attempted {c['attempted']}, ok {c['ok']}, "
              f"failed {c['failed']}" + (f", locked {c['locked']}" if c.get("locked") else "")
              + (f" ({rec['detail']})" if rec.get("detail") else ""))
    if rec.get("dry_run"):
        return 0
    return 0 if rec["stop_reason"] in CLEAN_STOPS else 1


def cmd_run_score(args: argparse.Namespace) -> int:
    """Score the best-ranked `found` jobs with /score-job, one headless call each, within a budget."""
    return _run_kind(args, "score")


def cmd_run_prepare(args: argparse.Namespace) -> int:
    """/prepare-job the best-ranked scored jobs (fit-first within a company, company gate before each call)."""
    return _run_kind(args, "prepare")


def cmd_run_apply(args: argparse.Namespace) -> int:
    """/apply-job one prepared job (--job required; the skill submits or stages per runs.auto_submit)."""
    return _run_kind(args, "apply")


def cmd_run_cap(args: argparse.Namespace) -> int:
    """Today's apply cap: volume.max_applications_per_day x season_multiplier. --check exits 3 when reached."""
    from careeros.runs.policy import current_cap

    st = current_cap(_settings(args))
    if args.json:
        print(json.dumps(st))
    else:
        print(f"{st['date']}: {st['applied']}/{st['cap']} applications today ({st['remaining']} left; "
              f"{st['base']}/day x {st['multiplier']:g} this month)")
    return DAILY_CAP_EXIT if args.check and st["reached"] else 0


def cmd_run_list(args: argparse.Namespace) -> int:
    from careeros.runs.store import RunStore

    rs = RunStore(_settings(args))
    runs = rs.list_runs(kind=args.kind, limit=args.limit)
    for r in runs:
        r["state"] = _run_state(rs, r)
    if args.json:
        print(json.dumps(runs, indent=2, default=str))
        return 0
    if not runs:
        print("no runs yet")
        return 0
    print(f"{'id':<30} {'trigger':<9} {'state':<12} {'stop':<21} {'done':>9}  took")
    for r in runs:
        c = r.get("counters") or {}
        print(f"{r['id']:<30} {r.get('trigger', ''):<9} {r['state']:<12} {str(r.get('stop_reason') or '-'):<21} "
              f"{c.get('ok', 0):>3}/{c.get('attempted', 0):<3}{'':>2}  {_fmt_minutes(r.get('duration_s'))}")
    return 0


def cmd_run_show(args: argparse.Namespace) -> int:
    from careeros.runs.store import RunStore

    rs = RunStore(_settings(args))
    run = rs.load_run(args.run_id)
    if run is None:
        print(f"run {args.run_id} not found", file=sys.stderr)
        return 1
    run["state"] = _run_state(rs, run)
    atts = rs.load_attempts(args.run_id)
    if args.json:
        print(json.dumps({**run, "attempts": atts}, indent=2, default=str))
        return 0
    if args.log:
        print(rs.read_log(args.run_id).rstrip())
        return 0
    c = run.get("counters") or {}
    print(f"{run['id']}  {run['kind']} ({run['trigger']})  {run['state']}  stop={run.get('stop_reason') or '-'}")
    print(f"budget: {run['budget']}  started {run['started_at']}  took {_fmt_minutes(run.get('duration_s'))}")
    print(f"counters: " + ", ".join(f"{k}={v}" for k, v in c.items()))
    if run.get("detail"):
        print(f"detail: {run['detail']}")
    for a in atts:
        print(f"  [{a['n']}] {a['job_id']} {a['stage']:<7} {a['outcome']:<17} {_fmt_minutes(a.get('duration_s')):>5} "
              f"session {a.get('session_id') or '-'}" + (f"  {a['detail']}" if a.get("detail") else ""))
    return 0


def _run_status_data(s: Settings) -> dict:
    from careeros.runs.status import status_data

    return status_data(s)


def cmd_run_status(args: argparse.Namespace) -> int:
    """What is running, whether runs are paused, the last run of each kind and what goes next (and why)."""
    data = _run_status_data(_settings(args))
    if args.json:
        print(json.dumps(data, indent=2, default=str))
        return 0
    r = data["running"]
    print("running: " + (f"{r.get('owner')} ({r.get('note')}, pid {r.get('pid')}, since {r.get('acquired_at')})"
                         if r else "none"))
    p = data["paused"]
    print("paused: " + (f"yes, until {p.get('until') or 'resumed'} ({p.get('reason') or '-'})" if p else "no"))
    c = data["cap"]
    print(f"today: {c['applied']}/{c['cap']} applications ({c['remaining']} left); auto-submit "
          + ("on" if data["auto_submit"]["enabled"] else "off (runs never apply)"))
    for kind, prev in data["last"].items():
        print(f"last {kind}: " + (f"{prev['id']} {prev['state']} stop={prev.get('stop_reason') or '-'}"
                                  if prev else "never"))
    print("scheduled: " + ", ".join(f"{k} {v or 'off'}" for k, v in data["schedule"].items()))
    if data["catch_up"]:
        print("missed runs waiting: " + ", ".join(data["catch_up"]["kinds"]) + " -> `careeros run catch-up`")
    for kind, items in data["next"].items():
        print(f"next {kind} (preset {data['preset']}):" + ("" if items else " nothing waiting"))
        for i, it in enumerate(items, 1):
            print(f"  {i}. {it['job_id']} {it['company'][:18]} — {it['title'][:36]}: {it['why']}")
    return 0


def _lock_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--lock-token", help="token of the job lock you hold (default: $CAREEROS_LOCK_TOKEN)")
    p.add_argument("--force", action="store_true", help="change the job even while it is locked")


def _parse_until(v: str | None):
    """`+2h`, `+30m`, `+1d` or an ISO date/time (local when no offset) -> aware datetime; None = until resumed."""
    import re
    from datetime import timedelta, timezone

    if not v:
        return None
    m = re.fullmatch(r"\+(\d+(?:\.\d+)?)([mhd])", v.strip())
    if m:
        n, unit = float(m[1]), m[2]
        return datetime.now(timezone.utc) + timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[unit]: n})
    dt = datetime.fromisoformat(v)
    return dt if dt.tzinfo else dt.astimezone()


def cmd_run_pause(args: argparse.Namespace) -> int:
    """Pause every run: the running one stops before its next job (stop reason paused); ticks skip due slots."""
    from datetime import timezone

    from careeros.runs.store import RunStore

    try:
        until = _parse_until(args.until)
    except ValueError:
        print(f"run pause: --until {args.until!r}: use +2h, +30m, +1d or an ISO date/time", file=sys.stderr)
        return 2
    p = RunStore(_settings(args)).set_pause(until, args.reason or "", datetime.now(timezone.utc))
    print(f"runs paused until {p['until'] or 'you run `careeros run resume`'}")
    return 0


def cmd_run_resume(args: argparse.Namespace) -> int:
    from careeros.runs.store import RunStore

    print("runs resumed" if RunStore(_settings(args)).clear_pause() else "runs were not paused")
    return 0


def cmd_run_reset_failures(args: argparse.Namespace) -> int:
    """Clear a job's failure count so runs pick it up again; resolve its out-of-retries Action Item."""
    from careeros.runs.service import reset_failures

    out = reset_failures(_settings(args), args.kind, args.job_id)
    if args.json:
        print(json.dumps(out, indent=2))
    elif out["cleared"]:
        print(f"{args.job_id}: {args.kind} failures reset" +
              (f"; resolved Action Item(s) {', '.join(out['resolved'])}" if out["resolved"] else ""))
    else:
        print(f"{args.job_id}: no {args.kind} failures recorded")
    return 0


def cmd_run_catch_up(args: argparse.Namespace) -> int:
    """Start the pending catch-up (missed scheduled slots, collapsed into one record), or --dismiss it."""
    from careeros.runs.tick import load_catch_up, run_catch_up
    from careeros.runs.store import RunStore

    s = _settings(args)
    if args.dry_run:
        rec = load_catch_up(RunStore(s))
        print(json.dumps(rec, indent=2) if args.json else (
            "no missed runs" if not rec else "pending catch-up: " + ", ".join(
                f"{k} ({v.get('slots')} slot(s) since {v.get('first_missed')})" for k, v in rec["kinds"].items())))
        return 0
    try:
        with _cancel_on_signals(hard=True) as cancel:
            res = run_catch_up(s, dismiss=args.dismiss, echo=(lambda line: None) if args.json else print,
                               cancel=cancel)
    except RuntimeError as e:
        print(f"run catch-up: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("run catch-up: cancelled; missed runs that did not finish stay pending", file=sys.stderr)
        return 130
    if res.get("status") == "busy":
        print(json.dumps(res) if args.json else "run catch-up: a tick is running; try again in a moment",
              file=None if args.json else sys.stderr)
        return RUN_BUSY_EXIT
    if args.json:
        print(json.dumps(res, indent=2, default=str))
    elif args.dismiss:
        print("catch-up dismissed" if res["dismissed"] else "no missed runs")
    elif not res["ran"] and not res["left"]:
        print("no missed runs")
    else:
        for k, r in res["results"].items():
            print(f"{k}: {r['status']} {r['detail']}")
        if res["left"]:
            print(f"still pending (runner busy): {', '.join(res['left'])}")
    return 0


def cmd_tick(args: argparse.Namespace) -> int:
    """One scheduler tick (launchd calls this every schedule.tick_minutes). Idempotent."""
    from careeros.runs.tick import tick

    out = tick(_settings(args), dry_run=args.dry_run, echo=(lambda line: None) if args.json else print)
    if args.json:
        print(json.dumps(out, indent=2, default=str))
        return 0
    if out["status"] == "busy":
        print("tick: another tick is still running; nothing to do")
        return 0
    for d in out["decisions"]:
        res = out["results"].get(d["kind"])
        print(f"{d['kind']:<8} {d['action']:<12} " + (f"{res['status']}: {res['detail']}" if res else d["detail"]))
    return 0


def _schedule_env(s: Settings):
    import os
    import shutil

    from careeros.runs.schedule import load_schedule
    from careeros.runs.store import RunStore

    sc = load_schedule(s)
    claude = shutil.which("claude")
    dirs = [os.path.dirname(p) for p in (claude, sys.executable) if p]
    return sc, RunStore(s), claude, dirs


def cmd_schedule_install(args: argparse.Namespace) -> int:
    from careeros.runs import launchd

    s = _settings(args)
    sc, rs, claude, dirs = _schedule_env(s)
    plist = launchd.build_plist(label=sc.launchd_label, python=sys.executable, root=s.root, runs_dir=rs.dir,
                                tick_minutes=sc.tick_minutes, path_dirs=dirs)
    try:
        out = launchd.install(plist)
    except RuntimeError as e:
        print(f"schedule install: {e}", file=sys.stderr)
        return 1
    print(f"installed {out['plist']}: `careeros tick` every {sc.tick_minutes:g} min (logs in {rs.dir})")
    if not claude:
        print("warning: `claude` is not on PATH here; scheduled score/prepare runs will stop with doctor_failed",
              file=sys.stderr)
    return 0


def cmd_schedule_uninstall(args: argparse.Namespace) -> int:
    from careeros.runs import launchd

    sc, _, _, _ = _schedule_env(_settings(args))
    out = launchd.uninstall(sc.launchd_label)
    print(f"removed {out['plist']}" if out["removed"] else f"not installed ({out['plist']})")
    return 0


def cmd_schedule_status(args: argparse.Namespace) -> int:
    from careeros.runs import launchd
    from careeros.runs.tick import schedule_overview

    s = _settings(args)
    sc, _, _, _ = _schedule_env(s)
    data = {**launchd.status(sc.launchd_label), **schedule_overview(s)}
    if args.json:
        print(json.dumps(data, indent=2, default=str))
        return 0
    print(f"LaunchAgent {data['label']}: " + ("installed" if data["installed"] else "not installed")
          + (", loaded" if data["loaded"] else "") + f" ({data['plist']})")
    print(f"last tick: {data['last_tick'] or 'never'}" + ("   PAUSED" if data["paused"] else ""))
    for kind, at in data["next"].items():
        last = data["jobs"].get(kind) or {}
        print(f"  {kind:<8} next {at or 'disabled':<27} last {last.get('last_run') or '-'} "
              f"{last.get('last_status') or ''}")
    if data["catch_up"]:
        print("missed runs waiting: " + ", ".join(data["catch_up"]["kinds"]) + " -> `careeros run catch-up`")
    g = data["guard"]
    for cause, e in g["causes"].items():
        print(f"BLOCKED: {cause} since {e['since']} -> fix: {e['fix']} (push {e.get('push') or '-'})")
    wd = g["watchdog"]
    print(f"apply watchdog: last slot that applied {g['apply_ok_at'] or 'none yet'}"
          + (f"; ALERT sent {wd['sent_at']} (push {wd['push']})" if wd else f"; alerts after {g['watchdog_hours']}h")
          + f"; apply slots missed asleep < {g['wake_catch_up_hours']}h run on wake")
    return 0


def cmd_batch_create(args: argparse.Namespace) -> int:
    """Preview (--dry-run) or save a batch: which jobs run from which stage up to the stop point, and why the
    others are left out. Exit 2 when no job can run."""
    from careeros.runs import batches

    try:
        pairs = [js.split("=", 1) for js in args.job_stop or []]
        if any(len(p) != 2 for p in pairs):
            raise ValueError("--job-stop takes JOB_ID=STAGE")
        stops = dict(pairs)
        if len(stops) != len(pairs):
            raise ValueError("--job-stop: a job is given more than once")
        b = batches.create(_settings(args), args.job_ids, args.stop_at, name=args.name, dry_run=args.dry_run,
                           stops=stops)
    except ValueError as e:
        print(f"batch: {e}", file=sys.stderr)
        return 2
    return _print_batch(b, args.json)


def cmd_batch_show(args: argparse.Namespace) -> int:
    from careeros.runs import batches

    b = batches.load(_settings(args), args.batch_id)
    if b is None:
        print(f"batch {args.batch_id} not found", file=sys.stderr)
        return 1
    return _print_batch(b, args.json)


def cmd_batch_run(args: argparse.Namespace) -> int:
    """Work a saved batch's queue (the driver): one job at a time, one run per stage. exit 6 = already running."""
    from careeros.runs import batches

    try:
        with _cancel_on_signals() as cancel:
            b = batches.drive(_settings(args), args.batch_id, cancel=cancel,
                              echo=(lambda line: None) if args.json else print,
                              since=datetime.fromisoformat(args.since) if args.since else None)
    except batches.BatchBusy as e:
        print(f"batch: {e}", file=sys.stderr)
        return JOB_LOCKED_EXIT
    except ValueError as e:
        print(f"batch: {e}", file=sys.stderr)
        return 2
    return _print_batch(b, args.json)


def cmd_batch_control(args: argparse.Namespace) -> int:
    """pause | cancel | retry a batch (a request the running driver acts on, else applied at once)."""
    from careeros.runs import batches

    s = _settings(args)
    try:
        if args.batch_cmd == "retry":
            b = batches.retry(s, args.batch_id, args.job or None)
        else:
            b = batches.control(s, args.batch_id, args.batch_cmd)
    except batches.BatchBusy as e:
        print(f"batch: {e}", file=sys.stderr)
        return RUN_BUSY_EXIT
    except ValueError as e:
        print(f"batch: {e}", file=sys.stderr)
        return 2
    return _print_batch(b, args.json)


def _print_batch(b: dict, as_json: bool) -> int:
    if as_json:
        print(json.dumps(b, indent=2, default=str))
        return 0
    head = f"{b['id']}  {b['name']}  {b['status']}" if b.get("id") else "dry run"
    print(f"{head}  stop at {b['stop_at']}  {len(b['selected'])} selected, {len(b['excluded'])} excluded")
    for r in b["selected"]:
        sub = "auto-submit" if r["auto_submit"] else "no submit"
        state = f"  [{r['state']}: {r.get('reason') or ''}]" if r.get("state") not in (None, "pending") else ""
        cap = f"  (capped: {r['cap']})" if r.get("cap") else ""
        print(f"  {r['rank']:>3}. {r['job_id']}  {'>'.join(r['stages'])}  {sub}  {r['why']}{cap}{state}")
    for e in b["excluded"]:
        print(f"   -  {e['job_id']}  {e['reason']}")
    return 0


def cmd_storage(args: argparse.Namespace) -> int:
    """Disk use by category (postings, résumés/PDFs, screenshots, run logs, tracker, other) and free disk."""
    from careeros.retention import human_bytes
    from careeros.runs.storage import CATEGORIES, append_snapshot, measure
    from careeros.runs.store import RunStore

    s = _settings(args)
    m = measure(s)
    if args.snapshot:
        append_snapshot(RunStore(s), m, trigger="manual")
    if args.json:
        print(json.dumps(m, indent=2))
        return 0
    for c in CATEGORIES:
        share = m["bytes"][c] / m["total"] * 100 if m["total"] else 0
        print(f"  {c:<13} {human_bytes(m['bytes'][c]):>10}  {share:5.1f}%")
    d = m["disk"]
    print(f"  {'total':<13} {human_bytes(m['total']):>10}\ndisk free: {human_bytes(d['free'])} of "
          f"{human_bytes(d['total'])} ({d['free_pct']}%)" + ("\nsnapshot saved" if args.snapshot else ""))
    return 0


def cmd_advise(args: argparse.Namespace) -> int:
    """Suggestions from storage history and run history. Never changes anything (see `advise apply`)."""
    from datetime import timezone

    from careeros.retention import human_bytes
    from careeros.runs.advisor import advise

    out = advise(_settings(args), datetime.now(timezone.utc))
    if args.json:
        print(json.dumps(out, indent=2, default=str))
        return 0
    st, rn = out["storage"], out["runs"]
    if st["ready"]:
        p = st["projection"]
        print(f"storage: {human_bytes(st['current'])} now, {human_bytes(p['30d'])} in 30 days, "
              f"{human_bytes(p['90d'])} in 90 days (budget {human_bytes(st['budget'])})")
    else:
        print(f"storage: collecting data ({st['days']} of {st['need_days']} days of snapshots)")
    if not rn["ready"]:
        print(f"runs: collecting data (advice after {rn['min_runs']} runs of a kind)")
    for kind, m in rn["metrics"].items():
        print(f"{kind}: {m['runs']} runs, {m['attempts']} jobs, avg {m['avg_job_s']:.0f}s/job, "
              f"failures {m['failure_rate']:.0%}, budget used {m['budget_used']:.0%}")
    sk = out["skips"]
    if sk["skipped"]:
        print(f"skipped {sk['skipped']}: " + ", ".join(f"{x['reason']} {x['count']}" for x in sk["reasons"][:5]))
    if sk["skills"]["scorer_misses"]:
        print("scorer misses (master.yaml already shows these): "
              + ", ".join(f"{x['skill']} {x['count']}" for x in sk["skills"]["scorer_misses"]))
    if not out["recommendations"]:
        print("no recommendations")
    for r in out["recommendations"]:
        c = r["change"]
        how = (f"  -> `careeros advise apply {r['id']}`: {c['path']}: {c['from']} -> {c['to']}" if c
               else "  (advice only)")
        print(f"[{r['severity']}] {r['id']}: {r['title']}. {r['why']}\n{how}")
    return 0


def cmd_advise_apply(args: argparse.Namespace) -> int:
    """Apply ONE recommendation's YAML change to config/pipeline.yaml (comments kept, validated, rolled back on error)."""
    from datetime import timezone

    from careeros.runs.advisor import apply_recommendation
    from careeros.runs.locks import LockBusy

    try:
        out = apply_recommendation(_settings(args), args.id, datetime.now(timezone.utc))
    except LookupError as e:
        print(f"advise apply: {e.args[0]}", file=sys.stderr)
        return 1
    except LockBusy:
        print("advise apply: another config save is in progress; config left unchanged, try again", file=sys.stderr)
        return 1
    except (ConfigError, ValueError) as e:
        msg = str(e)
        print(f"advise apply: {msg}" + ("" if "advice only" in msg else "; config left unchanged"), file=sys.stderr)
        return 1
    print(f"{out['file']}: {out['path']}: {out['from']} -> {out['to']}")
    return 0


def _sync_root(args: argparse.Namespace) -> Path:
    from careeros.sync import git_root

    return git_root(Path(args.root).resolve() if getattr(args, "root", None) else Path.cwd())


def cmd_sync_status(args: argparse.Namespace) -> int:
    """Exit 0 in sync, 1 behind the template, 2 drift (files to port to the template). Needs no setup."""
    from careeros.sync import SyncError, compute_status, format_status

    try:
        st = compute_status(_sync_root(args), remote=args.remote, template_branch=args.template_branch,
                            fetch=not args.no_fetch)
    except SyncError as e:
        print(f"sync status: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"ref": st.ref, "behind": st.behind, "drift": st.drift, "exit_code": st.exit_code},
                         indent=2))
    else:
        print("\n".join(format_status(st)))
    return st.exit_code


def cmd_sync_pull(args: argparse.Namespace) -> int:
    from careeros.sync import SyncError, pull

    try:
        res = pull(_sync_root(args), remote=args.remote, template_branch=args.template_branch, base=args.base,
                   branch=args.branch, checks=not args.no_checks)
    except SyncError as e:
        print(f"sync pull: {e}", file=sys.stderr)
        return 1
    if res.lines:
        print("\n".join(res.lines))
    if res.err:
        print("\n".join(res.err), file=sys.stderr)
    return res.code


def cmd_sync_install_hook(args: argparse.Namespace) -> int:
    from careeros.sync import SyncError, hook_path, install_hook

    try:
        hook = hook_path(_sync_root(args))
        what = install_hook(hook, sys.executable, force=args.force)
    except SyncError as e:
        print(f"sync install-hook: {e}", file=sys.stderr)
        return 1
    print(f"{what}: {hook}")
    return 0


def cmd_sync_check_template_push(args: argparse.Namespace) -> int:
    """pre-push hook body: reads the ref updates on stdin; exit 1 when personal paths would reach the template."""
    from careeros.sync import SyncError, check_push

    try:
        errors = check_push(_sync_root(args), args.url, sys.stdin.read(), remote=args.remote_name)
    except SyncError as e:
        print(f"BLOCKED: careeros push guard failed: {e}", file=sys.stderr)
        return 1
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    """Local web app over the same files (docs/_archive/UI.md). Needs the optional extra: pip install -e ".[ui]"."""
    try:
        import fastapi  # noqa: F401
        import uvicorn  # noqa: F401
        import watchfiles  # noqa: F401
    except ImportError as e:
        print(f"careeros ui: missing {e.name}; install the UI extra: .venv/bin/pip install -e \".[ui]\"",
              file=sys.stderr)
        return 1
    from careeros.ui.server import serve

    return serve(_settings(args), port=args.port, host=args.host, reindex=args.reindex,
                 open_browser=False if args.no_open else None)


def _run_budget_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--preset", choices=("small", "medium", "large", "max", "custom"),
                   help="budget preset from pipeline.yaml runs.presets (default: runs.preset)")
    p.add_argument("--max-jobs", type=int, help="override the preset's job count")
    p.add_argument("--max-minutes", type=float, help="override the preset's wall-clock minutes")
    p.add_argument("--dry-run", action="store_true", help="rank and show what would run, with the reasons; run nothing")
    p.add_argument("--job", metavar="JOB_ID", action="append", help="run this one job only (exit 2 with the reason "
                   "if it is not a candidate; repeatable for score); locks, pruned and the company gate still apply")
    p.add_argument("--force", action="store_true", help="with --job: rerun a job that is already scored/prepared")
    p.add_argument("--force-tailor", action="store_true", help=argparse.SUPPRESS)  # DEC-021 "Tailor instead"
    p.add_argument("--trigger", choices=("manual", "schedule", "catch_up"), default="manual", help=argparse.SUPPRESS)
    p.add_argument("--run-id", help=argparse.SUPPRESS)  # the UI names the run it spawns so it can stream it
    p.add_argument("--json", action="store_true")


def cmd_freelance(args: argparse.Namespace) -> int:
    import smtplib

    from careeros import freelance, notify

    s, extra = _settings(args), None
    try:
        if args.add:
            if not (args.url and args.title):
                print("freelance run: --add needs --url and --title", file=sys.stderr)
                return 2
            text = Path(args.add).read_text(encoding="utf-8")
            extra = [freelance.lead("pasted", args.url, args.title, text, contract=True)]
        res = freelance.run(s, send=not args.no_send, extra=extra)
    except (ValueError, OSError, notify.NotifyError, smtplib.SMTPException) as e:
        print(f"freelance run: {e}", file=sys.stderr)
        return 1
    print(f"{res['drafts']} drafts, {res['also']} more, dropped {res['dropped']}, "
          f"{'emailed' if res['sent'] else 'not emailed'}: {res['file']}")
    for n in res["notes"]:
        print(f"note: {n}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="careeros", description="career-os job-search automation")
    p.add_argument("--root", help="repo root (default: auto-detect)")
    sub = p.add_subparsers(dest="cmd", required=True)

    it = sub.add_parser("init", help="create profile/ and config/ (copy examples, or --link your private dir)")
    it.add_argument("--link", metavar="DIR", help="symlink profile/, config/ (and CLAUDE.local.md) from DIR instead of copying")
    it.set_defaults(fn=cmd_init)

    vw = sub.add_parser("view", help="write data/views/ tab pages: setup or documents, jobs, applications (no AI)")
    vw.add_argument("--open", action="store_true", help="open it with the OS")
    vw.set_defaults(fn=cmd_view)
    dr = sub.add_parser("doctor", help="check setup: files, example data left, tools (exit 1 on any FAIL)")
    dr.add_argument("--quiet", action="store_true", help="print only FAIL lines (nothing when all good)")
    dr.set_defaults(fn=cmd_doctor)

    sc = sub.add_parser("scout", help="fetch postings from configured boards")
    sc.add_argument("--only", nargs="*", help="limit to company names or slugs")
    sc.add_argument("--sync", action="store_true", help="upsert new postings into tracker")
    sc.set_defaults(fn=cmd_scout)

    tr = sub.add_parser("tracker", help="JobTracker.xlsx ops")
    trs = tr.add_subparsers(dest="tracker_cmd", required=True)
    ti = trs.add_parser("init")
    ti.add_argument("--force", action="store_true")
    ti.set_defaults(fn=cmd_tracker_init)
    trs.add_parser("sync").set_defaults(fn=cmd_tracker_sync)
    trs.add_parser("flush").set_defaults(fn=cmd_tracker_flush)
    trs.add_parser("contacts", help="sync the Contacts sheet from outreach.json (also runs after outreach send/sent/email-result)").set_defaults(fn=cmd_tracker_contacts)
    tac = trs.add_parser("applied-count", help="applications within --days to a company (or all); prints an integer")
    tac.add_argument("company", nargs="?", help="company name (normalized match); omit for all companies")
    tac.add_argument("--days", type=int, default=90)
    tac.set_defaults(fn=cmd_tracker_applied_count)
    tsh = trs.add_parser("show", help="one Jobs row as JSON (e.g. the Override column); null if absent")
    tsh.add_argument("job_id")
    tsh.add_argument("--json", action="store_true", help="JSON output (the only format)")
    tsh.set_defaults(fn=cmd_tracker_show)
    tup = trs.add_parser("upsert", help="create/update one Jobs row: --field Header=value (repeatable)")
    tup.add_argument("job_id")
    tup.add_argument("--field", action="append", metavar="KEY=VALUE",
                     help="column header or snake_case key, e.g. DateApplied=today Status=applied ATS=greenhouse")
    _lock_args(tup)
    tup.set_defaults(fn=cmd_tracker_upsert)

    jobs = sub.add_parser("jobs")
    js = jobs.add_subparsers(dest="jobs_cmd", required=True)
    jl = js.add_parser("list")
    jl.add_argument("--status", choices=STATUSES, action="append",
                    help="repeat to list several statuses together (e.g. --status found --status scored)")
    jl.add_argument("--json", action="store_true")
    jl.add_argument("--order", choices=["urgent"],
                    help="urgent: jobs that must go now (deadline / cluster) first, then by close date, then fit")
    jl.set_defaults(fn=cmd_jobs_list)
    jr = js.add_parser("recredit", help="move missing skills the profile evidences (match.synonyms/implies) to "
                       "matched on low-fit skips; recompute fit + decision under current thresholds (dry run unless --write)")
    jr.add_argument("job_ids", nargs="*", help="limit to these jobs (default: every low-fit skip)")
    jr.add_argument("--min-fit", type=int, default=0, help="only skips with fit >= this (default 0: every low-fit skip)")
    jr.add_argument("--write", action="store_true", help="rewrite score.json; flipped jobs go back to scored")
    jr.add_argument("--json", action="store_true")
    jr.set_defaults(fn=cmd_jobs_recredit)

    co = sub.add_parser("company", help="per-company caps, rejection cooldown, close dates (exit 3 = blocked)")
    cos = co.add_subparsers(dest="company_cmd", required=True)
    csl = cos.add_parser("slots", help="applications used / allowed in the window, and how candidates rank")
    csl.add_argument("company")
    csl.add_argument("--json", action="store_true")
    csl.set_defaults(fn=cmd_company_slots)
    cgt = cos.add_parser("gate", help="may this job be prepared/submitted now? exit 0 allowed, 3 blocked")
    cgt.add_argument("job_id")
    cgt.add_argument("--json", action="store_true")
    cgt.set_defaults(fn=cmd_company_gate)
    cac = cos.add_parser("active", help="other live applications at a company + the recruiter note")
    cac.add_argument("company")
    cac.add_argument("--exclude", metavar="JOB_ID", help="the job the email is about")
    cac.add_argument("--json", action="store_true")
    cac.set_defaults(fn=cmd_company_active)
    crq = cos.add_parser("requeue", help="skipped company_cap/cooldown jobs whose gate is open now -> scored")
    crq.add_argument("--company")
    crq.add_argument("--dry-run", action="store_true")
    crq.add_argument("--json", action="store_true")
    crq.set_defaults(fn=cmd_company_requeue)
    cfb = cos.add_parser("find-board", help="find companies' greenhouse/ashby/lever boards; prints boards: lines")
    cfb.add_argument("names", nargs="*")
    cfb.add_argument("--file", help="one company name per line")
    cfb.add_argument("--json", action="store_true")
    cfb.set_defaults(fn=cmd_company_find_board)

    job = sub.add_parser("job")
    jbs = job.add_subparsers(dest="job_cmd", required=True)
    jad = jbs.add_parser("add", help="store one posting from a URL (Greenhouse/Lever/Ashby, else a plain page) "
                                     "or --from-alert JSON [{title, company, url}] from LinkedIn/Indeed alert emails")
    jad.add_argument("url", nargs="?")
    jad.add_argument("--from-alert", metavar="FILE|-")
    jad.set_defaults(fn=cmd_job_add)
    jds = jbs.add_parser("describe", help="attach pasted posting text to a job added from an alert; makes it scoreable")
    jds.add_argument("job_id")
    jds.add_argument("--text-file", required=True, metavar="PATH|-")
    jds.set_defaults(fn=cmd_job_describe)
    jsh = jbs.add_parser("show")
    jsh.add_argument("job_id")
    jsh.add_argument("--full", action="store_true")
    jsh.set_defaults(fn=cmd_job_show)
    jst = jbs.add_parser("status", help="set status in status.json and the tracker row")
    jst.add_argument("job_id")
    jst.add_argument("status", choices=STATUSES)
    jst.add_argument("--note")
    jst.add_argument("--channel", choices=CHANNELS, help="how the application reached the employer (default cold)")
    jst.add_argument("--referral-contact", help="contact id of the referrer, with --channel")
    _lock_args(jst)
    jst.set_defaults(fn=cmd_job_status)
    rj = sub.add_parser("rejection", help="rejection notes: what, if anything, each rejection teaches")
    rjs = rj.add_subparsers(dest="rjcmd", required=True)
    rja = rjs.add_parser("add", help="write rejection.json for a rejected job (inbox-sync calls this)")
    rja.add_argument("job_id")
    rja.add_argument("--class", dest="cls", required=True, help="no_signal | filled_or_closed | fit_gap | knockout | "
                     "after_interview | company_pattern")
    rja.add_argument("--evidence", required=True, help="the email's own words (or the posting line) behind the class")
    rja.add_argument("--lesson", help="one line to act on, only when there is one")
    rja.set_defaults(fn=cmd_rejection_add)
    rjr = rjs.add_parser("report", help="classes, fast rejections (<=2 days), repeat companies, lessons, unreviewed")
    rjr.add_argument("--json", action="store_true")
    rjr.set_defaults(fn=cmd_rejection_report)
    yl = sub.add_parser("yield", help="application yield data")
    yls = yl.add_subparsers(dest="ycmd", required=True)
    yr = yls.add_parser("report", help="per-channel applications, interviews, rate with Wilson 95% interval")
    yr.add_argument("--json", action="store_true")
    yr.set_defaults(fn=cmd_yield_report)
    jfz = jbs.add_parser("freeze", help="keep an as-submitted copy of the documents under submitted/<stamp>/")
    jfz.add_argument("job_id")
    jfz.add_argument("--reason", choices=("submitted", "assisted_stop", "manual"),
                     help="default: from apply_session.json, else manual")
    jfz.add_argument("--answers-json", help="file or - (stdin): [{label, value, source}] or {label: value}")
    _lock_args(jfz)
    jfz.set_defaults(fn=cmd_job_freeze)
    jhf = jbs.add_parser("filters", help="score-job hard filters in code; a fail writes a skip score.json (exit 3)")
    jhf.add_argument("job_id")
    jhf.set_defaults(fn=cmd_job_filters)
    jci = jbs.add_parser("clear-injection", help="I checked it: allow prepare/apply on a job flagged as a "
                                                   "possible prompt injection (flags.json)")
    jci.add_argument("job_id")
    jci.set_defaults(fn=cmd_job_clear_injection)
    jlk = jbs.add_parser("lock", help="take the per-job lock (exit 6 if held): runs and prepare/apply skills use it")
    jlk.add_argument("job_id")
    jlk.add_argument("--owner", default="manual", help="who holds it, e.g. prepare-job")
    jlk.add_argument("--ttl-minutes", type=float, help="expires after this long (default runs.job_lock_minutes)")
    jlk.add_argument("--token", help="re-enter a lock you hold (default: $CAREEROS_LOCK_TOKEN)")
    jlk.add_argument("--note")
    jlk.add_argument("--json", action="store_true")
    jlk.set_defaults(fn=cmd_job_lock)
    jul = jbs.add_parser("unlock", help="release the per-job lock (needs its token, or --force)")
    jul.add_argument("job_id")
    jul.add_argument("--token", help="default: $CAREEROS_LOCK_TOKEN")
    jul.add_argument("--force", action="store_true")
    jul.set_defaults(fn=cmd_job_unlock)
    jck = jbs.add_parser("check", help="is the job locked? exit 0 free, 6 held")
    jck.add_argument("job_id")
    jck.add_argument("--json", action="store_true")
    jck.set_defaults(fn=cmd_job_check)

    act = sub.add_parser("action")
    acs = act.add_subparsers(dest="action_cmd", required=True)
    aa = acs.add_parser("add")
    aa.add_argument("what")
    aa.add_argument("--type", choices=ACTION_TYPES, default="other")
    aa.add_argument("--job")
    aa.add_argument("--company")
    aa.add_argument("--role")
    aa.add_argument("--link")
    aa.add_argument("--priority", choices=["H", "M", "L"], default="M")
    aa.add_argument("--needs", choices=ACTION_NEEDS, default="anytime", help="what you need on hand: laptop | phone | anytime")
    aa.add_argument("--due", type=lambda v: date.fromisoformat(v).isoformat(), help="YYYY-MM-DD deadline (digest Deadlines + next-round subject)")
    aa.add_argument("--due-reason", help="why it is due then, e.g. 'assessment due'")
    aa.add_argument("--dedupe", action="store_true",
                    help="no-op (print existing id) if an open item with the same --job and --type already exists")
    aa.set_defaults(fn=cmd_action_add)
    al = acs.add_parser("list")
    al.add_argument("--all", action="store_true")
    al.add_argument("--type", choices=ACTION_TYPES, help="only items of this type (digest paste-prompts use it)")
    al.add_argument("--job", help="only items for this job id")
    al.set_defaults(fn=cmd_action_list)
    ad = acs.add_parser("done")
    ad.add_argument("id")
    ad.add_argument("--answer", help="for a question/salary item: learn this answer (standard_answers.yaml + the "
                                     "job's answers.json) before closing it")
    ad.add_argument("--scope", choices=("general", "company"), default="general", help="with --answer: where it applies")
    ad.add_argument("--company", help="with --answer: learn for this company only (default: the item's company when --scope company)")
    ad.set_defaults(fn=cmd_action_done)
    ap = acs.add_parser("prune", help="close open items that no longer apply (job over, duplicates); never deletes")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.set_defaults(fn=cmd_action_prune)

    lrn = sub.add_parser("learn", help="remember answers and hurdles so the next application asks less")
    lrs = lrn.add_subparsers(dest="learn_cmd", required=True)
    la = lrs.add_parser("answer", help="add one answer to profile/standard_answers.yaml (and the job's answers.json)")
    la.add_argument("question")
    la.add_argument("answer")
    la.add_argument("--job", help="job id it was asked on (goes in the note and answers.json)")
    la.add_argument("--key", help="entry key (default: a slug of the question)")
    la.add_argument("--match", action="append", help="regex the question must match (repeatable; default: the question itself)")
    la.add_argument("--company", help="only for this company (company_answers block)")
    la.add_argument("--scope", choices=("general", "company"), default="general")
    la.add_argument("--eeo", action="store_true", help="write the eeo block value --key (or the slug) instead")
    la.add_argument("--json", action="store_true")
    la.set_defaults(fn=cmd_learn_answer)
    ll = lrs.add_parser("lesson", help="record a hurdle hit on an ATS / at a company (profile/apply_lessons.yaml)")
    ll.add_argument("text")
    ll.add_argument("--ats", choices=("workday", "greenhouse", "lever", "ashby", "custom"))
    ll.add_argument("--company")
    ll.add_argument("--job")
    ll.add_argument("--tag", action="append", default=[])
    ll.add_argument("--json", action="store_true")
    ll.set_defaults(fn=cmd_learn_lesson)
    # résumé store (TASK-007)
    rs = sub.add_parser("resume", help="résumés under profile/resumes (one master, variants, versions)")
    rss = rs.add_subparsers(dest="resume_cmd", required=True)
    rsl = rss.add_parser("list", help="name, type, latest version, date")
    rsl.add_argument("--json", action="store_true")
    rsl.set_defaults(fn=cmd_resume_list)
    rsq = rss.add_parser("questions", help="must-haves your profile does not show, ranked by jobs they would unlock (read-only)")
    rsq.add_argument("--top", type=int, default=10)
    rsq.add_argument("--json", action="store_true")
    rsq.set_defaults(fn=cmd_resume_questions)
    rsa = rss.add_parser("add", help="store a PDF/DOCX résumé (<=5 MB) as v1; the first one becomes master")
    rsa.add_argument("file")
    rsa.add_argument("--name")
    rsa.add_argument("--type", choices=("master", "variant", "other", "tailored"))
    rsa.add_argument("--json", action="store_true")
    rsa.set_defaults(fn=cmd_resume_add)
    rsm = rss.add_parser("match", help="match score 0-100 of every résumé vs a job, best first (no LLM)")
    rsm.add_argument("job_id")
    rsm.add_argument("--threshold", type=_percent, help="override thresholds.min_match (targets.yaml) for this check")
    rsm.add_argument("--json", action="store_true")
    rsm.set_defaults(fn=cmd_resume_match)
    rsp = rss.add_parser("pick", help="reuse / tweak / tailor decision for a job -> resume_choice.json (no LLM)")
    rsp.add_argument("job_id")
    rsp.add_argument("--threshold", type=_percent, help="override thresholds.min_match (targets.yaml) for this check")
    rsp.add_argument("--json", action="store_true")
    rsp.set_defaults(fn=cmd_resume_pick)
    rsp = rss.add_parser("shortlist", help="deterministic bullet shortlist for a job -> bullet_shortlist.json (no LLM)")
    rsp.add_argument("job_id", nargs="?")
    rsp.add_argument("--compare", action="store_true", help="shortlist vs the existing résumé of every QA-passed job")
    rsp.add_argument("--json", action="store_true")
    rsp.set_defaults(fn=cmd_resume_shortlist)
    rsp = rss.add_parser("propose-master", help="validate a proposed master.yaml -> profile/master.proposed.yaml "
                         "(pending until approved; used by the extract-master skill)")
    rsp.add_argument("file")
    rsp.set_defaults(fn=cmd_resume_propose_master)
    rsp = rss.add_parser("keep-master", help="keep profile/master.yaml as is: drop any proposal, mark it synced "
                         "with the master résumé")
    rsp.set_defaults(fn=cmd_resume_keep_master)
    rsp = rss.add_parser("approve-look", help="approve how the master résumé looks (gate for prepare/apply)")
    rsp.set_defaults(fn=cmd_resume_approve_look)
    rsp = rss.add_parser("look-check", help="exit 7 until the master résumé look is approved (prepare-job Step 0)")
    rsp.set_defaults(fn=cmd_resume_look_check)
    rsp = rss.add_parser("import-save", help="guard an uploaded résumé's structured resume.json -> v2 (DEC-019; "
                         "used by the extract-master skill)")
    rsp.add_argument("rid")
    rsp.add_argument("file")
    rsp.set_defaults(fn=cmd_resume_import_save)
    for name, hlp, extra in (
            ("feedback", "review state + feedback items (JSON)", ()),
            ("review-save", "save a review's items from a JSON list of {section, issue, suggestion, quote?, kind? content|format}", ("file",)),
            ("apply-edit", "guarded AI rewrite of one item, written from version <base> -> new version "
             "(exit 1 + reasons if refused or <base> is not the latest)", ("item", "base", "file")),
            ("redraft", "replace a commented item's suggestion", ("item", "suggestion"))):
        sp = rss.add_parser(name, help=hlp)
        sp.add_argument("rid")
        for a in extra:
            sp.add_argument(a)
        sp.set_defaults(fn=cmd_resume_feedback)
    sp = rss.add_parser("rule-add", help="save one general résumé-writing rule to profile/resume_feedback.md "
                        "(exit 1 if it has numbers or a confidential term)")
    sp.add_argument("heading")
    sp.add_argument("rule")
    sp.set_defaults(fn=cmd_resume_rule_add)
    sp = rss.add_parser("annotations", help="draft {rev, resume, draft} + its annotations as items (JSON)")
    sp.add_argument("rid")
    sp.set_defaults(fn=cmd_resume_annotate)
    sp = rss.add_parser("annotate", help="AI suggestion/comment on a draft bullet id or text field (author=ai, "
                        "status open; never edits the draft)")
    sp.add_argument("rid")
    sp.add_argument("kind", choices=("suggestion", "comment"))
    sp.add_argument("--target", help="bullet id or top-level text field (required for a suggestion)")
    sp.add_argument("--proposed", help="suggestion: the replacement text")
    sp.add_argument("--text", help="comment text / a suggestion's reason")
    sp.set_defaults(fn=cmd_resume_annotate)
    sp = rss.add_parser("annotate-reply", help="AI reply on an annotation (author=ai)")
    sp.add_argument("rid")
    sp.add_argument("aid")
    sp.add_argument("text")
    sp.set_defaults(fn=cmd_resume_annotate)
    lls = lrs.add_parser("list", help="lessons that apply: general + this ATS + this company")
    lls.add_argument("--ats")
    lls.add_argument("--company")
    lls.add_argument("--json", action="store_true")
    lls.set_defaults(fn=cmd_learn_list)

    cr = sub.add_parser("creds", help="ATS/job-site logins for /apply-job (paths.credentials, 0600, never in git)")
    crs = cr.add_subparsers(dest="sub", required=True)
    cst = crs.add_parser("set", help="create/update a site; password via --password-stdin or a hidden prompt")
    cst.add_argument("site")
    cst.add_argument("--username")
    cst.add_argument("--notes")
    pwg = cst.add_mutually_exclusive_group()
    pwg.add_argument("--password-stdin", action="store_true", help="read the password from the first stdin line")
    pwg.add_argument("--no-password", action="store_true", help="do not ask for a password (username/notes only)")
    cst.set_defaults(fn=cmd_creds_set)
    cgt_ = crs.add_parser("get", help="username/notes (password masked); --reveal prints only the password")
    cgt_.add_argument("site")
    cgm = cgt_.add_mutually_exclusive_group()
    cgm.add_argument("--reveal", action="store_true")
    cgm.add_argument("--json", action="store_true")
    cgt_.set_defaults(fn=cmd_creds_get)
    cls_ = crs.add_parser("list", help="stored sites, no secrets")
    cls_.add_argument("--json", action="store_true")
    cls_.set_defaults(fn=cmd_creds_list)
    crm = crs.add_parser("rm", help="delete a site (and its keychain item)")
    crm.add_argument("site")
    crm.set_defaults(fn=cmd_creds_rm)

    apl = sub.add_parser("apply", help="application-form helpers")
    apls = apl.add_subparsers(dest="apply_cmd", required=True)
    app = apls.add_parser("plan", help="greenhouse/ashby question schema -> data/jobs/<id>/fill_plan.json")
    app.add_argument("job_id")
    app.add_argument("--json", action="store_true", help="print the plan")
    app.add_argument("--schema-json", help="read the questions JSON from this file instead of the boards API")
    app.add_argument("--lock-token", help="re-enter a job lock you hold (default: $CAREEROS_LOCK_TOKEN)")
    app.add_argument("--force", action="store_true", help="ignore a held job lock")
    app.set_defaults(fn=cmd_apply_plan)
    apf = apls.add_parser("fill", help="stage fill_plan.json in the browser via Playwright ([fast-apply] extra); "
                                       "never submits")
    apf.add_argument("job_id")
    apf.add_argument("--cdp", help="attach to a running Chrome, e.g. http://localhost:9222 (default: paths.apply_cdp, else a "
                                   "detached visible browser on paths.browser_profile at 127.0.0.1:9223; the "
                                   "filled tab stays open)")
    apf.add_argument("--url", help="form page to open (default: the job-boards.greenhouse.io embed form)")
    apf.add_argument("--lock-token", help="re-enter a job lock you hold (default: $CAREEROS_LOCK_TOKEN)")
    apf.add_argument("--force", action="store_true", help="ignore a held job lock")
    apf.set_defaults(fn=cmd_apply_fill)
    aps = apls.add_parser("submit", help="the user's explicit per-job Submit: every gate, record their words, click "
                                         "submit once on the staged tab (exit 0 applied, 1 unconfirmed, 2 refused)")
    aps.add_argument("job_id")
    who = aps.add_mutually_exclusive_group(required=True)
    who.add_argument("--approved", help="the user's verbatim words approving this submit")
    who.add_argument("--auto", action="store_true", help="no words: allowed only when the tier auto-submits, "
                     "safety.json auto_submit_allowed is true and no answer needs review (exit 2 otherwise)")
    aps.add_argument("--cdp", help="apply browser CDP URL (default: application.json's, else paths.apply_cdp)")
    _lock_args(aps)
    aps.set_defaults(fn=cmd_apply_submit)
    api = apls.add_parser("interstitial", help="agreement page (policy/attestation + Agree, no submit)? exit 0 click "
                                              "the printed button (CAREEROS_AUTO_SUBMIT=1), 3 stop + hand off, 1 not one")
    api.add_argument("--text-file", required=True, help="the page text (get_page_text), written to a file")
    api.add_argument("--button", action="append", help="a clickable label on the page (repeat)")
    api.set_defaults(fn=cmd_apply_interstitial)
    apt = apls.add_parser("tidy", help="confirm late confirmation pages, close tabs of finished jobs, list "
                                       "clicked-but-unconfirmed jobs (exit 1 when any); never clicks")
    apt.add_argument("--cdp", help="apply browser CDP URL (default: paths.apply_cdp)")
    apt.add_argument("--json", action="store_true")
    apt.set_defaults(fn=cmd_apply_tidy)
    apa = apls.add_parser("approve-draft", help="record the candidate's approval of an AI draft in fill_plan.json "
                                                "(only on their explicit yes)")
    apa.add_argument("job_id")
    apa.add_argument("question", nargs="?", help="label substring matching exactly one unreviewed draft")
    apa.add_argument("--all", action="store_true", help="approve every unreviewed draft")
    apa.set_defaults(fn=cmd_apply_approve_draft)
    sf = sub.add_parser("safety", help="scam + company + ghost-job gate (exit 3 = block, 4 = skip)")
    sfs = sf.add_subparsers(dest="safety_cmd", required=True)
    sck = sfs.add_parser("check", help="posting checks -> safety.json verdict pass|review|skip|block")
    sck.add_argument("job_id")
    sck.set_defaults(fn=cmd_safety_check)
    sgi = sfs.add_parser("ghost-items", help="one ghost_job Action Item per dream company, only for jobs worth preparing")
    sgi.add_argument("--close-stale", action="store_true",
                     help="first mark done (with a note) open per-job ghost_job items the current rule would not raise")
    sgi.add_argument("--dry-run", action="store_true", help="with --close-stale: only count; raise nothing")
    sgi.set_defaults(fn=cmd_safety_ghost_items)
    sfd = sfs.add_parser("fields", help="check visible form labels (JSON list) for identity/bank/payment/credential fields")
    sfd.add_argument("job_id")
    sfd.add_argument("--labels-json", required=True, help="path to a JSON list of labels, or - for stdin")
    sfd.add_argument("--page-url", help="URL of the page showing the fields (ATS account passwords are normal)")
    sfd.set_defaults(fn=cmd_safety_fields)
    svf = sfs.add_parser("verify", help="record a company check: risk low|medium|high from independent signals")
    svf.add_argument("company")
    svf.add_argument("--risk", choices=["low", "medium", "high"], required=True)
    svf.add_argument("--signal", action="append", help="one independent signal checked (repeat; low needs 2+)")
    svf.add_argument("--evidence", action="append", help="source URL (repeatable)")
    svf.add_argument("--domain")
    svf.set_defaults(fn=cmd_safety_verify)
    ssg = sfs.add_parser("signal", help="record a hiring freeze / layoffs report for ghost-job checks")
    ssg.add_argument("company")
    ssg.add_argument("--kind", choices=["freeze", "layoffs", "none"], required=True)
    ssg.add_argument("--date", required=True, help="YYYY-MM-DD of the report (today for `none`)")
    ssg.add_argument("--scope", help="what the freeze covers: company-wide, or teams/locations (e.g. \"engineering; NYC\")")
    ssg.add_argument("--source", required=True, help="URL of the report, or what was checked")
    ssg.set_defaults(fn=cmd_safety_signal)
    sfl = sfs.add_parser("flag", help="add a company (and domain) to data/flagged_registry.yaml by hand")
    sfl.add_argument("company")
    sfl.add_argument("--domain")
    sfl.add_argument("--reason")
    sfl.add_argument("--notes")
    sfl.add_argument("--confidence", choices=["high", "medium"], default="high",
                     help="high = block (scout drops it), medium = review")
    sfl.add_argument("--evidence", action="append", help="source URL (repeatable)")
    sfl.add_argument("--days", type=int, default=180, help="expire after this many days (default 180)")
    sfl.set_defaults(fn=cmd_safety_flag)
    scl = sfs.add_parser("clear", help="mark a flagged company reviewed and cleared")
    scl.add_argument("company")
    scl.add_argument("--note")
    scl.set_defaults(fn=cmd_safety_clear)

    pr = sub.add_parser("prune", help="remove old screenshots and trim old unprepared postings (dry run unless --yes)")
    pr.add_argument("--dry-run", action="store_true", help="only list what would go (the default; wins over --yes)")
    pr.add_argument("--yes", action="store_true", help="actually delete / trim")
    pr.add_argument("--json", action="store_true", help="machine-readable plan (and result with --yes)")
    pr.set_defaults(fn=cmd_prune)

    fl = sub.add_parser("freelance", help="contract leads from feeds + your alert emails: scored, drafted, emailed to you")
    fls = fl.add_subparsers(dest="freelance_cmd", required=True)
    frn = fls.add_parser("run", help="collect, score, draft and email the digest to yourself; submits nothing")
    frn.add_argument("--no-send", action="store_true", help="only write data/freelance/digest-*.md (a preview)")
    frn.add_argument("--add", metavar="FILE", help="also score a posting you pasted into FILE (needs --url, --title)")
    frn.add_argument("--url")
    frn.add_argument("--title")
    fl.set_defaults(fn=cmd_freelance)

    nt = sub.add_parser("notify", help="daily email digest to yourself (SMTP app password in the macOS Keychain)")
    nts = nt.add_subparsers(dest="notify_cmd", required=True)
    nsu = nts.add_parser("setup", help="store your app password in the Keychain (asked by `security`, never by us)")
    nsu.add_argument("--email")
    nts.add_parser("test", help="send a one-line test email to yourself")
    ndg = nts.add_parser("digest", help="print today's digest body (--dry-run); sending is done by `careeros tick`")
    ndg.add_argument("--dry-run", action="store_true")
    ndg.add_argument("--html", metavar="FILE", help="also write the HTML email to FILE (open it in a browser)")
    nt.set_defaults(fn=cmd_notify)

    tl = sub.add_parser("telemetry", help="developer digest: where applications get stuck (fills + pipeline stops)")
    tls = tl.add_subparsers(dest="telemetry_cmd", required=True)
    tdg = tls.add_parser("digest", help="print the developer digest; --send emails it now (tick sends on telemetry.digest)")
    tdg.add_argument("--send", action="store_true")
    tls.add_parser("analyze", help="raise `bottleneck` Action Items for recurring fill problems now (else every sample_size fills)")
    trt = tls.add_parser("retro", help="whole-process retro: stage times, fill failures, QA, follow-up coverage, replies "
                                       "by channel, confirmations (tick writes it daily + every telemetry.retro_every apps)")
    trt.add_argument("--write", action="store_true", help="also save data/telemetry/retro-<date>.txt + trend snapshot")
    tl.set_defaults(fn=cmd_telemetry)

    out = sub.add_parser("outreach", help="LinkedIn relationship gate: connected / mutuals -> tailor by hand")
    outs = out.add_subparsers(dest="outreach_cmd", required=True)
    och = outs.add_parser("check", help="JSON per contact: manual (never automated) + reason code; action_text for the one Action Item")
    och.add_argument("job_id")
    och.set_defaults(fn=cmd_outreach_check)
    omk = outs.add_parser("mark", help="record what LinkedIn shows for a contact (degree 1 = connected, mutual count)")
    omk.add_argument("job_id")
    omk.add_argument("name")
    omk.add_argument("--degree", type=int)
    omk.add_argument("--mutuals", type=int)
    omk.set_defaults(fn=cmd_outreach_mark)
    osn = outs.add_parser("sent", help="record an outreach message you sent by hand (sets sent_at; starts the follow-up clock)")
    osn.add_argument("job_id")
    osn.add_argument("--contact", help="contact name; default every draft")
    osn.add_argument("--date", help="YYYY-MM-DD, default today")
    osn.set_defaults(fn=cmd_outreach_sent, sync_contacts=True)
    oer = outs.add_parser("email-result", help="record a delivery or bounce: learns the company's address format; a bounce moves to the next guess")
    oer.add_argument("job_id")
    oer.add_argument("--contact", required=True)
    g = oer.add_mutually_exclusive_group(required=True)
    g.add_argument("--delivered", action="store_true")
    g.add_argument("--bounced", metavar="CODE", help="the bounce's SMTP code, e.g. '550 5.1.1'")
    oer.set_defaults(fn=cmd_outreach_email_result, sync_contacts=True)
    okt = outs.add_parser("kit", help="links + copy blocks to send drafts by hand (default: every unsent draft)")
    okt.add_argument("job_ids", nargs="*")
    okt.set_defaults(fn=cmd_outreach_kit)
    opn = outs.add_parser("panel", help="send panel: every unsent email with Read / Mail app (iPhone or Mac) / Gmail draft / auto-send")
    opn.add_argument("job_ids", nargs="*")
    opn.add_argument("--gmail", action="store_true", help="first put each draft in Gmail Drafts with the résumé attached")
    opn.set_defaults(fn=cmd_outreach_panel)
    osd = outs.add_parser("send", help="send one approved draft now from your Gmail, résumé attached (needs --yes)")
    osd.add_argument("job_id")
    osd.add_argument("--contact", required=True)
    osd.add_argument("--yes", action="store_true", help="you approved this send; guessed addresses can bounce")
    osd.add_argument("--followup", nargs="?", const="7d", choices=["7d", "14d"],
                     help="send the first (7d, default) or second (14d; needs follow_ups.second_after_days) follow-up "
                          "as a reply in the first email's thread (no résumé)")
    osd.add_argument("--dry-run", action="store_true", help="with --followup: show the email, send nothing")
    osd.set_defaults(fn=cmd_outreach_send, sync_contacts=True)
    oqa = outs.add_parser("qa", help="gate outreach drafts, optionally add your own line (--line); prints the one-click compose link")
    oqa.add_argument("job_id")
    oqa.add_argument("--contact")
    oqa.add_argument("--line", help="one genuine sentence of your own; a draft is not ready without it")
    oqa.set_defaults(fn=cmd_outreach_qa)
    otg = outs.add_parser("targets", help="high-yield jobs for outreach (tier rule + outreach.min_fit), no outreach.json yet")
    otg.add_argument("--status", nargs="+", choices=STATUSES, help="default: applied queued")
    otg.add_argument("--min-fit", type=int)
    otg.add_argument("--top", type=int, default=3)
    otg.add_argument("--json", action="store_true")
    otg.set_defaults(fn=cmd_outreach_targets)
    oem = outs.add_parser("emails", help="fill contacts.json email guesses (domain + pattern; Hunter.io if keyed). Never sends")
    oem.add_argument("job_id")
    oem.add_argument("--domain", help="company email domain, when you know it")
    oem.add_argument("--no-hunter", action="store_true", help="skip Hunter.io even with a key (saves free credits)")
    oem.add_argument("--no-apollo", action="store_true", help="skip Apollo.io even with a key")
    oem.add_argument("--enrich", type=int, default=2, help="Apollo people to enrich for an email (1 credit each; default 2)")
    oem.set_defaults(fn=cmd_outreach_emails)

    nw = sub.add_parser("network", help="your LinkedIn connections (your own export) -> referral matches")
    nws = nw.add_subparsers(dest="network_cmd", required=True)
    nwi = nws.add_parser("import", help="load LinkedIn's Connections.csv into data/network.json (replaces it)")
    nwi.add_argument("csv", nargs="?", help="Connections.csv or LinkedIn's export .zip; default the newest in ~/Downloads")
    nwi.set_defaults(fn=cmd_network_import)
    nwm = nws.add_parser("match", help="jobs at companies where you have a 1st-degree connection")
    nwm.add_argument("--status", nargs="+", choices=STATUSES, help=f"default: {' '.join(NETWORK_OPEN)}")
    nwm.add_argument("--job", help="one job id (any status)")
    nwm.add_argument("--actions", action="store_true", help="add one `referral` Action Item per job (deduped)")
    nwm.add_argument("--json", action="store_true")
    nwm.set_defaults(fn=cmd_network_match)

    rf = sub.add_parser("referral", help="referral asks for dream-list jobs: list them, mark a referral that came through")
    rfs = rf.add_subparsers(dest="referral_cmd", required=True)
    rfs.add_parser("list", help="dream jobs with a referral ask, their state and known names").set_defaults(
        fn=cmd_referral)
    rfg = rfs.add_parser("got", help="the referral came through: hold it from the apply run, raise 'submit by hand'")
    rfg.add_argument("job_id")
    rfg.add_argument("--note", help="e.g. who referred you")
    rfg.set_defaults(fn=cmd_referral)

    rn = sub.add_parser("run", help="unattended batches: rank jobs, call one skill per job headless, within a budget")
    rns = rn.add_subparsers(dest="run_cmd", required=True)
    rsc = rns.add_parser("score", help="/score-job the best-ranked found jobs (exit 1 on a stop that needs you, "
                                       f"{RUN_BUSY_EXIT} if a run is already going)")
    _run_budget_args(rsc)
    rsc.set_defaults(fn=cmd_run_score)
    rpp = rns.add_parser("prepare", help="/prepare-job the best-ranked scored jobs (never applies)")
    _run_budget_args(rpp)
    rpp.set_defaults(fn=cmd_run_prepare)
    rap = rns.add_parser("apply", help="/apply-job one prepared job: --job <id> required (never a batch); "
                                       "the skill submits or stages per auto_submit")
    _run_budget_args(rap)
    rap.set_defaults(fn=cmd_run_apply)
    rcp = rns.add_parser("cap", help="today's daily apply cap; --check exits 3 when it is reached")
    rcp.add_argument("--check", action="store_true")
    rcp.add_argument("--json", action="store_true")
    rcp.set_defaults(fn=cmd_run_cap)
    rls = rns.add_parser("list", help="past and current runs, newest first")
    rls.add_argument("--kind", choices=("score", "prepare", "apply", "inbox_sync"))
    rls.add_argument("--limit", type=int, default=20)
    rls.add_argument("--json", action="store_true")
    rls.set_defaults(fn=cmd_run_list)
    rsh = rns.add_parser("show", help="one run: budget, counters, stop reason, every attempt")
    rsh.add_argument("run_id")
    rsh.add_argument("--json", action="store_true", help="run.json plus its attempts")
    rsh.add_argument("--log", action="store_true", help="print run.log")
    rsh.set_defaults(fn=cmd_run_show)
    rpz = rns.add_parser("pause", help="pause all runs (the current one stops before its next job; ticks skip)")
    rpz.add_argument("--until", help="+2h, +30m, +1d or an ISO date/time (default: until `run resume`)")
    rpz.add_argument("--reason")
    rpz.set_defaults(fn=cmd_run_pause)
    rns.add_parser("resume", help="lift `run pause`").set_defaults(fn=cmd_run_resume)
    rrf = rns.add_parser("reset-failures", help="clear a job's failure count (a job out of retries runs again)")
    rrf.add_argument("job_id")
    rrf.add_argument("--kind", choices=("score", "prepare", "apply"), default="apply")
    rrf.add_argument("--json", action="store_true")
    rrf.set_defaults(fn=cmd_run_reset_failures)
    rcu = rns.add_parser("catch-up", help="run the missed scheduled slots (one pending record) now, or --dismiss")
    rcu.add_argument("--dismiss", action="store_true", help="drop the pending catch-up without running it")
    rcu.add_argument("--dry-run", action="store_true", help="show what is pending")
    rcu.add_argument("--json", action="store_true")
    rcu.set_defaults(fn=cmd_run_catch_up)
    rst = rns.add_parser("status", help="running run, pause, last run per kind, what goes next and why")
    rst.add_argument("--json", action="store_true")
    rst.set_defaults(fn=cmd_run_status)

    bat = sub.add_parser("batch", help="batches: jobs taken up to a stop point, one job per run")
    bats = bat.add_subparsers(dest="batch_cmd", required=True)
    bc = bats.add_parser("create", help="preview (--dry-run) or save a batch (exit 2 = no job can run)")
    bc.add_argument("job_ids", nargs="+")
    bc.add_argument("--stop-at", required=True, choices=["score", "prepare", "fill", "submit"])
    bc.add_argument("--job-stop", action="append", metavar="JOB_ID=STAGE",
                    help="this job's own stop point (repeatable); LinkedIn / readiness caps still apply")
    bc.add_argument("--name")
    bc.add_argument("--dry-run", action="store_true")
    bc.add_argument("--json", action="store_true")
    bc.set_defaults(fn=cmd_batch_create)
    bsh = bats.add_parser("show", help="a saved batch")
    bsh.add_argument("batch_id")
    bsh.add_argument("--json", action="store_true")
    bsh.set_defaults(fn=cmd_batch_show)
    brn = bats.add_parser("run", help="work a saved batch: one job at a time, one run per stage (exit 6 = running)")
    brn.add_argument("batch_id")
    brn.add_argument("--json", action="store_true")
    brn.add_argument("--since", help=argparse.SUPPRESS)  # UI start time: a pause set after it is honoured
    brn.set_defaults(fn=cmd_batch_run)
    for name, hlp in (("pause", "pause after the current job"), ("cancel", "stop the queue after the current step"),
                      ("retry", "requeue failed / cancelled jobs (never staged / submitted ones)")):
        bp = bats.add_parser(name, help=hlp)
        bp.add_argument("batch_id")
        if name == "retry":
            bp.add_argument("--job", action="append", help="only this job (repeatable)")
        bp.add_argument("--json", action="store_true")
        bp.set_defaults(fn=cmd_batch_control)
    sto = sub.add_parser("storage", help="disk use by category + free disk; --snapshot records it for `advise`")
    sto.add_argument("--snapshot", action="store_true", help="append this measurement to data/runs/storage.jsonl")
    sto.add_argument("--json", action="store_true")
    sto.set_defaults(fn=cmd_storage)
    adv = sub.add_parser("advise", help="suggestions from storage + run history (never changes anything)")
    adv.add_argument("--json", action="store_true")
    adv.set_defaults(fn=cmd_advise)
    advs = adv.add_subparsers(dest="advise_cmd")
    ada = advs.add_parser("apply", help="apply one recommendation's change to config/pipeline.yaml (comments kept)")
    ada.add_argument("id")
    ada.set_defaults(fn=cmd_advise_apply)
    tk = sub.add_parser("tick", help="one scheduler tick: run what schedule.jobs says is due (launchd calls it)")
    tk.add_argument("--dry-run", action="store_true", help="show the decisions; run nothing")
    tk.add_argument("--json", action="store_true")
    tk.set_defaults(fn=cmd_tick)
    sch = sub.add_parser("schedule", help="macOS LaunchAgent that runs `careeros tick`")
    schs = sch.add_subparsers(dest="schedule_cmd", required=True)
    schs.add_parser("install", help="write ~/Library/LaunchAgents/<label>.plist and load it").set_defaults(
        fn=cmd_schedule_install)
    schs.add_parser("uninstall", help="unload and remove the LaunchAgent").set_defaults(fn=cmd_schedule_uninstall)
    sst = schs.add_parser("status", help="agent installed/loaded, last tick, next run per job, missed runs")
    sst.add_argument("--json", action="store_true")
    sst.set_defaults(fn=cmd_schedule_status)

    syn = sub.add_parser("sync", help="keep a private copy in sync with the public template (git remote `template`)")
    syns = syn.add_subparsers(dest="sync_cmd", required=True)

    def _sync_remote(q: argparse.ArgumentParser) -> None:
        q.add_argument("--remote", default="template", help="git remote of the template (default: template)")
        q.add_argument("--template-branch", default="main", help="template branch to follow (default: main)")

    sys_ = syns.add_parser("status", help="template commits not merged + drift to port (exit 0 in sync, 1 behind, 2 drift)")
    _sync_remote(sys_)
    sys_.add_argument("--no-fetch", action="store_true", help="use the last fetched state (offline)")
    sys_.add_argument("--json", action="store_true")
    sys_.set_defaults(fn=cmd_sync_status)
    spl = syns.add_parser("pull", help="merge the template on a sync/<date> branch, run local checks, print the PR "
                                       "command (exit 3 = conflicts to resolve)")
    _sync_remote(spl)
    spl.add_argument("--base", default="main", help="branch to start from (default: main)")
    spl.add_argument("--branch", help="sync branch name (default: sync/<YYYY-MM-DD>)")
    spl.add_argument("--no-checks", action="store_true", help="skip pytest and the ui/ npm checks")
    spl.set_defaults(fn=cmd_sync_pull)
    sih = syns.add_parser("install-hook", help="pre-push guard: never push personal paths to a template URL "
                                               "(git config careeros.templateUrlPattern / careeros.personalPaths)")
    sih.add_argument("--force", action="store_true", help="replace a pre-push hook careeros did not write (kept as .bak)")
    sih.set_defaults(fn=cmd_sync_install_hook)
    sct = syns.add_parser("check-template-push", help="the guard itself (the pre-push hook calls it; reads stdin)")
    sct.add_argument("remote_name")
    sct.add_argument("url")
    sct.set_defaults(fn=cmd_sync_check_template_push)

    sub.add_parser("stats").set_defaults(fn=cmd_stats)
    ui = sub.add_parser("ui", help="local web app (http://127.0.0.1:8765): jobs, runs, action items, settings")
    ui.add_argument("--port", type=int, help="default: pipeline.yaml ui.port (8765)")
    ui.add_argument("--host", help="default: pipeline.yaml ui.host (127.0.0.1); only loopback for now")
    ui.add_argument("--reindex", action="store_true", help="delete data/careeros.db and index everything again")
    ui.add_argument("--no-open", action="store_true", help="don't open the browser")
    ui.set_defaults(fn=cmd_ui)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        rc = int(args.fn(args) or 0)
        if rc == 0 and getattr(args, "sync_contacts", False):
            try:
                cmd_tracker_contacts(args)
            except Exception as e:  # the send/record already happened; a sheet hiccup must not report failure
                print(f"contacts sheet not updated ({e}); run `careeros tracker contacts`", file=sys.stderr)
        return rc
    except (SetupError, ConfigError) as e:
        print(f"careeros: {e}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except Exception:  # noqa: BLE001
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
