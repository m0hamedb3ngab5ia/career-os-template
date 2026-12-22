"""Whole-process retro (user 2026-12-01): what could be faster, what is buggy or doesn't fill, application quality,
follow-up coverage, replies by channel, confirmation emails. A trend line, never Action Items.

Reads what the pipeline already writes: each job's `status.json` history (stage times, channel, replies,
"confirmation <date>" notes from inbox-sync), `qa.json`, `outreach.json`, `attempts.jsonl` (one line per Chrome
`ApplySession.save`) and `data/telemetry/fills.jsonl` (`apply fill`). `maybe_retro()` (tick) writes
`data/telemetry/retro-<date>.txt` once a day and again every `telemetry.retro_every` (10) new applications, and keeps
one snapshot per report in `retro.jsonl` for the trend.
"""
from __future__ import annotations

import json
import re
import statistics
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from careeros.config import Settings
from careeros.store import Store

APPLIED = ("applied", "screening", "interview", "offer")
REPLIED = ("screening", "interview", "offer", "rejected")
STAGES = (("score", "found", "scored"), ("prepare", "scored", "qa"), ("qa", "qa", "queued"),
          ("to_apply", "queued", "applied"))  # "qa" = qa.json reviewed_at


def _dt(v: Any) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None
    except ValueError:
        return None
    return d.replace(tzinfo=timezone.utc) if d and not d.tzinfo else d


def _recent(day: Any, since: datetime) -> bool:
    """Gap 5: only the window counts (an all-time bounce rate kept a fixed 2026-12-01 problem on top). No date = count."""
    d = _dt(day)
    return d is None or d >= since


def _json(p: Path) -> dict[str, Any]:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _lines(p: Path) -> list[dict[str, Any]]:
    try:
        raw = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for x in raw:
        try:
            out.append(json.loads(x))
        except ValueError:  # torn line: skip
            continue
    return [r for r in out if isinstance(r, dict)]


def config(s: Settings) -> dict[str, int]:
    c = s.pipeline.get("telemetry") or {}
    return {"every": max(1, int(c.get("retro_every") or 10)), "window": max(1, int(c.get("retro_window_days") or 14)),
            "confirm": max(0, int(c.get("confirm_after_days", 2) or 0))}


def out_dir(s: Settings) -> Path:
    return Path(s.paths["jobs_dir"]).parent / "telemetry"


def _pct(k: int, n: int) -> int | None:
    return round(100 * k / n) if n else None


def _med(xs: list[float]) -> float | None:
    return round(statistics.median(xs), 1) if xs else None


