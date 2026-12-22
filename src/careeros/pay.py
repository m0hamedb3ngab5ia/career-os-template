"""Rank by pay (user 2026-12-14): priority = fit x pay factor, `targets.yaml: pay`. Never a gate: the blocklist and
hard filters run first. No `pay:` section = off.

pay factor = (salary midpoint / salary floor) ** weight, clamped to [min_factor, max_factor], then x `new_grad_factor`
for postings marked early-career. Midpoint, in order:
the posted USD salary; else the median midpoint of that company's early-career postings in data/jobs; else
`default_usd`. The last two are estimates and are labelled `est`."""
from __future__ import annotations

from typing import Any

from careeros.config import Settings, normalize_company
from careeros.hard_filters import early_career_bands, is_early_career

DEFAULTS = {"weight": 1.0, "min_factor": 0.8, "max_factor": 2.0, "default_usd": None, "bucket_days": 14,
            "new_grad_factor": 1.0}
MIN_ANNUAL = 20000  # smaller posted numbers are hourly or monthly, not comparable


def enabled(settings: Settings) -> bool:
    return bool(settings.targets.get("pay"))


def config(settings: Settings) -> dict[str, Any]:
    return {**DEFAULTS, **(settings.targets.get("pay") or {})}


def _posted(posting: dict[str, Any]) -> list[float]:
    if str(posting.get("salary_currency") or "USD").upper() != "USD":
        return []
    return [float(v) for v in (posting.get("salary_min"), posting.get("salary_max"))
            if isinstance(v, (int, float)) and v >= MIN_ANNUAL]


def estimate(settings: Settings, posting: dict[str, Any]) -> tuple[float | None, str]:
    """(annual USD midpoint or None, "posted" | "company" | "default")."""
    if nums := _posted(posting):
        return sum(nums) / len(nums), "posted"
    band = early_career_bands(settings, mid=True).get(normalize_company(str(posting.get("company") or "")))
    return (band, "company") if band else (config(settings)["default_usd"], "default")


def factor(settings: Settings, posting: dict[str, Any]) -> float:
    if not enabled(settings):
        return 1.0
    c, cand = config(settings), settings.targets.get("candidate") or {}
    floor = cand.get("salary_dropdown_floor_usd") or cand.get("min_base_usd")
    mid, _ = estimate(settings, posting)
    early = posting.get("early_career")  # precomputed by the UI index, which drops the description
    if early is None:
        early = is_early_career(str(posting.get("title") or ""), str(posting.get("description_text") or ""))
    lift = float(c["new_grad_factor"]) if early else 1.0
    if not floor or not mid:
        return lift
    return lift * min(float(c["max_factor"]), max(float(c["min_factor"]), (mid / floor) ** float(c["weight"])))


def priority(settings: Settings, posting: dict[str, Any], fit: float | None) -> float:
    return round((fit or 0) * factor(settings, posting), 2)


def label(settings: Settings, posting: dict[str, Any]) -> str:
    """"$150K-$180K" when posted, "est ~$150K" from the company's other postings, else "est"."""
    k = lambda v: f"${v / 1000:.0f}K"  # noqa: E731
    mid, source = estimate(settings, posting)
    if source == "posted":
        nums = _posted(posting)
        return k(nums[0]) if len(set(nums)) == 1 else f"{k(min(nums))}-{k(max(nums))}"
    return f"est ~{k(mid)}" if source == "company" else "est"
