"""Gap 6: no prepared job (queued / prepared / needs_review) sits stuck with no retry scheduled and nobody told.

`sweep` runs at the start of every scheduled apply slot (tick.scheduled_apply). Each prepared job is one of:
- ready: queued/prepared and the scheduled apply will pick it up; nothing to do.
- retry: needs_review for a mechanical reason (apply stalled, a review rule since removed, no reason recorded) with
  QA passed, no unapproved AI essay, no sensitive question and submit never clicked. It goes back to `queued`, at
  most `runs.stuck.max_retries` times, waiting `backoff_hours` x 2^(n-1) after the n-th; then one Action Item says
  what kept failing. The count lives in data/runs/failures.json under kind "stuck".
- user: waits on a decision only the candidate can make (QA failed, AI essays to approve, the tier's
  `targets.yaml: review_required`, salary/legal/visa or an attestation, submit already clicked, the apply filters leave it out). Never requeued; exactly one open Action Item
  names the decision (an existing one counts; outreach asks such as a referral screenshot do not).
- held: a tracker Override manual/skip: the candidate's own call, left alone.
A job whose job lock is held (a run or a chat works on it) is skipped. `report` is the alarm (`careeros doctor` WARN): percent of prepared jobs older than `alert_days` that are neither
ready, nor retrying, nor covered by an Action Item. Never edits submit state: a requeued job goes through the same
batch driver, auto_submit verdict and qa gate as any other.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from careeros.config import ConfigError, Settings
from careeros.runs import locks
from careeros.runs.failures import Failures
from careeros.runs.runner import HANDS_OFF_OUTCOMES, _parse_dt, _prefilter, prepared_ok, tracker_override
from careeros.runs.store import RunStore
from careeros.store import Store

PREPARED = ("queued", "prepared", "needs_review")
DEFAULT = {"max_retries": 3, "backoff_hours": 12, "alert_days": 2}
KIND = "stuck"
# open items of these types do not tell the candidate why the application waits (action_prune.OUTREACH_TYPES)
NOT_A_DECISION = ("follow_up", "referral", "referral_ready", "send_linkedin", "send_email")
MECHANICAL = re.compile(r"apply stalled", re.I)
SENSITIVE = re.compile(r"salary|legal|eeo|visa|sponsor|attest|verification|bot_detection|captcha|safety|scam|"
                       r"injection|confirmation|blocker|question|essay|draft", re.I)


def load_config(runs: dict[str, Any] | None) -> dict[str, int]:
    """`pipeline.yaml: runs.stuck` (validated by load_runs_config too: a malformed value is a ConfigError)."""
    raw = (runs or {}).get("stuck")
    out = dict(DEFAULT)
    if raw is None:
        return out
    where = "config/pipeline.yaml: runs.stuck"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a mapping {{{', '.join(DEFAULT)}}}")
    for k, v in raw.items():
        if k not in DEFAULT:
            raise ConfigError(f"{where}: unknown key {k!r}; valid: {', '.join(DEFAULT)}")
        if not isinstance(v, int) or isinstance(v, bool) or v < (0 if k == "backoff_hours" else 1):
            raise ConfigError(f"{where}.{k} must be a whole number, got {v!r}")
        out[k] = v
    return out


def _last(store: Store, jid: str) -> dict[str, Any]:
    h = (store._read(jid, "status.json") or {}).get("history") or []
    return h[-1] if h else {}


def _essays(store: Store, jid: str) -> int:
    a = store._read(jid, "answers.json") or []
    items = a.get("answers") or [] if isinstance(a, dict) else a
    return sum(1 for x in items if isinstance(x, dict) and x.get("needs_review"))


def classify(settings: Settings, store: Store, jid: str, status: str, pre=None) -> tuple[str, str, str]:
    """(class, Action Item type, why) with class ready | retry | user | held."""
    session = store._read(jid, "apply_session.json") or {}
    note = str(_last(store, jid).get("note") or "").strip()
    if session.get("submit_clicked"):
        return "user", "review", f"submit was clicked once ({note or 'no confirmation'}): check the page and finish by hand"
    if session.get("outcome") in HANDS_OFF_OUTCOMES:
        return "user", "review", f"application {session['outcome']} in the browser: review and submit it yourself"
    tier_override, manual = tracker_override(settings, jid)
    if manual:
        return "held", "", manual
    if not prepared_ok(settings, store, jid, "apply"):
        return "user", "qa_fail", f"QA failed ({note or 'see qa.json'}): apply anyway, re-prepare, or skip"
    if n := _essays(store, jid):
        return "user", "review", f"approve or edit {n} AI-written answer(s) in answers.json; then the form is filled"
    if status in ("queued", "prepared"):
        try:
            posting = store.load_posting(jid)
        except ValueError:  # pydantic ValidationError: a broken posting.json is the candidate's to look at
            posting = None
        ok, why, _ = (pre or _prefilter(settings)).check(posting) if posting else (False, "posting.json unreadable", None)
        return ("ready", "", "") if ok else (
            "user", "review", f"the scheduled apply leaves it out ({why}): apply by hand or skip it")
    tier = str(tier_override or (store._read(jid, "score.json") or {}).get("tier") or "").upper()
    if review := ((settings.targets.get("tiers") or {}).get(tier) or {}).get("review_required"):
        # prepare-job parks this tier in needs_review on purpose (targets.yaml): the candidate's review, never a retry
        return "user", "review", f"review the {', '.join(map(str, review))} (Tier {tier} review_required), then approve"
    if MECHANICAL.search(note) or not (SENSITIVE.search(note) or session.get("outcome") == "needs_review"):
        return "retry", "other", note or "set to needs_review with no reason recorded"
    return "user", "salary" if re.search(r"salary", note, re.I) else "review", f"apply stopped for you: {note}"


def _decision_open(items: list[dict[str, Any]], jid: str) -> bool:
    return any(str(i.get("JobID") or "") == jid and str(i.get("Type") or "") not in NOT_A_DECISION for i in items)


def sweep(settings: Settings, *, now: datetime | None = None, echo=lambda s: None) -> dict[str, list[str]]:
    """Requeue mechanically stuck jobs (with cap and backoff) and give every job that waits on the candidate one
    open Action Item. {requeued, action_items, held}."""
    from careeros.tracker import Tracker, add_action, set_status_both

    now = now or datetime.now(timezone.utc)
    cfg, store, rs = load_config(settings.pipeline.get("runs")), Store(settings), RunStore(settings)
    fails, tr = Failures(rs), Tracker(settings=settings)
    items = tr.list_action_items(open_only=True)
    pre = _prefilter(settings)
    out: dict[str, list[str]] = {"requeued": [], "action_items": [], "held": []}
    for jid in store.iter_job_ids():
        status = store.get_status(jid)
        if status not in PREPARED:
            continue
        if locks.status(rs.job_lock_path(jid), now)["state"] == "held":  # a run or a chat is working on it
            continue
        cls, typ, why = classify(settings, store, jid, status, pre)
        if cls == "held":
            out["held"].append(jid)
        if cls == "retry":
            e = fails.get(KIND, jid) or {}
            n = int(e.get("count") or 0)
            if n >= cfg["max_retries"]:
                cls, why = "user", (f"Automation re-queued this job {n} times and it stopped again each time "
                                    f"(last: {why}): finish it by hand or skip it")
            else:
                last = _parse_dt(e.get("updated_at"))
                if last and now < last + timedelta(hours=cfg["backoff_hours"] * 2 ** (n - 1)):
                    continue
                fails.record(KIND, jid, "requeued", why, "stuck-sweep", now)
                set_status_both(settings, jid, "queued", f"auto-retry {n + 1}/{cfg['max_retries']}: {why}"[:200])
                for i in items:  # the stall hand-off said "finish it by hand": the retry replaces it
                    if str(i.get("JobID") or "") == jid and "/apply-job stalled" in str(i.get("Detail") or ""):
                        tr.mark_action_done(str(i["ID"]), "auto-retry queued it again")
                out["requeued"].append(jid)
                echo(f"    {jid}: requeued ({why})")
                continue
        if cls == "user" and not _decision_open(items, jid):
            # one id per job, type and stuck episode: an add queued while Excel holds the tracker (invisible to
            # list_action_items) lands once, and a later episode still gets its own item
            aid = hashlib.sha1(f"stuck:{jid}:{typ}:{_last(store, jid).get('at')}".encode()).hexdigest()[:8]
            add_action(settings, why[:300], typ, job_id=jid, priority="M", needs="laptop", id=aid,
                       detail=f"careeros stuck sweep: job {jid} is {status} and no run picks it up until you decide")
            items.append({"JobID": jid, "Type": typ})
            out["action_items"].append(jid)
            echo(f"    {jid}: Action Item ({why})")
    return out


def report(settings: Settings, now: datetime | None = None) -> dict[str, Any]:
    """{prepared, stuck: [ids], pct, days}: prepared jobs unchanged for more than `alert_days` with no retry left to
    run and no open decision Action Item. Read-only."""
    from careeros.tracker import Tracker

    now = now or datetime.now(timezone.utc)
    cfg, store, fails = load_config(settings.pipeline.get("runs")), Store(settings), Failures(RunStore(settings))
    jobs = [(j, s) for j in store.iter_job_ids() if (s := store.get_status(j)) in PREPARED]
    items = Tracker(settings=settings).list_action_items(open_only=True) if jobs else []
    pre = _prefilter(settings) if jobs else None
    stuck = []
    for jid, status in jobs:
        at = _parse_dt(_last(store, jid).get("at"))
        if not at or now - at <= timedelta(days=cfg["alert_days"]):
            continue
        cls, _, _ = classify(settings, store, jid, status, pre)
        if cls in ("ready", "held") or _decision_open(items, jid):
            continue
        if cls == "retry" and int((fails.get(KIND, jid) or {}).get("count") or 0) < cfg["max_retries"]:
            continue
        stuck.append(jid)
    return {"prepared": len(jobs), "stuck": stuck, "pct": round(100 * len(stuck) / len(jobs)) if jobs else 0,
            "days": cfg["alert_days"]}