def compute(s: Settings, today: date) -> dict[str, Any]:
    from careeros import follow_ups, telemetry
    from careeros.email_guess import pattern_of

    store, c = Store(s), config(s)
    since = datetime.combine(today - timedelta(days=c["window"]), datetime.min.time(), tzinfo=timezone.utc)
    after = follow_ups.after_days(s)
    stages: dict[str, list[float]] = {k: [] for k, _, _ in STAGES}
    attempts: list[dict[str, Any]] = []
    qas: list[dict[str, Any]] = []
    channels: dict[str, Counter] = {}
    addresses, held, patterns = 0, 0, Counter()
    applied, sent_any, missed, unconfirmed, confirmed, conf_n = 0, 0, [], [], 0, 0
    for f in sorted(store.jobs_dir.glob("*/status.json")) if store.jobs_dir.exists() else []:
        jd, jid = f.parent, f.parent.name
        if jid.startswith("_"):
            continue
        st, qa = _json(f), _json(jd / "qa.json")
        hist = [e for e in st.get("history") or [] if isinstance(e, dict)]
        first = {}
        for e in hist:
            first.setdefault(e.get("status"), _dt(e.get("at")))
        first["qa"] = _dt(qa.get("reviewed_at"))
        for name, a, b in STAGES:
            ta, tb = first.get(a), first.get(b)
            if ta and tb and tb >= ta and tb >= since:
                stages[name].append((tb - ta).total_seconds() / 3600)
        if qa and (first["qa"] or since) >= since:
            qas.append(qa)
        attempts += [{**r, "job_id": jid} for r in _lines(jd / "attempts.jsonl") if (_dt(r.get("at")) or since) >= since]
        for d in _json(jd / "outreach.json").get("drafts") or []:
            if isinstance(d, dict) and (d.get("sent") is True or d.get("bounced")):
                bl = [b for b in d.get("bounced") or [] if isinstance(b, dict) and _recent(b.get("date"), since)]
                addresses += len(bl) + (d.get("sent") is True and _recent(d.get("sent_at") or d.get("sent_date"), since))
                patterns.update(str(b.get("pattern") or pattern_of(str(b.get("to") or ""), str(d.get("contact") or ""))
                                    or "unknown") for b in bl)  # older bounces: derive it
                held += bool(bl and d.get("hold"))
        start = next((e for e in hist if e.get("status") in APPLIED), None)
        if not start:
            continue
        applied += 1
        when = _dt(start.get("at"))
        statuses = {e.get("status") for e in hist}
        ch = channels.setdefault(st.get("channel") or "cold", Counter())
        ch["n"] += 1
        ch["responses"] += bool(statuses & set(REPLIED))
        ch["rejected"] += "rejected" in statuses and not statuses & {"interview", "offer"}
        sent = any(isinstance(d, dict) and d.get("sent") is True
                   for d in _json(jd / "outreach.json").get("drafts") or [])
        sent_any += sent
        age = (today - when.date()).days if when else 0
        if not sent and st.get("status") == "applied" and age >= after:
            missed.append(jid)
        if age >= c["confirm"]:
            conf_n += 1
            if statuses & set(REPLIED) or any(str(e.get("note") or "").lower().startswith("confirmation")
                                               for e in hist):
                confirmed += 1
            else:
                unconfirmed.append(jid)
    stage_h = {k: _med(v) for k, v in stages.items()}
    timed = {k: v for k, v in stage_h.items() if v is not None}
    due = [r["FollowUpDue"] for r in follow_ups.contact_rows(store, s) if r.get("FollowUpDue")]
    fails = Counter(r for qa in qas for r in {re.split(r"[:=(]", str(x))[0].strip() for x in qa.get("fail_reasons") or []} if r)
    means = [float(q["mean"]) for q in qas if isinstance(q.get("mean"), (int, float))]
    bad = [a for a in attempts if a.get("outcome") != "submitted"]
    fill_top = [f"{b['kind']}: {b['label']} ({b['jobs']} jobs)"
                for b in telemetry.bottlenecks(telemetry.load_fills(s), [], [], today)
                if b["kind"] not in ("stop", "waiting", "not_on_form", "consent_left")][:3]
    return {
        "date": today.isoformat(), "window_days": c["window"], "confirm_days": c["confirm"], "applied": applied,
        "stages_h": stage_h, "slowest": max(timed, key=timed.get) if timed else None,
        "attempts": {"n": len(attempts), "submitted": len(attempts) - len(bad),
                     "verify_errors": sum(int(a.get("verify_errors") or 0) for a in attempts),
                     "median_s": _med([a["duration_s"] for a in attempts if isinstance(a.get("duration_s"), int)]),
                     "top_reasons": [list(x) for x in Counter(a.get("reason") or a.get("outcome") for a in bad).most_common(5)],
                     "top_failed_steps": [list(x) for x in Counter(x for a in attempts for x in a.get("failed_steps") or []).most_common(5)],
                     "fill_bottlenecks": fill_top},
        "qa": {"n": len(qas), "failed": sum(1 for q in qas if q.get("pass") is False),
               "pass_pct": _pct(sum(1 for q in qas if q.get("pass") is True), len(qas)),
               "median_mean": _med(means), "top_fails": [list(x) for x in fails.most_common(5)],
               "buckets": {"<6": sum(m < 6 for m in means), "6-7": sum(6 <= m < 7 for m in means),
                           "7-8": sum(7 <= m < 8 for m in means), "8+": sum(m >= 8 for m in means)}},
        "follow_up": {"outreach_pct": _pct(sent_any, applied), "due": sum(d == today.isoformat() for d in due),
                      "overdue": sum(d < today.isoformat() for d in due), "missed": missed},
        "channels": [{"channel": k, "n": v["n"], "responses": v["responses"], "rejected": v["rejected"],
                      "response_pct": _pct(v["responses"], v["n"])} for k, v in sorted(channels.items())],
        "bounces": {"addresses": addresses, "bounced": sum(patterns.values()), "held": held,
                    "rate_pct": _pct(sum(patterns.values()), addresses),
                    "by_pattern": [[k, n] for k, n in sorted(patterns.items(), key=lambda x: (-x[1], x[0]))]},
        "submit_problems": {
            "clicked_not_submitted": sorted({a["job_id"] for a in bad if a.get("submit_clicked")}),
            "blocked": sum(a.get("outcome") == "blocked" for a in attempts),
            "failed": sum(a.get("outcome") == "failed" for a in attempts),
            "no_confirmation_page": sum(a.get("outcome") == "submitted" and a.get("confirmed") is False
                                        for a in attempts),
            "no_email": unconfirmed},
        "confirmation": {"n": conf_n, "confirmed": confirmed, "unconfirmed": unconfirmed},
    }


