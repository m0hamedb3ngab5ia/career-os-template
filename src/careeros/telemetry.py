"""Apply-pipeline telemetry + the developer digest: where jobs get stuck and why we don't apply.

Fill attempts: one JSONL record per `careeros apply fill` (labels, types, error classes, durations, exit; never a
value) in `data/telemetry/fills.jsonl`; jobs with only an older `fill_summary.json` are read as legacy records.
Pipeline stops: no hooks, read from each job's `status.json` history + open Action Items. `bottlenecks()` groups
both across jobs; `maybe_analyze()` turns recurring ones into Action Items every `telemetry.sample_size` new fills
(never an auto-fix); `digest()` / `maybe_send_dev_digest()` is the developer email, apart from the candidate digest.
"""
from __future__ import annotations

import json
import re
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from careeros import funnel, scout_health
from careeros.apply.gh_fill import _CONSENT
from careeros.config import Settings
from careeros.store import Store

STOPPED = ("skipped", "needs_review")  # statuses where a job stops short of applied; `scored`/`queued` still move
ITEM_TYPE = "bottleneck"
BENIGN = ("not_on_form", "consent_left")  # the form simply differs from the plan: ranked after real blockers
_NOT_ON_FORM = " (not on this form)"
_ERRORS = (("read-back mismatch", "read-back mismatch"), ("no option", "no matching option"),
           ("none of", "no matching option"), ("no eeo option", "no matching option"), ("timeout", "timeout"),
           ("strict mode", "strict mode"), ("unknown field type", "unknown field type"))
FIXES = {
    "empty_required": "the filler left this required field empty; likely a react-select/EEO combobox the plan "
                      "never lists: inspect these jobs' forms, then add it to the plan builder (gh_schema/ashby_schema)",
    "empty_required:consent": "a required consent/acknowledgement the filler leaves empty: if it is a select or "
                              "Yes/No (not a checkbox), add a standard answer so it fills; checkboxes stay yours",
    "failed:no matching option": "no form option matched the stored answer: add `prefer:` keywords to the "
                                 "standard answer, or a per-company answer",
    "failed:read-back mismatch": "the value reads back different from the plan: inspect these jobs (option "
                                 "text vs the standard answer, then the handler in gh_fill/ashby_fill)",
    "failed": "the field handler failed: inspect these jobs with `apply fill`, then fix the handler",
    "run": "headless runs end here: check the run log (`careeros run show <id>`) for auth or permission setup",
    "not_on_form": "the plan lists a field the live form hides: drop it in the plan builder when the schema says so",
    "needs input (required)": "no standard answer: `careeros learn answer \"<question>\" \"<answer>\"` once, "
                              "and every later form fills it",
    "unreviewed AI draft": "AI drafts wait on your review: batch-review drafts before the apply session",
    "unanswered": "a legal/salary/EEO pause with no answer: add it under `eeo:` or `answers:` in standard_answers.yaml",
    "blocked": "a sensitive field blocks the plan: expected; answer it by hand on the form",
    "repeats": "two essay answers repeat each other: rewrite the later one",
    "consent_left": "consent boxes stay for you to tick (by design); no fix unless the count is surprising",
    "stop:company_cap": "the per-company cap stops these: raise `company_policy` caps if the company is worth more",
    "stop:qa fail": "QA fails on this check: look at the tailor/score evidence for the failing dimension",
    "stop": "jobs stop here: check whether the rule is still right in config",
    "fill crashed": "the browser fill crashed (error class in the label): rerun `apply fill` on one of these jobs "
                    "and read stderr",
    "missing playwright": "Playwright is not installed: `pip install -e '.[fast-apply]'`",
    "waiting": "Action Items of this type wait on you: clear them, or add a standard answer so they stop recurring",
}


_FALLBACK = "no known fix yet: inspect these jobs' fill_plan.json and fill_summary.json"


