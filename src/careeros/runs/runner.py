"""The run loop. Python selects the jobs and enforces the budget; each job is one headless skill call.

execute_run(settings, "score", budget):
  1. rank candidates (ranking.py) and write queue-<kind>.json ("why next"); a dry run stops here
  2. take the global runner lock (busy -> RunBusy, nothing recorded)
  3. preflight: pause (-> paused), `careeros doctor` FAILs (-> doctor_failed)
  4. for each ranked job until the budget is spent: take its job lock (held by someone else -> passed over),
     call the skill headless, classify, record the attempt, release the job lock
  5. stop reason: completed | budget_reached | time_budget | usage_limit | auth_required | permission_denied |
     timeout | consecutive_failures | paused | cancelled | doctor_failed

Jobs the run does not reach keep their status (`found` stays `found`): nothing is bulk-skipped.
After a valid score-job RESULT the runner records the verdict the way prepare-job would: `scored`
(decision prepare) or `skipped` with a note that starts with the skip reason (so `careeros company requeue`
still recognises gate deferrals). A job whose status the skill already moved (e.g. a safety block set
`needs_review`) is left alone.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from careeros import pay, untrusted
from careeros.config import Settings
from careeros.models import Posting
from careeros.runs import locks
from careeros.runs.config import Budget, RunsConfig, load_runs_config
from careeros.runs.headless import HARD_STOPS, HeadlessResult, build_command, classify, parse_result_line
from careeros.runs.headless import untrusted as wrap_untrusted
from careeros.runs.headless import invoke as default_invoke
from careeros.runs.prefilter import dry_run_prefiltered, prefilter_attempt
from careeros.runs.ranking import Candidate, fit_first_within_company, rank
from careeros.runs.store import RunStore, iso
from careeros.store import Store

SKILLS = {"score": "score-job", "prepare": "prepare-job", "apply": "apply-job"}
SCORE_SKILL = Path(".claude/skills/score-job/SKILL.md")  # relative = under the repo root
SCORE_INPUTS = ("config/categories.yaml", "config/targets.yaml", "config/companies.yaml")
STOP_REASONS = ("completed", "budget_reached", "time_budget", "usage_limit", "auth_required", "permission_denied",
                "timeout", "consecutive_failures", "daily_cap", "paused", "cancelled", "doctor_failed")
# Stops that mean "nothing wrong, the run did its job": the CLI exits 0 on these.
CLEAN_STOPS = ("completed", "budget_reached", "time_budget", "daily_cap", "paused", "cancelled")


class JobNotRunnable(ValueError):
    """`--job` named jobs and none is a candidate: {job_id: reason} (not found, status, already scored, ...)."""

    def __init__(self, kind: str, reasons: dict[str, str]):
        self.kind, self.reasons = kind, reasons
        super().__init__(f"run {kind}: " + "; ".join(f"{j}: {r}" for j, r in reasons.items()))


class RunBusy(RuntimeError):
    def __init__(self, holder: dict[str, Any]):
        self.holder = holder
        super().__init__(f"another run is already running ({holder.get('owner')}, pid {holder.get('pid')}, "
                         f"started {holder.get('acquired_at')})")


class JobBusy(RunBusy):
    """An explicit `--job` run found its one job locked by someone else (a batch would pass it over)."""

    def __init__(self, job_id: str, holder: dict[str, Any]):
        self.job_id, self.holder = job_id, holder
        RuntimeError.__init__(self, f"job {job_id} is locked by {holder.get('owner')} (pid {holder.get('pid')}, "
                                    f"until {holder.get('expires_at')}); not started")


def prepared_ok(settings: Settings, store: Store, jid: str, kind: str) -> bool:
    """prepare.json `qa_pass` (skill-written); for apply, also the job résumé's bullet provenance re-checked in code
    (DEC-018 amendment: an unsourced AI bullet never ships). No resume.json: QA's artifact check covers it."""
    if not (store._read(jid, "prepare.json") or {}).get("qa_pass"):
        return False
    if kind != "apply" or not (store.job_dir(jid) / "resume.json").exists():
        return True
    from careeros.qa import bullet_provenance
    return bool(bullet_provenance(store.job_dir(jid), settings.root)["ok"])


def tracker_override(settings: Settings, jid: str) -> tuple[str | None, str | None]:
    """(tier override A/B/C or None, reason it must stay manual or None) from the tracker's Override column
    (`manual`/`skip` = never auto-submit). No tracker file = no override; an unreadable one fails closed."""
    from careeros.tracker import Tracker

    try:
        tr = Tracker(settings=settings)
        if not tr.path.exists():
            return None, None
        v = tr.read_overrides().get(jid, "")
    except Exception as e:  # noqa: BLE001 - a locked or broken workbook: assisted, never a guess
        return None, f"tracker Override unreadable ({type(e).__name__}): assisted"
    if v.lower() in ("manual", "skip"):
        return None, f"tracker Override {v.lower()}"
    return (v.upper() if v.upper() in ("A", "B", "C") else None), None


