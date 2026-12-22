"""Why jobs were skipped and what would unlock the most of them. Read-only, suggest-only (no config writes)."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any, Callable

NEAR_MISS = 10  # fit within this many points under the prepare threshold
FLEX = {"location": ("location_nonpreferred", "location_blocked"), "years": ("yoe_gt_",), "salary": ("salary_below_min",)}


def _reason(s: dict[str, Any]) -> str:
    fails = s.get("hard_filter_fails") or []
    return fails[0] if fails else str(s.get("skip_reason") or "unknown")


def _near_miss(s: dict[str, Any], min_fit: float) -> bool:
    """Skipped only for fit, and within NEAR_MISS points under the prepare threshold."""
    return (s.get("decision") == "skip" and s.get("skip_reason") == "below_min_fit" and s.get("fit") is not None
            and min_fit - NEAR_MISS <= s["fit"] < min_fit)


def skip_insights(scores: list[dict[str, Any]], min_fit: float, credit: Callable[[list[str]], dict[str, str]],
                  top: int = 8) -> dict[str, Any]:
    """`credit(skills)` returns the skills master.yaml already evidences (synonyms/implications)."""
    skipped = [s for s in scores if s.get("decision") == "skip"]
    reasons = Counter(_reason(s) for s in skipped)
    near, tot, miss = Counter(), Counter(), Counter()
    for s in skipped:
        if not _near_miss(s, min_fit):
            continue
        sk = list(set(s.get("missing_skills") or []))
        done = credit(sk)
        for k in sk:
            (miss if k in done else near)[k] += 1
    learnable = sorted(near, key=lambda k: (-near[k], k))[:top]
    flex = []
    for name, prefixes in FLEX.items():
        def in_f(r: str, prefixes=prefixes) -> bool:
            return any(r.startswith(p) for p in prefixes)
        hit = [s for s in skipped if any(in_f(r) for r in s.get("hard_filter_fails") or [])]
        if hit:
            flex.append({"filter": name, "blocked": len(hit),
                         "rescored": sum(1 for s in hit if all(in_f(r) for r in s["hard_filter_fails"]))})
    return {"skipped": len(skipped), "min_fit": min_fit,
            "reasons": [{"reason": r, "count": n} for r, n in reasons.most_common()],
            "skills": {"learnable": [{"skill": k, "near_miss": near[k]} for k in learnable],
                       "scorer_misses": [{"skill": k, "count": n} for k, n in miss.most_common(top)]},
            "flex": flex}


def unlock_questions(scores: list[dict[str, Any]], min_fit: float, credit: Callable[[list[str]], dict[str, str]],
                     top: int = 10) -> list[dict[str, Any]]:
    """Posting must-haves the profile does not evidence, ranked by how many prepared and near-miss jobs ask for them.
    Each becomes a question only the candidate can answer; nothing is claimed until they add a true bullet."""
    prepared, near, spell = Counter(), Counter(), {}
    for s in scores:
        bucket = prepared if s.get("decision") == "prepare" else near if _near_miss(s, min_fit) else None
        if bucket is None:
            continue
        for key, k in {str(x).strip().casefold(): str(x).strip() for x in s.get("missing_skills") or [] if str(x).strip()}.items():
            spell.setdefault(key, k)  # first spelling seen ("Data Modeling" and "Data modeling" are one skill)
            bucket[key] += 1
    done = {k.casefold() for k in credit(list(spell.values()))}
    keys = sorted((k for k in spell if k not in done), key=lambda k: (-(prepared[k] + near[k]), -prepared[k], k))[:top]
    out = []
    for k in keys:
        n, m = prepared[k] + near[k], near[k]
        q = f"Have you used {spell[k]} at work or in a project? {n} posting{'s ask' if n != 1 else ' asks'} for it"
        out.append({"skill": spell[k], "prepared": prepared[k], "near_miss": m, "jobs": n,
                    "question": q + (f" ({m} skipped just under the fit bar)." if m else ".")})
    return out


def load_scores(jobs_dir: Path) -> list[dict[str, Any]]:
    out = []
    for f in sorted(Path(jobs_dir).glob("*/score.json")):
        try:
            out.append(json.loads(f.read_text()))
        except (OSError, ValueError):
            continue
    return out
