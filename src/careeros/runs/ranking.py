"""Which jobs a run takes first, and why. Pure: candidates in, ranked dicts out, `now` passed in. No LLM.

score = freshness_weight * freshness            (1.0 under fresh_hours, then linear down to 0 at stale_days)
      + dream_bonus        if the company is on the dream list
      + deadline_bonus     if the posting closes within deadline_days (and has not closed)
      + fit_weight * fit   prepare runs only (score runs have no fit yet)
      (fit term is fit_weight * fit * pay factor, prepare and apply, when targets.yaml has a `pay:` section)
      + retry_bonus        a job whose last attempt failed (retried once, then an Action Item)
      + referral_weight * (lift - 1)   prepare only: a 1st-degree connection works there; lift = expected
                           offer odds if you ask for a referral vs applying cold (yield_model.referral_lift)

Order (user 2026-11-28, freshness first): post-age bucket first (`age_bucket_days`, 1 = whole days of age, i.e.
rolling 24 h buckets from `now`, newest first;
undated postings last), then the score above. `age_bucket_days: 0` = the score alone.
Ties break by job id, so the same inputs always give the same order. Every item carries `why`, a short
human reason ("posted 20h ago (+60); dream company (+25)") that `careeros run status` and the UI show.
Within one company, prepare runs then keep the company gate's fit-first order (`fit_first_within_company`).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any


@dataclass
class Candidate:
    job_id: str
    company: str
    title: str
    status: str
    posted_at: datetime | None
    closes_at: date | None = None
    dream: bool = False
    fit: int | None = None
    retry: bool = False
    referral_lift: float | None = None
    pay: float | None = None  # pay factor (careeros.pay); None = not ranking by pay


def age_bucket(posted: datetime | None, now: datetime, bucket_days: float) -> float:
    """0 = posted within the newest `bucket_days`, 1 = the next, ...; undated = inf (after every dated one).
    `bucket_days` 0 = off (every job in one bucket)."""
    if not bucket_days:
        return 0
    if posted is None:
        return math.inf
    return math.floor(max(0.0, (now - posted).total_seconds()) / 86400 / bucket_days)


def is_urgent(posted: date | None, today: date, urgent_days: float) -> bool:
    """Posted fewer than `urgent_days` days ago (Today / digest "urgent" flag). Unknown date = not urgent."""
    return posted is not None and (today - posted).days < urgent_days


def _age(hours: float) -> str:
    return f"{hours:.0f}h" if hours < 48 else f"{hours / 24:.0f}d"


def _fmt(points: float) -> str:
    return f"+{points:g}"


def score_candidate(c: Candidate, w: dict[str, float], now: datetime, stage: str) -> tuple[float, list[str]]:
    total, why = 0.0, []
    if c.posted_at is not None:
        hours = max(0.0, (now - c.posted_at).total_seconds() / 3600)
        full, zero = float(w["fresh_hours"]), float(w["stale_days"]) * 24
        if hours <= full:
            f = 1.0
        elif hours >= zero or zero <= full:
            f = 0.0
        else:
            f = 1 - (hours - full) / (zero - full)
        pts = round(w["freshness_weight"] * f, 2)
        total += pts
        why.append(f"posted {_age(hours)} ago ({_fmt(pts)})")
        if w.get("fresh_boost") and hours <= float(w.get("fresh_boost_hours", 72)):  # REQ-161
            total += w["fresh_boost"]
            why.append(f"fresh boost: applying early gets seen first ({_fmt(w['fresh_boost'])})")
    else:
        why.append("posting date unknown (+0)")
    if c.dream and w["dream_bonus"]:
        total += w["dream_bonus"]
        why.append(f"dream company ({_fmt(w['dream_bonus'])})")
    if c.closes_at is not None and w["deadline_bonus"]:
        days = (c.closes_at - now.date()).days
        if 0 <= days <= w["deadline_days"]:
            total += w["deadline_bonus"]
            why.append(f"closes {c.closes_at.isoformat()} ({_fmt(w['deadline_bonus'])})")
    if (stage == "prepare" or (stage == "apply" and c.pay is not None)) and c.fit is not None and w["fit_weight"]:
        pts = round(c.fit * w["fit_weight"] * (1.0 if c.pay is None else c.pay), 2)
        total += pts
        why.append(f"fit {c.fit}{'' if c.pay is None else f' x pay x{c.pay:.3g}'} ({_fmt(pts)})")
    if stage == "prepare" and c.referral_lift and w.get("referral_weight"):
        pts = round(w["referral_weight"] * (c.referral_lift - 1), 2)
        total += pts
        why.append(f"connection at {c.company}: referral possible, ~{c.referral_lift:.1f}x odds if you ask ({_fmt(pts)})")
    if c.retry and w.get("retry_bonus"):
        total += w["retry_bonus"]
        why.append(f"retry after a failed attempt ({_fmt(w['retry_bonus'])})")
    return round(total, 2), why


def rank(cands: list[Candidate], weights: dict[str, float], now: datetime, stage: str) -> list[dict[str, Any]]:
    out = []
    for c in cands:
        s, why = score_candidate(c, weights, now, stage)
        out.append({"job_id": c.job_id, "company": c.company, "title": c.title, "status": c.status, "fit": c.fit,
                    "score": s, "why": "; ".join(why)})
        if c.pay is not None and c.fit is not None:
            out[-1]["priority"] = round(c.fit * c.pay, 2)
    bucket = {c.job_id: age_bucket(c.posted_at, now, weights.get("age_bucket_days", 0)) for c in cands}
    out.sort(key=lambda r: (bucket[r["job_id"]], -r["score"], r["job_id"]))
    for i, r in enumerate(out, 1):
        r["rank"] = i
    return out


def fit_first_within_company(ranked: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep each company's positions in the global order, but fill them with that company's jobs by priority
    (fit, x pay when ranking by pay; highest first), the same order the company gate hands out slots in. No-op when no job has a fit."""
    if not any(r.get("fit") is not None for r in ranked):
        return ranked
    by_co: dict[str, list[dict[str, Any]]] = {}
    for r in ranked:
        by_co.setdefault(r["company"], []).append(r)
    for rows in by_co.values():
        rows.sort(key=lambda r: (-(r.get("priority") or r.get("fit") or 0), r["rank"] if "rank" in r else 0, r["job_id"]))
    taken = {co: iter(rows) for co, rows in by_co.items()}
    out = []
    for r in ranked:
        nxt = dict(next(taken[r["company"]]))
        if nxt["job_id"] != r["job_id"]:
            nxt["why"] = (nxt.get("why", "") + f"; fit-first within {r['company']}").lstrip("; ")
        out.append(nxt)
    for i, r in enumerate(out, 1):
        if "rank" in r:
            r["rank"] = i
    return out