def config(s: Settings) -> dict[str, Any]:
    c = s.pipeline.get("telemetry") or {}
    return {"sample_size": max(1, int(c.get("sample_size") or 10)), "min_jobs": max(1, int(c.get("min_jobs") or 2)),
            "digest": str(c.get("digest") or "off").lower(), "weekly_day": str(c.get("weekly_day") or "mon")[:3].lower(),
            "top": max(1, int(c.get("top") or 10))}


def path(s: Settings) -> Path:
    return Path(s.paths["jobs_dir"]).parent / "telemetry" / "fills.jsonl"


def _state_path(s: Settings) -> Path:
    return path(s).with_name("state.json")


def _state(s: Settings) -> dict[str, Any]:
    try:
        d = json.loads(_state_path(s).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(s: Settings, **upd: Any) -> None:
    p = _state_path(s)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({**_state(s), **upd}), encoding="utf-8")


def error_class(err: Any) -> str:
    """Playwright/handler errors can quote the typed value: keep only a fixed class."""
    low = str(err or "").lower()
    return next((c for k, c in _ERRORS if k in low), "other")


def _split(problem: str) -> dict[str, str]:
    kind, _, label = problem.partition(": ")
    if kind.startswith("repeats "):  # "repeats <label> (same opening): <label>"
        kind = "repeats"
    return {"kind": kind, "label": label if label else ""}


def fill_record(job_id: str, plan: dict[str, Any], *, summary: dict[str, Any] | None = None,
                refusals: list[str] = (), exit_code: int | None, total_s: float,
                at: str | None = None) -> dict[str, Any]:
    """One fill attempt as labels only (form questions, never answers). `summary` = gh_fill.fill() output (None
    when refused before the browser). Refusals are `gh_fill.plan_problems()` lines, split at the first ": "."""
    fields = plan.get("fields") or []
    types = {**{f.get("label"): f.get("type") for f in fields}, **{f.get("field_id"): f.get("type") for f in fields}}
    summary = summary or {}
    skipped = [str(x) for x in summary.get("skipped") or []]
    return {"at": at or datetime.now().isoformat(timespec="seconds"), "job_id": job_id,
            "ats": plan.get("ats") or "greenhouse", "exit": exit_code, "total_s": round(total_s, 1),
            "fill_s": summary.get("fill_s"), "filled": int(summary.get("filled") or 0),
            "failed": [{"label": f.get("label"), "type": types.get(f.get("field_id"), types.get(f.get("label"))), "error": error_class(f.get("error"))}
                       for f in summary.get("failed") or []],
            "skipped": [x for x in skipped if not x.endswith(_NOT_ON_FORM)],
            "not_on_form": [x[: -len(_NOT_ON_FORM)] for x in skipped if x.endswith(_NOT_ON_FORM)],
            "empty_required": [str(x) for x in summary.get("empty_required") or []],
            "consent_left": [str(x) for x in summary.get("consent_left") or []],
            "refusals": [_split(p) for p in refusals]}


def append(s: Settings, rec: dict[str, Any]) -> None:
    p = path(s)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


def _jsonl(s: Settings) -> list[dict[str, Any]]:
    try:
        lines = path(s).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except ValueError:  # a torn last line from a killed process: skip it
            continue
    return out