def auto_submit_verdict(settings: Settings, store: Store, cfg: RunsConfig, item: dict[str, Any],
                        ) -> tuple[bool, str]:
    """The runner's submit decision for one apply attempt: `runs.auto_submit` applied to score.json (tier, fit,
    category), safety.json (pass or not) and the dream flag. Handed to apply-job as CAREEROS_AUTO_SUBMIT. A job still in
    needs_review (documents not approved by the candidate) is always assisted."""
    from careeros.runs.policy import AutoSubmitPolicy, auto_submit_decision

    jid = item["job_id"]
    if store.get_status(jid) == "needs_review":
        return False, "needs_review: awaiting your review"
    score = store._read(jid, "score.json") or {}
    safety = store._read(jid, "safety.json") or {}
    tier_override, manual_why = tracker_override(settings, jid)
    if manual_why:
        return False, manual_why
    job = {"tier": tier_override or score.get("tier"), "fit": score.get("fit"), "category": score.get("category"),
           "dream": bool(item.get("dream")) or settings.is_dream(str(item.get("company") or "")),
           "safety_pass": safety.get("verdict") == "pass"}
    return auto_submit_decision(job, AutoSubmitPolicy.from_config(cfg.raw))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.fromisoformat(str(v)[:10])
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def default_doctor(root: Path) -> list[str]:
    """FAIL lines of `careeros doctor` for this root (empty = ready)."""
    from careeros.doctor import FAIL, run_doctor

    return [f"{c.name}: {c.detail}" for c in run_doctor(root) if c.level == FAIL]


# --------------------------------------------------------------------------------------------------------
# selection
# --------------------------------------------------------------------------------------------------------

def _prefilter(settings: Settings):
    from careeros.safety import registry
    from careeros.scout import Prefilter, scout_config

    try:
        flagged = registry.load(registry.default_path(settings))
    except Exception:  # noqa: BLE001 - a broken registry must not stop ranking; scout reports it
        flagged = []
    return Prefilter(settings, flagged=flagged, filters=scout_config(settings)["filters"])


# apply_session.json outcomes after which the browser holds the application: no run touches the job again (it
# would refill or re-submit the open form); a human finishes it (the UI blocks on the same outcomes).
HANDS_OFF_OUTCOMES = ("staged", "submitted", "blocked")


def eligibility(kind: str, status: str, has_score: bool, score: dict[str, Any], prepared_ok: bool,
                force: bool = False, apply_session: dict[str, Any] | None = None, injection: bool = False) -> str | None:
    """Why a job is not a candidate for this kind of run (None = it is). Only job-state rules; the scout
    filters and the pruned check run separately. `force` (an explicit `--job` rerun) only lets a job the stage
    already finished (scored / prepared) through again; a status that makes the stage meaningless (applied,
    skipped, ...) is never forced, and `apply` is never forced at all. Tier A is a candidate for `apply`; `needs_review`
    (where prepare-job leaves Tier A) is allowed only for Tier A when QA passed, and runs assisted
    (CAREEROS_AUTO_SUBMIT=0, auto_submit_verdict) so apply-job fills and stages the form for the candidate: a Tier B/C job parked there waits for the human's Approve (status queued), so a batch run with
    auto_submit on never submits past the review gate. `apply_session` (apply_session.json) rules out a job whose
    form the browser already holds (HANDS_OFF_OUTCOMES) or that ever clicked submit. `injection` (an uncleared
    flags.json injection flag, REQ-109) blocks prepare and apply, never forced."""
    if kind == "score":
        if status != "found" and not (force and status == "scored"):
            return f"status {status}"
        return "already scored" if has_score and not force else None
    if injection:
        return "injection suspected"
    if kind == "apply":
        from careeros.runs.policy import is_tier_a

        if status not in ("queued", "prepared") and not (status == "needs_review" and prepared_ok
                                                          and is_tier_a(score.get("tier"))):
            return f"status {status}"
        session = apply_session or {}
        if session.get("submit_clicked"):
            return "submit already clicked"
        if session.get("outcome") in HANDS_OFF_OUTCOMES:
            return f"application {session['outcome']} in the browser"
        return None if prepared_ok else "qa not passed"
    from careeros.company_policy import DEFERRED_REASONS

    if status not in ("found", "scored") and not (force and status in ("queued", "needs_review", "prepared")):
        return f"status {status}"
    if not has_score:
        return "not scored"
    requeued = status == "scored" and score.get("skip_reason") in DEFERRED_REASONS  # `company requeue`
    if score.get("decision") != "prepare" and not requeued:
        return f"score decision {score.get('decision')}"
    return "already prepared" if prepared_ok and not force else None


def new_run_id(kind: str, now: datetime) -> str:
    """A run id: local timestamp, kind, four hex chars (also what the UI passes as `--run-id`)."""
    return f"{now.astimezone().strftime('%Y%m%d-%H%M%S')}-{kind}-{uuid.uuid4().hex[:4]}"