def _trend(m: dict[str, Any], prev: dict[str, Any] | None) -> str:
    if not prev:
        return "Trend: first retro, nothing to compare yet."
    conf = lambda x: _pct(x["confirmation"]["confirmed"], x["confirmation"]["n"])  # noqa: E731
    pairs = [("applied", prev.get("applied"), m["applied"]),
             ("QA pass %", prev["qa"].get("pass_pct"), m["qa"]["pass_pct"]),
             ("outreach %", prev["follow_up"].get("outreach_pct"), m["follow_up"]["outreach_pct"]),
             ("missed follow-ups", len(prev["follow_up"].get("missed") or []), len(m["follow_up"]["missed"])),
             ("confirmed %", conf(prev), conf(m)),
             ("slowest stage", prev.get("slowest"), m["slowest"])]
    return f"Trend vs {prev.get('date')}: " + ", ".join(f"{k} {a} -> {b}" for k, a, b in pairs)


def render(m: dict[str, Any], prev: dict[str, Any] | None = None) -> str:
    st, at, qa, fu, cf = m["stages_h"], m["attempts"], m["qa"], m["follow_up"], m["confirmation"]
    hrs = ", ".join(f"{k} {v}h" for k, v in st.items() if v is not None) or "no data"
    lines = [f"career-os retro {m['date']} (last {m['window_days']} days; {m['applied']} applications all-time)",
             _trend(m, prev), "",
             "Speed (median hours per stage)", f"{hrs}; slowest stage: {m['slowest'] or 'n/a'}", "",
             "Apply attempts (Chrome sessions)",
             f"{at['n']} attempts, {at['submitted']} submitted, {at['verify_errors']} verification errors, "
             f"median {at['median_s'] or 'n/a'}s",
             "stopped by: " + (", ".join(f"{k} {n}" for k, n in at["top_reasons"]) or "nothing"),
             "failed steps: " + (", ".join(f"{k} {n}" for k, n in at["top_failed_steps"]) or "none"),
             "fill bottlenecks: " + ("; ".join(at["fill_bottlenecks"]) or "none"), "",
             "Quality (QA)",
             f"{qa['n']} reviewed, {qa['failed']} failed, pass {qa['pass_pct'] if qa['pass_pct'] is not None else 'n/a'}%, "
             f"median score {qa['median_mean'] or 'n/a'}; scores " + ", ".join(f"{k}: {v}" for k, v in qa["buckets"].items()),
             "fail reasons: " + (", ".join(f"{k} {n}" for k, n in qa["top_fails"]) or "none"), "",
             "Follow-up coverage",
             f"outreach sent for {fu['outreach_pct'] if fu['outreach_pct'] is not None else 'n/a'}% of applications; "
             f"follow-ups due today {fu['due']}, overdue {fu['overdue']}; "
             f"missed (applied, no outreach, no reply): {len(fu['missed'])}"
             + (f" ({', '.join(fu['missed'][:10])})" if fu["missed"] else ""), "",
             "Replies by channel"]
    lines += [f"- {r['channel']}: {r['n']} applied, {r['responses']} replied ({r['response_pct']}%), "
              f"{r['rejected']} rejected" for r in m["channels"]] or ["none yet"]
    bo, sp = m["bounces"], m["submit_problems"]
    lines += ["", "Email bounces",
              f"{bo['bounced']} of {bo['addresses']} addresses bounced ({bo['rate_pct'] if bo['rate_pct'] is not None else 'n/a'}%); "
              f"{bo['held']} contacts held after bouncing; by pattern: "
              + (", ".join(f"{k} {n}" for k, n in bo["by_pattern"]) or "none"),
              "", "Submission problems",
              f"submit clicked but not submitted: {len(sp['clicked_not_submitted'])}"
              + (f" ({', '.join(sp['clicked_not_submitted'][:10])})" if sp["clicked_not_submitted"] else "")
              + f"; blocked {sp['blocked']}; failed {sp['failed']}; submitted with no confirmation page "
              f"{sp['no_confirmation_page']}; no confirmation email after {m.get('confirm_days', 2)}+ days "
              f"{len(sp['no_email'])}"]
    lines += ["", "Inbox confirmations",
              f"{cf['confirmed']} of {cf['n']} applications have a confirmation or reply email"
              + (f"; none seen for {', '.join(cf['unconfirmed'][:10])} (check the submit went through, run inbox-sync)"
                 if cf["unconfirmed"] else ""),
              "", "Telemetry only: no Action Items are raised from this report."]
    return "\n".join(lines) + "\n"


def last(s: Settings) -> dict[str, Any] | None:
    snaps = _lines(out_dir(s) / "retro.jsonl")
    return snaps[-1] if snaps else None


def maybe_retro(s: Settings, now: datetime, *, force: bool = False) -> str:
    """Write the retro once a day and again every `retro_every` new applications. Status word for the tick."""
    prev, today = last(s), now.date()
    m = compute(s, today)
    if not force and prev and prev.get("date") == today.isoformat() \
            and m["applied"] - int(prev.get("applied") or 0) < config(s)["every"]:
        return "not_due"
    d = out_dir(s)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"retro-{today.isoformat()}.txt").write_text(render(m, prev), encoding="utf-8")
    with (d / "retro.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(m) + "\n")
    return "written"