def load_fills(s: Settings) -> list[dict[str, Any]]:
    recs = _jsonl(s)
    seen = {r.get("job_id") for r in recs}
    jobs = Path(s.paths["jobs_dir"])
    for summ in sorted(jobs.glob("*/fill_summary.json")) if jobs.exists() else []:
        jid = summ.parent.name
        if jid in seen:
            continue
        try:
            summary = json.loads(summ.read_text(encoding="utf-8"))
            plan = json.loads((summ.parent / "fill_plan.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        at = datetime.fromtimestamp(summ.stat().st_mtime).isoformat(timespec="seconds")
        recs.append({**fill_record(jid, plan, summary=summary, exit_code=None, total_s=0, at=at), "legacy": True})
    return recs


def reason(note: Any) -> tuple[str, str]:
    """`company_cap: score-job (run …)` -> ("company_cap", ""); `qa fail: relevance=6 …` -> ("qa fail", "relevance")."""
    text = str(note or "").strip()
    if not text:
        return "(no note)", ""
    code, _, rest = text.partition(":")
    code = code.split(" (")[0]
    m = re.match(r"\s*([a-z][a-z0-9_]*)\b(?=[=\s(]|$)", rest) if code in ("qa fail", "prefilter") else None
    return code.strip()[:40], m.group(1) if m else ""


def pipeline_stops(store: Store) -> list[dict[str, Any]]:
    out = []
    for jd in sorted(store.jobs_dir.glob("*/")) if store.jobs_dir.exists() else []:
        st = store._read(jd.name, "status.json") or {}
        if st.get("status") not in STOPPED or not st.get("history"):
            continue
        last = st["history"][-1]
        code, detail = reason(last.get("note"))
        out.append({"job_id": jd.name, "status": st["status"], "reason": code, "detail": detail,
                    "at": str(last.get("at") or "")[:10]})
    return out


def run_stops(s: Settings) -> list[dict[str, Any]]:
    """Headless run attempts that ended short of ok (auth_required, permission_denied, invalid_result ...): the
    stops that never write a job status. `prefiltered` is a score decision, already in status.json."""
    from careeros.runs.runner import CLEAN_STOPS
    from careeros.runs.store import RunStore

    rs, out = RunStore(s), []
    for rid in rs.run_ids():
        for a in rs.load_attempts(rid):
            if a.get("outcome") in (None, "ok", "prefiltered", *CLEAN_STOPS):  # clean stops are not failures
                continue
            out.append({"job_id": str(a.get("job_id") or rid), "status": f"run {a.get('stage') or '?'}",
                        "reason": str(a.get("outcome")), "detail": "",
                        "at": str(a.get("ended_at") or a.get("started_at") or rid[:8])[:10]})
    return out


def _norm(label: Any) -> str:
    return re.sub(r"\s+", " ", str(label or "")).strip().lower()[:90]


def bottlenecks(fills: list[dict[str, Any]], stops: list[dict[str, Any]], items: list[dict[str, Any]],
                today: date) -> list[dict[str, Any]]:
    """Recurring problems ranked by distinct jobs hit (then recent count). `recent`/`prior` = jobs in the last 7 days
    vs the 7 before: the trend."""
    groups: dict[tuple[str, str], dict[str, Any]] = defaultdict(lambda: {"jobs": set(), "ats": set(), "recent": set(),
                                                                         "prior": set(), "fix_key": ""})
    recent_from, prior_from = (today - timedelta(days=6)).isoformat(), (today - timedelta(days=13)).isoformat()

    def add(kind: str, label: str, job: str, at: str, ats: str = "", fix_key: str = "") -> None:  # at "" = no trend
        g = groups[(kind, label)]
        g["jobs"].add(job)
        g["fix_key"] = fix_key or kind
        if ats:
            g["ats"].add(ats)
        if at and at >= recent_from:
            g["recent"].add(job)
        elif at and at >= prior_from:
            g["prior"].add(job)

    for r in fills:
        job, ats = str(r.get("job_id")), str(r.get("ats") or "")
        at = "" if r.get("legacy") else str(r.get("at") or "")[:10]  # legacy mtime is not the attempt time
        for k in ("empty_required", "not_on_form", "consent_left"):
            for lb in r.get(k) or []:
                consent = k == "empty_required" and _CONSENT.search(str(lb))
                add(k, _norm(lb), job, at, ats, "empty_required:consent" if consent else "")
        for f in r.get("failed") or []:
            fk = f"failed:{f.get('error')}"
            add("failed", f"{_norm(f.get('label'))} [{f.get('type') or '?'}: {f.get('error')}]", job, at, ats,
                fk if fk in FIXES else "failed")
        for x in r.get("refusals") or []:
            kind = str(x.get("kind"))
            add(kind, _norm(x.get("label")), job, at, ats, "unanswered" if kind.startswith("unanswered") else kind)
    for x in stops:
        if x["status"].startswith("run "):
            add("stop", f"{x['status']}: {x['reason']}", str(x["job_id"]), str(x.get("at") or ""), fix_key="run")
            continue
        key = f"stop:{x['reason']}"
        lab = f"{x['status']}: {x['reason']}" + (f" ({x['detail']})" if x.get("detail") else "")
        add("stop", lab, str(x["job_id"]), str(x.get("at") or ""), fix_key=key if key in FIXES else "stop")
    for it in items:
        t = str(it.get("Type") or "other")
        if t != ITEM_TYPE:  # our own items never feed back into the ranking
            add("waiting", t, str(it.get("JobID") or it.get("ID") or ""), str(it.get("Created") or "")[:10])
    out = [{"kind": k, "label": lb, "jobs": len(g["jobs"]), "ats": sorted(g["ats"]), "recent": len(g["recent"]),
            "prior": len(g["prior"]), "fix": FIXES.get(g["fix_key"], FIXES.get(k, _FALLBACK))}
           for (k, lb), g in groups.items()]
    return sorted(out, key=lambda b: (b["kind"] in BENIGN, -b["jobs"], -b["recent"], b["kind"], b["label"]))


def _open_items(s: Settings) -> list[dict[str, Any]]:
    from careeros.tracker import Tracker

    try:
        return Tracker(settings=s).list_action_items()
    except Exception:  # noqa: BLE001 - no tracker yet: nothing waiting
        return []


def current(s: Settings, today: date) -> list[dict[str, Any]]:
    return bottlenecks(load_fills(s), pipeline_stops(Store(s)) + run_stops(s), _open_items(s), today)


def _what(b: dict[str, Any]) -> str:
    return f"bottleneck: {b['kind']} '{b['label']}' in {b['jobs']} jobs. {b['fix']}"[:300]


def maybe_analyze(s: Settings, today: date, *, force: bool = False) -> list[str] | None:
    """Every `sample_size` new fill records: each fill bottleneck in >= `min_jobs` jobs becomes one deduped Action
    Item (type `bottleneck`). Pipeline stops and waiting items only go to the digest: they are counts, not bugs.
    None = not enough new samples yet."""
    from careeros.tracker import add_action

    c, recs = config(s), _jsonl(s)
    if not force and len(recs) - int(_state(s).get("analyzed_at_n") or 0) < c["sample_size"]:
        return None
    open_fps = {str(it.get("Detail") or "") for it in _open_items(s) if it.get("Type") == ITEM_TYPE}
    seen = dict(_state(s).get("raised") or {})  # fp -> jobs hit when last raised: a done item comes back only
    raised = []                                  # once the problem hits min_jobs more jobs
    for b in bottlenecks(recs, [], [], today):  # real attempts only: legacy summaries never raise an item
        fp = f"fp:{b['kind']}|{b['label']}"[:200]
        if (b["kind"] != "consent_left" and fp not in open_fps
                and b["jobs"] - int(seen.get(fp) or 0) >= c["min_jobs"]):
            raised.append(add_action(s, _what(b), ITEM_TYPE, priority="L", detail=fp))
            seen[fp] = b["jobs"]
    _save(s, analyzed_at_n=len(recs), raised=seen)
    return raised


def _n(k: int) -> str:
    return f"{k} job" + ("" if k == 1 else "s")


def _trend(b: dict[str, Any]) -> str:
    return "new" if b["recent"] and not b["prior"] else ("up" if b["recent"] > b["prior"] else
                                                         "down" if b["recent"] < b["prior"] else "flat")


_GROUP = {"empty_required": "required questions left empty", "failed": "fields failed", "not_on_form": "fields not on the form"}


def _fill_problems(fixable: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    """Bottlenecks sharing a kind + fix become one problem: (headline, detail, fix), rank order kept."""
    by: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for b in fixable:
        by.setdefault((b["kind"], b["fix"]), []).append(b)
    out = []
    for g in by.values():
        b = g[0]
        labels = [x["label"] for x in g]
        head = (f"{b['kind']}: {b['label']}" if len(g) == 1 else
                f"{len(g)} {_GROUP.get(b['kind'], b['kind'] + ' problems')}: " + "; ".join(labels[:4])
                + (f" +{len(g) - 4} more" if len(g) > 4 else ""))
        ats = sorted({a for x in g for a in x["ats"]})
        trends = sorted({_trend(x) for x in g})
        detail = f"{_n(max(x['jobs'] for x in g))}{', ' + '/'.join(ats) if ats else ''}; " + (
            "new this week" if trends == ["new"] else "trend " + "/".join(trends))
        out.append((head, detail, b["fix"]))
    return out


def _problems(m: dict[str, Any], fixable: list[dict[str, Any]],
              name: Callable[[str], str] = str) -> list[tuple[str, str, str, str]]:
    """Everything worth fixing, worst first: (tone, headline, detail, fix). Jobs by `name` (company, title), never id."""
    bo, sp, cf, fu = m["bounces"], m["submit_problems"], m["confirmation"], m["follow_up"]
    bad, warn = [], []
    if bo["addresses"] >= 10 and (bo["rate_pct"] or 0) >= 30:
        top = f"; the {bo['by_pattern'][0][0]} guess bounced {bo['by_pattern'][0][1]}x" if bo["by_pattern"] else ""
        bad.append(("bad", f"{bo['rate_pct']}% of emails bounce", f"{bo['bounced']} of {bo['addresses']} addresses{top}",
                    "Send only to addresses Apollo/Hunter verified or that delivered before; draft LinkedIn notes for the rest."))
    if sp["clicked_not_submitted"]:
        bad.append(("bad", f"{len(sp['clicked_not_submitted'])} applications clicked submit but never went through",
                    "; ".join(name(j) for j in sp["clicked_not_submitted"][:3])
                    + (f" +{len(sp['clicked_not_submitted']) - 3} more" if len(sp["clicked_not_submitted"]) > 3 else ""), "Check each job for a confirmation; if it never went through, rerun `careeros run apply --job <id>`."))
    if cf["n"] >= 5 and len(cf["unconfirmed"]) * 2 >= cf["n"]:
        warn.append(("warn", f"{len(cf['unconfirmed'])} of {cf['n']} applications have no confirmation email",
                     "a missing email can mean the submit failed", "Run inbox-sync; still none after that means check those submits."))
    if fu["missed"]:
        warn.append(("warn", f"{len(fu['missed'])} applications got no outreach and no reply", f"outreach sent for "
                     f"{fu['outreach_pct']}% of applications", "Paste into Claude: career-os digest: show my applied jobs "
                     "with no outreach yet and draft notes for the best ones."))
    return bad + warn + [("warn", *x) for x in _fill_problems(fixable)]


def _dev(s: Settings, today: date) -> dict[str, Any]:
    from careeros import notify, retro

    c, fills = config(s), load_fills(s)
    top = current(s, today)
    fixable = [b for b in top if b["kind"] not in ("stop", "waiting")][: c["top"]]
    m = retro.compute(s, today)
    st = Store(s)

    def name(jid: str) -> str:
        p = st.load_posting(jid)
        return f"{p.company}, {p.title}" if p else jid
    sc = [("bad" if f["flagged"] else "warn", f"Scout source {scout_health.headline(f)}", scout_health.detail(f),
           f"rerun `careeros scout --only \"{f['company']}\"` and read the error: fix the adapter, the slug, "
           "or start what the source needs (Handshake: the apply browser)") for f in scout_health.failing(s)]
    probs = [p for p in sc if p[0] == "bad"] + _problems(m, fixable, name) + [p for p in sc if p[0] == "warn"]
    verdict = (f"{len(probs)} problem{'s' if len(probs) != 1 else ''} to fix. Worst: {probs[0][1]}." if probs
               else f"Nothing to fix: {len(fills)} form fills, no recurring problem.")
    timed = [r["fill_s"] for r in fills if isinstance(r.get("fill_s"), (int, float))]
    by_ats: dict[str, int] = defaultdict(int)
    for r in fills:
        by_ats[str(r.get("ats"))] += 1
    health = [f"fills: {len(fills)} ({', '.join(f'{k} {v}' for k, v in sorted(by_ats.items()))})",
              f"refused before the browser: {sum(1 for r in fills if r.get('refusals'))}",
              f"with failed fields: {sum(1 for r in fills if r.get('failed'))}",
              f"left required fields empty: {sum(1 for r in fills if r.get('empty_required'))}"]
    if timed:
        health.append(f"median fill time: {statistics.median(timed):.1f}s")
    lists = [(t, [f"{b['label']}: {_n(b['jobs'])} ({_trend(b)})" for b in top if b["kind"] == k][: c["top"]] or ["none"])
             for t, k in (("Pipeline stops (why jobs stop short of applied)", "stop"),
                          ("Waiting on you (open Action Items by type)", "waiting"))]
    head = (probs[0][1].split(": ")[0] if probs[0][1][:1].isdigit() else probs[0][1]) if probs else "all clear"
    subject = f"{notify.TELEMETRY}: " + (head if len(head) <= 35 else head[:34].rstrip() + "\u2026")
    return {"funnel": funnel.compute(s, today), "today": today, "fills": fills, "timed": timed, "m": m, "probs": probs, "verdict": verdict,
            "health": health, "lists": lists, "subject": subject, "retro": retro.render(m, retro.last(s)).rstrip(),
            "sample": c["sample_size"], "ids": m["submit_problems"]["clicked_not_submitted"],
            "never": scout_health.never_checked(s)}


_DEV_FOOT = ("Recurring fill bottlenecks also land as `bottleneck` Action Items every {n} fills. Nothing is auto-fixed. "
             "Sent by career-os; change it in pipeline.yaml telemetry.digest.")


def digest(s: Settings, today: date) -> tuple[str, str]:
    """Developer digest: (subject, plain-text body). Verdict first, then each problem with its fix, then the numbers."""
    d = _dev(s, today)
    top, tail = funnel.sections(d["funnel"])
    lines = []
    for title, rows in top:
        lines += [f"{title}: {rows[0]}" if len(rows) == 1 else title, *([] if len(rows) == 1 else [f"- {r}" for r in rows]), ""]
    lines += [d["verdict"], ""]
    for i, (_t, head, detail, fix) in enumerate(d["probs"], 1):
        lines += [f"{i}. {head} ({detail})", f"   Fix: {fix}"]
    for title, rows in tail:
        lines += ["", title] + [f"- {r}" for r in rows]
    lines += ["", "Fill health", *d["health"]]
    if d["never"]:
        lines += ["", "Scout sources never checked: " + ", ".join(d["never"])]
    for title, rows in d["lists"]:
        lines += ["", title] + [f"- {r}" for r in rows]
    lines += ["", "-" * 40, d["retro"], "", _DEV_FOOT.format(n=d["sample"])]
    return d["subject"], "\n".join(lines) + "\n"


_MORE = "Full numbers: run `careeros telemetry digest` or ask Claude for the career-os dev digest."


def digest_email(s: Settings, today: date) -> tuple[str, str, str]:
    """Short email: verdict, the one fix, the next 3 problems by name. Full detail stays in `careeros telemetry digest`."""
    from careeros import mailstyle as ms

    d = _dev(s, today)
    m, probs = d["m"], d["probs"]
    bo, cf = m["bounces"], m["confirmation"]
    rest = [h for _t, h, _d, _f in probs[1:4]] + ([f"+{len(probs) - 4} more"] if len(probs) > 4 else [])
    top, tail = funnel.sections(d["funnel"])
    text = [f"{title}: {rows[0]}" for title, rows in top] + [""]
    for title, rows in tail:
        text += [title] + [f"- {x}" for x in rows] + [""]
    text += [d["verdict"], ""]
    if probs:
        t, head, detail, fix = probs[0]
        text += [f"Fix first: {head} ({detail}).", f"Do this: {fix}"]
    if rest:
        text += ["", "Also:"] + [f"- {x}" for x in rest]
    fl = freelance_lines(s)
    if fl:
        text += ["", "Freelance feeds:"] + [f"- {x}" for x in fl]
    if d["never"]:
        text += ["", "Scout sources never checked: " + ", ".join(d["never"])]
    if d["ids"]:   # for the `--job <id>` commands above; one list at the end, never inline
        text += ["", "Job ids (submit clicked, not confirmed): " + ", ".join(d["ids"])]
    text += ["", _MORE]
    tiles = [(str(len(d["fills"])), "form fills", f"median {statistics.median(d['timed']):.0f}s" if d["timed"] else ""),
             (f"{bo['rate_pct']}%" if bo["rate_pct"] is not None else "n/a", "outreach emails bounced",
              f"{bo['bounced']} of {bo['addresses']}"),
             (f"{len(cf['unconfirmed'])}/{cf['n']}", "applications with no confirmation email", "")]
    blocks = [*(ms.callout(title, rows[0], "", "bad") if title == "Biggest jam" else ms.section(title, rows)
                for title, rows in top), *(ms.section(title, rows) for title, rows in tail),
              ms.verdict(d["verdict"], probs[0][0] if probs else "good"), ms.stats(tiles)]
    if probs:
        blocks.append(ms.callout("Fix first", f"{head} ({detail}).", fix, t))
    if rest:
        blocks.append(ms.section("Also", rest))
    if fl:
        blocks.append(ms.section("Freelance feeds", fl))
    if d["never"]:
        blocks.append(ms.section("Scout sources never checked", [", ".join(d["never"])]))
    if d["ids"]:
        blocks.append(ms.section("Job ids (submit clicked, not confirmed)", [", ".join(d["ids"])]))
    html = ms.page("career-os telemetry", today.strftime("%a %d %b %Y"), blocks, footer=_MORE)
    return d["subject"], "\n".join(text) + "\n", html


def freelance_lines(s: Settings) -> list[str]:
    """Last freelance run's drop counts and feed problems: pipeline health, kept out of the Jobs email."""
    from careeros import freelance

    st = freelance.load_stats(s)
    if not st:
        return []
    dropped = ", ".join(f"{k}: {n}" for k, n in sorted((st.get("dropped") or {}).items(), key=lambda x: -x[1]))
    return [f"run {st.get('date')}: dropped " + (dropped or "none"), *(st.get("notes") or [])]


_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def maybe_send_dev_digest(s: Settings, now: datetime, *, sender: Callable[..., None] | None = None,
                          keychain: Callable[[str], str] | None = None) -> str:
    """Same SMTP + Keychain path as the candidate digest (`notify`), own cadence `telemetry.digest`: off (default)
    | daily | weekly (on `telemetry.weekly_day`), at `notify.send_at`. Status word like `notify.maybe_send_digest`."""
    from careeros import notify

    c, nc = config(s), notify.config(s)
    if not nc["enabled"] or c["digest"] not in ("daily", "weekly"):
        return "disabled"
    if not nc["email"]:
        return "no_email"
    today = now.date()
    if _state(s).get("dev_last_sent") == today.isoformat():
        return "already_sent"
    if c["digest"] == "weekly" and _DAYS[today.weekday()] != c["weekly_day"]:
        return "not_today"
    if now.strftime("%H:%M") < nc["send_at"]:
        return "too_early"
    try:
        subject, body, html = digest_email(s, today)
        (sender or notify.smtp_send)(nc, subject, body, (keychain or notify.keychain_password)(nc["email"]), html=html)
        _save(s, dev_last_sent=today.isoformat())
    except Exception as e:  # noqa: BLE001 - never crash the tick; the message never contains the password
        return f"error: {type(e).__name__}: {e}"[:200]
    return "sent"