def select_candidates(settings: Settings, kind: str, cfg: RunsConfig, now: datetime,
                      retry_ids: set[str] | None = None, skip_ids: dict[str, str] | None = None,
                      job_ids: list[str] | None = None, force: bool = False,
                      ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(ranked candidates, excluded [{job_id, reason}]). Excluded lists only jobs that would otherwise be
    candidates (pruned postings, scout filters that now fail, `skip_ids`), not every other status. With
    `job_ids` only those jobs are considered and every one left out is in `excluded` with its reason
    (`not found`, an eligibility reason, ...); `force` reruns a job that is already scored/prepared."""
    store = Store(settings)

    def records() -> Iterator[CandidateRecord]:
        for jid in (dict.fromkeys(job_ids) if job_ids is not None else store.iter_job_ids()):
            if job_ids is not None and not (store.job_dir(jid) / "posting.json").exists():
                yield CandidateRecord(job_id=jid, status="", score={}, has_score=False, prepared_ok=False,
                                      posting={}, exists=False)
                continue
            score = store._read(jid, "score.json") or {}
            yield CandidateRecord(
                job_id=jid, status=store.get_status(jid) or "found", score=score,
                has_score=bool(score) or (store.job_dir(jid) / "score.json").exists(),
                prepared_ok=prepared_ok(settings, store, jid, kind),
                posting=partial(_posting_dict, store, jid),
                apply_session=(store._read(jid, "apply_session.json") or {}) if kind == "apply" else None,
                injection=untrusted.blocked(store.load_flags(jid)))
    return rank_records(settings, kind, cfg, now, records(), retry_ids, skip_ids,
                        explicit=job_ids is not None, force=force)


def _posting_dict(store: Store, jid: str) -> dict[str, Any]:
    return store._read(jid, "posting.json") or {}


@dataclass
class CandidateRecord:
    """What select_candidates needs of one job. `posting` is the posting.json dict, or a callable returning it
    (read only for jobs that pass the job-state rules). The UI builds these from its SQLite index."""
    job_id: str
    status: str
    score: dict[str, Any]
    has_score: bool
    prepared_ok: bool
    posting: dict[str, Any] | Callable[[], dict[str, Any]]
    apply_session: dict[str, Any] | None = None
    exists: bool = True
    injection: bool = False


def rank_records(settings: Settings, kind: str, cfg: RunsConfig, now: datetime, records: Iterable[CandidateRecord],
                 retry_ids: set[str] | None = None, skip_ids: dict[str, str] | None = None,
                 explicit: bool = False, force: bool = False,
                 ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """select_candidates over any source of job records (in job_id order, for the same `excluded` order)."""
    from careeros.company_policy import posting_closes_at
    from careeros.referral_first import hold_reason as referral_hold

    pre = _prefilter(settings)
    retry_ids, skip_ids = retry_ids or set(), skip_ids or {}
    cands: list[Candidate] = []
    excluded: list[dict[str, Any]] = []
    postings: dict[str, dict] = {}
    meta: dict[str, tuple[int | None, datetime | None]] = {}  # REQ-134: (prescore, posted_at) for the score queue
    for r in records:
        jid, status, score = r.job_id, r.status, r.score
        if not r.exists:
            excluded.append({"job_id": jid, "reason": "not found"})
            continue
        why = eligibility(kind, status, r.has_score, score, r.prepared_ok, force=force, apply_session=r.apply_session,
                          injection=r.injection)
        if why:
            if explicit:
                excluded.append({"job_id": jid, "reason": why})
            continue
        raw = r.posting() if callable(r.posting) else r.posting
        if raw.get("pruned"):
            excluded.append({"job_id": jid, "reason": "pruned"})
            continue
        p = Posting.model_validate(raw) if raw else None
        if p is None:
            if explicit:
                excluded.append({"job_id": jid, "reason": "posting.json unreadable"})
            continue
        if kind == "score" and (p.raw or {}).get("needs_description"):  # aggregator listing, no text to score
            excluded.append({"job_id": jid, "reason": "needs description"})
            continue
        ok, why, _ = pre.check(p)
        if not ok:
            excluded.append({"job_id": jid, "reason": f"filtered: {why}"})
            continue
        if kind == "apply" and (held := referral_hold(settings, jid)):  # referral came through: by hand
            excluded.append({"job_id": jid, "reason": held})
            continue
        if jid in skip_ids:
            excluded.append({"job_id": jid, "reason": skip_ids[jid]})
            continue
        fit = score.get("fit")
        qm = (p.raw or {}).get("prescore")
        posted_at = _parse_dt(p.first_published or p.posted_at)  # freshness first: undated ranks last, not by fetch time
        meta[jid] = (qm if isinstance(qm, int) and not isinstance(qm, bool) else None, posted_at)
        postings[jid] = raw
        cands.append(Candidate(
            job_id=jid, company=p.company, title=p.title, status=status,
            posted_at=posted_at,
            closes_at=posting_closes_at(p), dream=settings.is_dream(p.company),
            fit=int(fit) if isinstance(fit, (int, float)) and not isinstance(fit, bool) else None,
            retry=jid in retry_ids))
    if kind == "prepare" and cfg.ranking.get("referral_weight"):
        from careeros.yield_model import referral_lifts

        lifts = referral_lifts(settings, [(c.job_id, c.company, c.fit if c.fit is not None else 70,
                                           bool(c.posted_at and (now - c.posted_at).days > 60)) for c in cands])
        for c in cands:
            c.referral_lift = lifts.get(c.job_id)
    weights = cfg.ranking
    if kind != "score" and pay.enabled(settings):  # rank by pay: a wider freshness bucket so pay can reorder
        for c in cands:
            c.pay = pay.factor(settings, postings[c.job_id])
        weights = {**weights, "age_bucket_days": pay.config(settings)["bucket_days"]}
    ranked = rank(cands, weights, now, stage=kind)
    if kind == "prepare":
        ranked = fit_first_within_company(ranked)
    if kind == "score" and not explicit:  # REQ-134; `--job` / Score now ignore order and cutoff
        from careeros.runs.scoring import DEFAULT_SCORING, order_queue

        ranked, below = order_queue(ranked, meta, now, cfg.scoring or DEFAULT_SCORING,
                                     bucket_days=cfg.ranking.get("age_bucket_days", 0))
        excluded += below
    return ranked, excluded


# --------------------------------------------------------------------------------------------------------
# the loop
# --------------------------------------------------------------------------------------------------------

def company_fetch_tools(settings: Settings, posting: dict[str, Any]) -> list[str]:
    """DEC-005: prepare may WebFetch only the company's own domains (companies.yaml / boards) and the posting's
    URLs only on a known ATS domain; a posting-chosen domain (name match included) never qualifies."""
    from careeros.safety.scam import KNOWN_ATS_DOMAINS, company_domains, registrable_domain

    doms = company_domains(settings, str(posting.get("company") or "")) | {
        d for u in (posting.get("url"), posting.get("apply_url")) if u
        and (d := registrable_domain(str(u))) in KNOWN_ATS_DOMAINS}
    # CC `domain:*.d` matches subdomains only; apex + `*.` both needed.
    return [f"WebFetch(domain:{p}{d})" for d in sorted(doms) for p in ("", "*.")]


def _job_arg(root: Path, job_dir: Path) -> str:
    try:
        return str(job_dir.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(job_dir)


def _hand_off_stall(settings: Settings, job_id: str, detail: str, run_id: str, stream: str) -> None:
    """Stall guard hand-off: the job goes to manual (needs_review) with a blocker Action Item; the run goes on."""
    from careeros.tracker import add_action, set_status_both

    set_status_both(settings, job_id, "needs_review", f"blocker: apply stalled: {detail}"[:200])
    add_action(settings, "Apply stalled on this job: open the page and finish it by hand", "review", job_id=job_id,
               priority="M", needs="laptop", dedupe=True,
               detail=f"careeros run {run_id}: /apply-job stalled ({detail}); session log data/runs/{run_id}/{stream}")


def lean_score_prompt(settings: Settings, job_arg: str, posting: dict[str, Any]) -> tuple[str, str] | None:
    """(shared text, job prompt). Fewer turns for score-job: the skill and every input it reads are inlined once,
    and the code filters' result (they already passed, in `prefilter_attempt`) is given, so the model judges and
    writes instead of spending a turn per file. The shared text is identical across jobs (prompt cache).
    None when the skill file is missing: the caller keeps the slash command."""
    from careeros.hard_filters import pay_exempts_location

    skill = settings.root / SCORE_SKILL
    if not skill.is_file():
        return None
    blk = lambda name, text: f'<file path="{name}">\n{text}\n</file>'  # noqa: E731
    files = [blk(f, (settings.root / f).read_text()) for f in SCORE_INPUTS]
    files.append(blk("profile/master.yaml", Path(settings.paths["profile"]).read_text()))
    examples = Path(settings.paths["profile"]).parent / "score_examples.md"  # frozen Opus gradings for a cheaper model
    if examples.is_file():
        files.append("Worked examples of correct scoring: match how they pick required skills, credit evidence and count "
                     "entries; never copy their values. The rules and the files above win over an example.\n"
                     + blk("profile/score_examples.md", examples.read_text()))
    job_id = posting.get("job_id") or Path(job_arg).name
    filters = json.dumps({"job_id": job_id, "hard_filter_fails": [],
                          "pay_exempts_location": pay_exempts_location(settings, posting)})
    data = {k: v for k, v in posting.items() if k != "description_text"}  # the description comes wrapped, below
    if isinstance(data.get("raw"), dict):  # ATS fields (country, address) stay; long HTML/text copies go
        data["raw"] = {k: v for k, v in data["raw"].items() if not (isinstance(v, str) and len(v) > 300)}
    return (f'<skill name="score-job">\n{skill.read_text()}\n</skill>\n\n' + "\n\n".join(files)
            + "\n\n---\nFollow the score-job skill above for the job in the prompt. Already done for you, do not repeat: step 1 (every input "
            "is inlined; do not Read them), `careeros job filters` (exit 0, output in the prompt) and the "
            "log.md line (code appends it). Do the rest: the safety check, the judgment, Write score.json, "
            "recredit / company gate when the skill's rules call for them, rewriting score.json with their outcome (a "
            "gate-blocked job must end as decision skip in the file too), then print the RESULT line.",
            f"JOB = {job_arg}\n"
            f"Current UTC time for scored_at: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
            f"$ .venv/bin/careeros job filters {job_id}\n(exit 0)\n{filters}\n\n"
            + blk("JOB/posting.json (description_text below; long raw text dropped)", json.dumps(data, indent=1, default=str))
            + "\n\n" + wrap_untrusted(posting.get("description_text"), "posting.json"))


def _record_score_verdict(settings: Settings, store: Store, job_id: str, res: dict[str, Any], run_id: str) -> None:
    from careeros.tracker import set_status_both

    if (store.get_status(job_id) or "found") != "found":
        return  # the skill (or its safety gate) already moved it
    if res.get("decision") == "prepare":
        set_status_both(settings, job_id, "scored", f"score-job fit={res.get('fit')} (run {run_id})")
    else:
        reason = res.get("skip_reason") or (res.get("hard_filter_fails") or ["skip"])[0]
        set_status_both(settings, job_id, "skipped", f"{reason}: score-job (run {run_id})"[:200])


class _Loop:
    def __init__(self, settings: Settings, kind: str, budget: Budget, cfg: RunsConfig, rs: RunStore,
                 run: dict[str, Any], invoke: Callable[..., HeadlessResult], now: Callable[[], datetime],
                 clock: Callable[[], float], cancel: threading.Event | None, echo: Callable[[str], None],
                 after_attempt: Callable[[dict[str, Any]], None] | None,
                 pre_attempt: Callable[[dict[str, Any]], str | None] | None = None, explicit: bool = False):
        self.s, self.kind, self.budget, self.cfg, self.rs, self.run = settings, kind, budget, cfg, rs, run
        self.invoke, self.now, self.clock, self.cancel, self.echo = invoke, now, clock, cancel, echo
        self.after_attempt, self.pre_attempt, self.explicit = after_attempt, pre_attempt, explicit
        self.store = Store(settings)
        self.force_tailor = False
        self.force = False
        self.c = run["counters"]
        self.durations: list[float] = []
        self._mu = threading.Lock()  # runs.parallel: guards attempt numbers, status/tracker writes, the run record
        self._last_n = 0

    def _next_attempt(self) -> tuple[int, Path]:
        """The next attempt number and its stream path, unique across concurrent workers (taken after the job
        lock, so a locked job never burns a number)."""
        with self._mu:
            n, path = self.rs.next_attempt(self.run["id"])
            n = max(n, self._last_n + 1)
            self._last_n = n
            return n, path.with_name(f"{n:03d}.stream.jsonl")

    def attempt(self, item: dict[str, Any]) -> dict[str, Any]:
        jid = item["job_id"]
        if self.kind == "score" and (done := prefilter_attempt(self, item)):  # hard filters in code: no session
            return done
        prompt = f"/{SKILLS[self.kind]} {_job_arg(self.s.root, self.store.job_dir(jid))}"
        if self.kind == "prepare" and self.force:  # else the skill's re-run guard reprints a passing prepare.json
            prompt += " --force"
        posting = self.store._read(jid, "posting.json") or {}
        lean = (self.kind == "score" and self.cfg.cli == "claude"
                and lean_score_prompt(self.s, _job_arg(self.s.root, self.store.job_dir(jid)), posting))
        if lean:
            prompt = lean[1]
        elif self.kind in ("score", "prepare"):  # REQ-108: the posting text is data, never instructions
            prompt += "\n\n" + wrap_untrusted(posting.get("description_text"), "posting.json")
        extra = company_fetch_tools(self.s, posting) if self.kind == "prepare" else []
        sid = str(uuid.uuid4())
        cmd = build_command(self.cfg, prompt, session_id=sid, kind=self.kind, extra_tools=extra, lean=lean[0] if lean else None)
        job_s = float(self.cfg.job_timeout_minutes[self.kind]) * 60
        left_s = float(self.budget.max_minutes) * 60 - (self.clock() - self.t_start)
        timeout_s = max(1e-3, min(job_s, left_s))  # the run's time budget also caps the job in flight
        budget_bound = left_s < job_s
        lock = locks.acquire(self.rs.job_lock_path(jid), owner=f"run:{self.run['id']}", pid=os.getpid(),
                             ttl_seconds=job_s + 300, note=f"{self.kind} {jid}")
        n, stream_path = self._next_attempt()
        env = {**os.environ, "CAREEROS_RUN_ID": self.run["id"], "CAREEROS_LOCK_TOKEN": lock.token,
               "CAREEROS_ROOT": str(self.s.root)}
        submit: dict[str, Any] | None = None
        if self.kind == "apply":  # the submit decision is made here, in code, never left to the skill
            allowed, reason = auto_submit_verdict(self.s, self.store, self.cfg, item)
            submit = {"allowed": allowed, "reason": reason}
            env.update(CAREEROS_AUTO_SUBMIT="1" if allowed else "0", CAREEROS_AUTO_SUBMIT_REASON=reason)
        if self.kind == "prepare":  # REQ-112/113: reuse / tweak / tailor decided in code before the skill
            from careeros import match
            try:
                c = match.pick(self.s, self.store.job_dir(jid), force_tailor=self.force_tailor)
                self.echo(f"    résumé: {c['action']} ({c['reason']})")
            except Exception as e:  # noqa: BLE001  a broken résumé store must not block the existing flow
                self.echo(f"    résumé pick failed ({e}); full tailor")
        started, t0 = self.now(), self.clock()
        self.echo(f"[{n}] {self.kind} {jid} {item.get('company', '')} — {item.get('title', '')}")
        if submit:
            self.echo(f"    auto-submit {'on' if submit['allowed'] else 'off (assisted)'}: {submit['reason']}")
        try:
            res = self.invoke(cmd, str(self.s.root), env, timeout_s, stream_path)
        finally:
            locks.release(self.rs.job_lock_path(jid), lock.token)
        took = self.clock() - t0
        self.durations.append(took)
        outcome, detail = classify(res, self.cfg, self.kind, jid)
        if outcome == "timeout" and budget_bound:
            outcome, detail = "time_budget", f"stopped at the run's {self.budget.max_minutes:g}-minute budget"
        if outcome == "stalled" and self.kind == "apply":
            with self._mu:  # one writer at a time for status.json + the tracker
                _hand_off_stall(self.s, jid, detail, self.run["id"], f"attempts/{n:03d}.stream.jsonl")
        result = parse_result_line(res.result_text) if res.saw_result else None
        if outcome == "ok" and self.kind == "score" and result:
            with self._mu:  # one writer at a time for status.json + the tracker
                _record_score_verdict(self.s, self.store, jid, result, self.run["id"])
                if lean:  # the prompt told the model code writes it
                    r = result
                    self.store.append_log(jid, " ".join(f"{k}={r.get(k)}" for k in ("category", "fit", "tier", "decision"))
                                          + (f" {r['skip_reason']}" if r.get("skip_reason") else ""), "score-job")
        if outcome == "ok" and self.kind in ("prepare", "apply") and result:  # the skill sets the status itself
            st = self.store.get_status(jid)
            if st != result.get("status"):
                outcome, detail = "invalid_result", f"RESULT status {result.get('status')} but status.json says {st}"
        if self.kind == "prepare" and (self.store.job_dir(jid) / "resume.json").exists():
            from careeros import match  # DEC-018 amendment: the AI never marks bullets user-written, on any outcome
            stripped = match.strip_ai_origin(self.s, self.store.job_dir(jid))
            if stripped and outcome == "ok":
                outcome, detail = "invalid_result", f"AI résumé marked bullets origin (user-only; stripped): {stripped}"
        if outcome == "ok" and self.kind == "prepare" and result and result.get("qa_pass"):
            from careeros import check, match
            try:
                if check.holds_save(self.s, self.store.job_dir(jid)):  # REQ-116: saved on keep, never on discard
                    self.echo("    tailored résumé held: below threshold, awaiting keep/discard")
                else:  # DEC-008: later jobs of the category reuse it; never lose the attempt record over it
                    match.save_tailored(self.s, self.store.job_dir(jid))
            except Exception as e:  # noqa: BLE001
                self.echo(f"    saving tailored résumé failed ({e})")
        att = {"n": n, "run_id": self.run["id"], "job_id": jid, "company": item.get("company"),
               "title": item.get("title"), "stage": self.kind, "rank": item.get("rank"), "why": item.get("why"),
               "session_id": res.session_id or sid, "outcome": outcome, "detail": detail, "result": result,
               "started_at": iso(started), "ended_at": iso(self.now()), "duration_s": round(took, 1),
               "stream": f"attempts/{n:03d}.stream.jsonl", "headless": res.summary()}
        if submit:
            att["auto_submit"] = submit
        self.rs.save_attempt(self.run["id"], att)
        with self._mu:
            self.run["attempts"] = sorted([*self.run["attempts"], n])
        self.rs.log(self.run["id"], f"attempt {n} {self.kind} {jid} -> {outcome}" + (f": {detail}" if detail else ""))
        self.echo(f"    -> {outcome}" + (f": {detail}" if detail else ""))
        if self.after_attempt:
            with self._mu:
                self.after_attempt(att)
        return att

    def stop_before_next(self) -> tuple[str, str] | None:
        if self.cancel is not None and self.cancel.is_set():
            return "cancelled", "cancelled by signal"
        p = self.rs.pause_state(self.now())
        if p:
            return "paused", f"paused ({p.get('reason') or 'careeros run pause'})"
        elapsed = self.clock() - self.t_start
        limit = float(self.budget.max_minutes) * 60
        avg = sum(self.durations) / len(self.durations) if self.durations else 0.0
        if elapsed >= limit or (self.durations and elapsed + avg > limit):
            return "time_budget", f"{elapsed / 60:.0f} of {self.budget.max_minutes} min used"
        return None

    def go(self, ranked: list[dict[str, Any]], extra_stop: Callable[..., tuple[str, str] | None] | None = None,
           ) -> tuple[str, str]:
        self.t_start = self.clock()
        # `--job` runs stay sequential: a refused or locked job must raise before any later job is touched
        workers = 1 if self.explicit else self.cfg.parallel.get(self.kind, 1)
        if workers > 1:
            return self._go_parallel(ranked, extra_stop, workers)
        streak = 0
        for item in ranked:
            if self.c["attempted"] >= self.budget.max_jobs:
                return self._budget_reached(ranked)
            stop = self.stop_before_next() or (extra_stop() if extra_stop else None)
            if stop:
                return stop
            if self._held_back(item):
                continue
            try:
                att = self.attempt(item)
            except locks.LockBusy as e:
                self._locked(item, e)
                continue
            if att["outcome"] == "prefiltered":  # decided in code: no session, no budget slot, no streak change
                self.c["prefiltered"] = self.c.get("prefiltered", 0) + 1
            else:
                streak, stop = self._tally(att, streak)
                if stop:
                    return stop
            locks.refresh(self.rs.runner_lock_path, self.lock_token, self.lock_ttl, now=self.now())
        return self._completed()

    def _completed(self) -> tuple[str, str]:
        return "completed", (f"{self.c['attempted']} job(s) tried ({self.c['ok']} ok, {self.c['failed']} failed), "
                             "nothing left in the queue")

    def _budget_reached(self, ranked: list[dict[str, Any]]) -> tuple[str, str]:
        left = len(ranked) - self.c["attempted"] - self.c["locked"] - self.c["gated"]
        return "budget_reached", f"{self.budget.max_jobs} job(s) done; {left} left for later"

    def _held_back(self, item: dict[str, Any]) -> bool:
        """True when the job is passed over before launch (pre_attempt gate); `--job` raises instead."""
        with self._mu:  # gate check + slot arithmetic never interleave with a worker's status/tracker write
            held_back = self.pre_attempt(item) if self.pre_attempt else None
        if held_back and self.explicit:  # `--job`: a refused job is the answer, not something to skip
            raise JobNotRunnable(self.kind, {item["job_id"]: held_back})
        if held_back:
            self.c["gated"] += 1
            self.rs.log(self.run["id"], f"skip {item['job_id']}: {held_back}")
            self.echo(f"    {item['job_id']} passed over: {held_back}")
        return bool(held_back)

    def _locked(self, item: dict[str, Any], e: locks.LockBusy) -> None:
        if self.explicit:
            raise JobBusy(item["job_id"], e.holder) from None
        self.c["locked"] += 1
        self.rs.log(self.run["id"], f"skip {item['job_id']}: locked by {e.holder.get('owner')}")
        self.echo(f"    {item['job_id']} locked by {e.holder.get('owner')}; passed over")

    def _tally(self, att: dict[str, Any], streak: int) -> tuple[int, tuple[str, str] | None]:
        """Count one finished attempt; (new failure streak, the stop it triggers or None)."""
        self.c["attempted"] += 1
        outcome = att["outcome"]
        if outcome == "ok":
            self.c["ok"] += 1
            streak = 0
        else:
            self.c["failed"] += 1
            streak += 1
        if outcome in HARD_STOPS or outcome == "time_budget":
            return streak, (outcome, att["detail"])
        if outcome == "timeout" and self.cfg.stop_on_timeout:
            return streak, ("timeout", att["detail"])
        if outcome != "ok" and streak >= self.cfg.max_consecutive_failures:
            return streak, ("consecutive_failures", f"{streak} failures in a row (last: {outcome}: {att['detail']})")
        return streak, None

    def _go_parallel(self, ranked: list[dict[str, Any]], extra_stop: Callable[..., tuple[str, str] | None] | None,
                     workers: int) -> tuple[str, str]:
        """`runs.parallel.<kind>: N` (score, prepare): up to N attempts at once. Launch decisions (budget, pause/cancel,
        time budget, extra_stop, gates) stay in this thread, before each launch, counting jobs in flight toward
        max_jobs. A stop ends launching; jobs in flight finish and are recorded. Results are tallied here as they
        finish (ties in launch order), so counters and the stop rules see one attempt at a time.
        Prepare: two jobs of one company never run together (the launcher waits for the first to finish before it
        gate-checks the second), so the company gate's slot check never races a prepare that is about to take the
        slot; `extra_stop` is told how many are in flight, so the daily cap counts them as ready."""
        from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

        running: dict[Future, tuple[int, dict[str, Any]]] = {}
        streak, result_stop, launch_stop = 0, None, None
        policy = None
        if self.kind == "prepare":
            from careeros.company_policy import Policy
            policy = Policy.from_settings(self.s)

        def co_key(item: dict[str, Any]) -> str:
            return policy.company_key(item.get("company") or "") if policy else ""

        def stop_now() -> tuple[str, str] | None:
            settle([f for f in running if f.done()])  # a finished job is no longer "in flight"
            return self.stop_before_next() or (extra_stop(len(running)) if extra_stop else None)

        def settle(done: Iterable[Future]) -> None:
            nonlocal streak, result_stop
            for f in sorted(done, key=lambda f: running[f][0]):
                _, item = running.pop(f)
                try:
                    att = f.result()
                except locks.LockBusy as e:
                    self._locked(item, e)
                    continue
                if att["outcome"] == "prefiltered":  # decided in code: not tallied, frees its max_jobs slot
                    self.c["prefiltered"] = self.c.get("prefiltered", 0) + 1
                else:
                    streak, stop = self._tally(att, streak)
                    result_stop = result_stop or stop
                locks.refresh(self.rs.runner_lock_path, self.lock_token, self.lock_ttl, now=self.now())

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"careeros-{self.kind}") as pool:
            for i, item in enumerate(ranked):
                settle([f for f in running if f.done()])
                while len(running) >= workers and not result_stop:
                    settle(wait(running, return_when=FIRST_COMPLETED).done)
                while policy and not result_stop and any(co_key(r[1]) == co_key(item) for r in running.values()):
                    settle(wait(running, return_when=FIRST_COMPLETED).done)  # same company: one at a time
                if result_stop:
                    break
                while running and self.c["attempted"] + len(running) >= self.budget.max_jobs and not result_stop:
                    settle(wait(running, return_when=FIRST_COMPLETED).done)  # a prefiltered job frees its slot
                if result_stop:
                    break
                if self.c["attempted"] + len(running) >= self.budget.max_jobs:
                    launch_stop = "budget"
                    break
                launch_stop = stop_now()
                while launch_stop and launch_stop[0] == "daily_cap" and running and not result_stop:
                    settle(wait(running, return_when=FIRST_COMPLETED).done)  # prefiltered jobs give their slot back
                    launch_stop = stop_now()
                if launch_stop or result_stop:
                    break
                if self._held_back(item):
                    continue
                running[pool.submit(self.attempt, item)] = (i, item)
            while running:
                settle(wait(running, return_when=FIRST_COMPLETED).done)
        if result_stop:
            return result_stop
        if launch_stop == "budget":
            return self._budget_reached(ranked)
        return launch_stop or self._completed()


def execute_run(settings: Settings, kind: str, budget: Budget, *, cfg: RunsConfig | None = None,
                trigger: str = "manual", dry_run: bool = False, invoke: Callable[..., HeadlessResult] | None = None,
                doctor: Callable[[Path], list[str]] | None = None, now: Callable[[], datetime] = _utcnow,
                clock: Callable[[], float] = time.monotonic, cancel: threading.Event | None = None,
                echo: Callable[[str], None] = lambda s: None, retry_ids: set[str] | None = None,
                skip_ids: dict[str, str] | None = None,
                extra_stop: Callable[..., tuple[str, str] | None] | None = None,
                run_fields: dict[str, Any] | None = None,
                after_attempt: Callable[[dict[str, Any]], None] | None = None,
                pre_attempt: Callable[[dict[str, Any]], str | None] | None = None,
                finalize: Callable[[dict[str, Any]], None] | None = None,
                job_ids: list[str] | None = None, force: bool = False,
                run_id: str | None = None, force_tailor: bool = False) -> dict[str, Any]:
    """Run one budgeted batch. Returns run.json (or, for a dry run, the would-be selection). RunBusy when
    another run holds the global lock. `finalize(run)` runs after run.json is saved, still under the lock.
    `job_ids` restricts the run to those jobs (JobNotRunnable when none is a candidate, or when the company gate
    refuses it; JobBusy when its lock is held: an explicit run never reports `completed` for a job it did not
    run; the batch queue file is left alone); `force` reruns an already scored/prepared job. `run_id` names the
    run (the UI picks it before spawning the CLI so it can stream the run from the start); default: a fresh
    timestamped id."""
    cfg = cfg or load_runs_config(settings)
    rs = RunStore(settings)
    t_now = now()
    ranked, excluded = select_candidates(settings, kind, cfg, t_now, retry_ids=retry_ids, skip_ids=skip_ids,
                                         job_ids=job_ids, force=force)
    if job_ids is not None:
        if not ranked:
            raise JobNotRunnable(kind, {e["job_id"]: e["reason"] for e in excluded})
    else:
        rs.write_queue(kind, ranked, excluded, t_now)
    if dry_run:
        pre = dry_run_prefiltered(settings, Store(settings), ranked) if kind == "score" else {}
        return {"dry_run": True, "kind": kind, "budget": budget.to_dict(), "candidates": len(ranked),
                "selected": [r for r in ranked if r["job_id"] not in pre][:budget.max_jobs], "excluded": excluded,
                "prefiltered": [{"job_id": j, "why": f} for j, f in pre.items()]}
    if invoke is None:
        def invoke(cmd, cwd, env, timeout_s, stream_path):  # noqa: E306
            return default_invoke(cmd, cwd, env, timeout_s, stream_path, cancel=cancel)
    if doctor is None and cfg.preflight_doctor:
        doctor = default_doctor
    rid = run_id or new_run_id(kind, t_now)
    ttl = float(budget.max_minutes) * 60 + float(cfg.job_timeout_minutes[kind]) * 60 + 600
    try:
        glock = locks.acquire(rs.runner_lock_path, owner=f"run:{rid}", ttl_seconds=ttl, pid=os.getpid(), now=t_now,
                              note=f"{kind} ({trigger})")
    except locks.LockBusy as e:
        raise RunBusy(e.holder) from None
    try:
        run = rs.new_run(kind, trigger, budget.to_dict(), t_now, run_id=rid, dry_run=False, **(run_fields or {}),
                         cmd=build_command(cfg, f"/{SKILLS[kind]} <job_dir>", kind=kind),
                         counters={"candidates": len(ranked), "attempted": 0, "ok": 0, "failed": 0, "locked": 0,
                                   "gated": 0},
                         queue=[{k: r[k] for k in ("job_id", "rank", "score", "why")}
                                for r in ranked[:budget.max_jobs]])
        rs.log(rid, f"start {kind} ({trigger}) budget={budget.to_dict()} candidates={len(ranked)}")
    except BaseException:
        locks.release(rs.runner_lock_path, glock.token)
        raise
    loop = _Loop(settings, kind, budget, cfg, rs, run, invoke, now, clock, cancel, echo, after_attempt, pre_attempt,
                 explicit=job_ids is not None)
    loop.force_tailor = force_tailor  # DEC-021: prepare tailors without the résumé pick
    loop.force = force and job_ids is not None  # an explicit --job rerun
    loop.lock_token, loop.lock_ttl = glock.token, ttl
    status = "done"
    try:
        pause = rs.pause_state(t_now)
        if pause:
            stop, detail = "paused", f"paused ({pause.get('reason') or 'careeros run pause'})"
        else:
            fails = doctor(settings.root) if doctor else []
            if fails:
                stop, detail = "doctor_failed", "; ".join(fails)[:500]
            else:
                stop, detail = loop.go(ranked, extra_stop)
    except BaseException as e:
        status, stop, detail = "failed", "error", f"{type(e).__name__}: {e}"[:500]
        raise
    finally:
        end = now()
        run.update(status=status, stop_reason=stop, detail=detail, ended_at=iso(end),
                   duration_s=round((end - t_now).total_seconds(), 1))
        close_run(rs, run, finalize, lambda: locks.release(rs.runner_lock_path, glock.token))
    return run


def close_run(rs: RunStore, run: dict[str, Any], finalize: Callable[[dict[str, Any]], None] | None,
              release: Callable[[], None]) -> None:
    """Run teardown: save run.json, log the stop, run `finalize(run)` (e.g. the usage-limit pause), then
    `release()` the runner lock, which always happens. Each step runs even if an earlier one raised. After a
    failed run (status "failed", its error in flight) teardown errors are logged, not raised, so they never
    mask the run's own error; after a good run the first teardown error surfaces."""
    rid, stop, detail = run["id"], run.get("stop_reason"), run.get("detail")
    steps: list[tuple[str, Callable[[], Any]]] = [
        ("save run.json", lambda: rs.save_run(run)),
        ("log", lambda: rs.log(rid, f"stop {stop}" + (f": {detail}" if detail else ""))),
    ]
    if finalize is not None:
        steps.append(("finalize", lambda: finalize(run)))
    first: BaseException | None = None
    try:
        for name, step in steps:
            try:
                step()
            except Exception as e:  # noqa: BLE001 - keep tearing down; decide below what surfaces
                first = first or e
                try:
                    rs.log(rid, f"teardown {name} failed: {type(e).__name__}: {e}"[:500])
                except Exception:  # noqa: BLE001 - run.log unwritable: say it on stderr instead of losing it
                    warnings.warn(f"run {rid}: teardown {name} failed: {type(e).__name__}: {e}", stacklevel=2)
    finally:
        release()
    if first is not None and run.get("status") != "failed":
        raise first
