"""score-job's deterministic hard filters, in code instead of the LLM (`careeros job filters <id>`).

A fail ends scoring like a dealbreaker: score.json gets decision `skip`, fit 0, no tier. Rules reuse the scout
Prefilter and existing config keys; the skill keeps only the judgment calls (sponsorship, clearance, industry,
already applied, safety, prestige).

| fail | rule |
|---|---|
| `company_blocked`  | companies.yaml blocklist (scout filter `blocklist`) |
| `title_senior`     | targets.yaml seniority.exclude_title_keywords in the title (scout filter `seniority`) |
| `location_blocked` | targets.yaml location.blocked_countries (scout filter `location`) |
| `yoe_gt_<n>`       | a required (not preferred) minimum years of experience > seniority.max_years_required (default 3) |
| `pay_senior`       | not early-career (scout NEW_GRAD / NEW_GRAD_TEXT) and USD salary_min >= seniority.pay.max_salary_min (hard ceiling), or, when no years are stated, > seniority.pay.company_ratio x the company's early-career median salary_min (REQ-166) |
| `salary_below_min` | posted salary_max (USD or no currency) < candidate.min_base_usd |
| `location_nonpreferred` | thresholds.min_fit_nonpreferred_location > 100 (never wanted) and every posting location is a US state outside `location.preferred` / `preferred_regions`; not remote when remote_ok, not pay-exempt; unparseable = no fail |

Not a fail: `pay_exempts_location` (structured salary_min, else the lowest base parsed from the description by `posted_min_base_usd`), reported by `job filters`.
"""
from __future__ import annotations

import json
import re
from typing import Any

from careeros.config import Settings, normalize_company

# "6+ years", "at least five years", "5-7 years", "five (5) years", "4 years'"; the clause after it decides if it counts
_WORDS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten".split())}
_N = rf"(?:\d{{1,2}}|(?:{'|'.join(_WORDS)})\b)"
_YEARS = re.compile(rf"(?:(?<![\d.])(?=\d)|\b(?=[a-z]))(?P<n>{_N})(?:\s*\(\d{{1,2}}\))?"
                    rf"(?P<min>\s*(?:\+|plus\b|or more\b)?\s*(?:(?:-|\u2013|to\b|and\b)\s*{_N}\s*\+?)?)\s*years?\b'?"
                    r"(?P<tail>[^.;\n]{0,60})", re.I)
# Without the word "experience" a number counts only when it is stated as a minimum or range ("7+ years") and work follows
_AT_LEAST = re.compile(r"\b(at least|minimum(?: of)?|min\.?)\s*$", re.I)
_WORK = re.compile(r"\s*(?:of|in|as|with|using|professional|relevant|hands-on|industry|\w+ing)\b", re.I)
_NOT_WORK = re.compile(r"\s*(?:in a row|in (?:operation|the making)|with (?:us|the company)|running\b\s*$|"
                       r"of (?:age|growth|runway|funding|service))", re.I)
_CEILING = re.compile(r"\b(up to|less than|fewer than|under|within|every|after|last|past)\s*$", re.I)  # not a minimum
_COMPANY = re.compile(r"\b(we|we've|our|us|has|founded|for|more than|over|building on)\b", re.I)  # company history, not a requirement
_HISTORY = re.compile(r"\bof (investing|history)\b|\bin business\b", re.I)  # "30 years of investing experience"
_OPT_HEAD = re.compile(r"\b(preferred|nice[- ]to[- ]haves?|bonus|plus)\b", re.I)
_REQ_HEAD = re.compile(r"\b(required|requirements?|minimum|must|basic|qualifications|what you need|you have|you bring|"
                       r"you['\u2019]?ll (?:bring|need)|look(?:ing)? for|who you are|must[- ]haves?)\b",
                       re.I)
_OPTIONAL = re.compile(r"\b(prefer\w*|nice to have|bonus|ideally|a plus)\b", re.I)


def min_years_required(text: str) -> int | None:
    """Largest required minimum years of experience stated in `text`, or None. Clauses that say preferred / nice to
    have / bonus, internship-only experience, ceilings ("up to 5 years") and company history never count."""
    found, optional = [], False
    for line in re.split(r"(?<=[.;])\s+|\n", text or ""):
        head = line.strip()
        if head and not _YEARS.search(head) and (len(head) <= 50 or head.endswith(":")):  # section header
            if _OPT_HEAD.search(head):
                optional = True
            elif _REQ_HEAD.search(head):
                optional = False
            continue
        for m in _YEARS.finditer(line):
            tail = m.group("tail").lower().split(",")[0]  # this clause only: "5+ required, 7 preferred"
            if optional or _HISTORY.search(m.group("tail")):
                continue
            if _OPTIONAL.search(tail) or _OPTIONAL.search(line[max(0, m.start() - 25):m.start()]):
                continue
            before = line[max(0, m.start() - 30):m.start()]
            if _COMPANY.search(before.rsplit(":", 1)[-1]) or _CEILING.search(before):  # "Acme has 20 years"
                continue
            minimum = m.group("min").strip() or _AT_LEAST.search(before)
            work = _WORK.match(tail) if tail.strip() else "experience" in m.group("tail").lower()
            if "intern" not in tail and (re.search(r"\bexperience\b", tail)
                                         or (minimum and work and not _NOT_WORK.match(tail))):
                w = m.group("n").lower()
                n = _WORDS[w] if w in _WORDS else int(w)
                if n <= 15 or "experience" in tail:  # "Acme's 30+ years in trading"
                    found.append(n)
    return max(found) if found else None


def max_years(settings: Settings) -> int:
    return int((settings.targets.get("seniority") or {}).get("max_years_required", 3))


_STATES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california", "CO": "colorado",
    "CT": "connecticut", "DE": "delaware", "DC": "district of columbia", "FL": "florida", "GA": "georgia",
    "HI": "hawaii", "ID": "idaho", "IL": "illinois", "IN": "indiana", "IA": "iowa", "KS": "kansas",
    "KY": "kentucky", "LA": "louisiana", "ME": "maine", "MD": "maryland", "MA": "massachusetts",
    "MI": "michigan", "MN": "minnesota", "MS": "mississippi", "MO": "missouri", "MT": "montana",
    "NE": "nebraska", "NV": "nevada", "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico",
    "NY": "new york", "NC": "north carolina", "ND": "north dakota", "OH": "ohio", "OK": "oklahoma",
    "OR": "oregon", "PA": "pennsylvania", "RI": "rhode island", "SC": "south carolina", "SD": "south dakota",
    "TN": "tennessee", "TX": "texas", "UT": "utah", "VT": "vermont", "VA": "virginia", "WA": "", "WV": "west virginia",
    "WI": "wisconsin", "WY": "wyoming"}  # no "washington" name: state or D.C.? "Seattle, WA" still parses by code
# `location.preferred_regions` entries that name US states. "US" itself = every state; any other entry
# (ISO country code, unknown name) makes the check undecidable.
REGION_STATES = {
    "northeast us": "ME NH VT MA RI CT NY NJ PA".split(),
    "midwest us": "OH MI IN IL WI MN IA MO ND SD NE KS".split(),
    "southeast us": "DE MD DC VA WV NC SC GA FL KY TN AL MS AR LA".split(),
    "southwest us": "TX OK NM AZ".split(),
    "west us": "WA OR CA NV ID MT WY UT CO AK HI".split(),
}
_STATE_CODE = re.compile(r"(?:,|\s)\s*([A-Z]{2})\b(?!\.)")


def _states_in(text: str) -> set[str]:
    """Every US state named in `text` by 2-letter code or full name."""
    found = {c for c in _STATE_CODE.findall(text) if c in _STATES}
    low = text.lower()
    return found | {c for c, n in _STATES.items() if n and re.search(rf"(?<![a-z]){n}(?![a-z])", low)}


_COUNTRY = re.compile(r"\s*(united states( of america)?|usa|u\.s\.a?\.?|us)\s*", re.I)


_NAME_TO_CODE = {n: c for c, n in _STATES.items() if n}


def _strict_states(segment: str) -> set[str]:
    """States of a segment that is exactly `City, ST[, City, ST ...]` (state code or full name; parentheticals and
    country words ignored). Anything else in it (an extra city, free text) returns set(): unparsed."""
    toks = [t.strip() for t in re.sub(r"\([^)]*\)", "", segment).split(",") if t.strip()]
    toks = [t for t in toks if not _COUNTRY.fullmatch(t)]
    out: set[str] = set()
    if not toks or len(toks) % 2:
        return set()
    for city, st in zip(toks[::2], toks[1::2]):
        code = st.upper() if st.upper() in _STATES else _NAME_TO_CODE.get(st.lower())
        if not code or city.upper() in _STATES:
            return set()
        out.add(code)
    return out


def posting_states(posting: dict[str, Any]) -> list[str]:
    """Union of the US states in every listed location, [] when any part is not a clean `City, ST` (a bare city,
    "Northeast", extra words). A segment that is only the country ("United States") is ignored."""
    parts = [x for x in re.split(r"[;|\n•/&]| or ", str(posting.get("location") or ""))
             if x.strip() and not _COUNTRY.fullmatch(x)]
    sets = [_strict_states(x) for x in parts]
    return sorted(set().union(*sets)) if parts and all(sets) else []


def preferred_offices(settings: Settings, location: str) -> tuple[list[str], int]:
    """(the candidate's preferred places named in `location`, how many other offices it lists). A place is preferred
    when it names a `location.preferred` city with its state, or a state inside a named `preferred_regions` region
    ("US" alone prefers nothing in particular). Uses the same state parsing as `location_nonpreferred`."""
    loc = settings.targets.get("location") or {}
    cities = []
    for entry in loc.get("preferred") or []:
        name, _, st = str(entry).strip().rpartition(" ")
        if name and st.upper() in _STATES:
            cities.append((name.lower(), st.upper(), f"{name}, {st.upper()}"))
    region = {st for r in loc.get("preferred_regions") or [] for st in REGION_STATES.get(str(r).strip().lower(), [])}
    segs = [x.strip() for x in re.split(r"[;|\n\u2022/&]| or ", location or "") if x.strip() and not _COUNTRY.fullmatch(x)]
    places: list[str] = []
    for seg in segs:   # "San Francisco, Seattle, New York, NY" -> one place per city; a bare state code joins its city
        start = len(places)
        for y in (y.strip() for y in seg.split(",")):
            if len(places) > start and y.upper() in _STATES and len(y) == 2:
                places[-1] += f", {y}"
            elif y:
                places.append(y)
    segs = places
    hits: list[str] = []
    hit_segs = 0
    for seg in segs:
        states, low, got = _states_in(seg), seg.lower(), []
        for name, st, shown in cities:
            if (st in states or not states) and re.search(rf"(?<![a-z]){re.escape(name)}(?![a-z])", low):
                got.append(shown)
        if not got and region & states:
            got.append(", ".join(seg.split(", ")[:2]))
        hits += [g for g in got if g not in hits]
        hit_segs += bool(got)
    return hits, len(segs) - hit_segs


def location_nonpreferred(settings: Settings, posting: dict[str, Any]) -> bool:
    """True only when the non-preferred-location rule is decisive (min fit above 100 = never wanted) and the
    posting is clearly outside the candidate's places. Anything unclear returns False: the skill decides."""
    t, loc = settings.targets.get("thresholds") or {}, settings.targets.get("location") or {}
    if (t.get("min_fit_nonpreferred_location") or 0) <= 100 or pay_exempts_location(settings, posting):
        return False
    text = str(posting.get("location") or "")
    if re.search(r"\bhybrid\b", text, re.I) or (loc.get("remote_ok", True) and (
            posting.get("remote") is True or re.search(r"\bremote\b", text, re.I))):
        return False  # hybrid / remote: the skill decides
    ok: set[str] = set()
    for city in loc.get("preferred") or []:  # "Boston MA": the whole state counts, "Cambridge, MA" is close enough
        ok |= _states_in(str(city))
    for region in loc.get("preferred_regions") or []:
        key = str(region).strip().lower()
        if key in ("us", "usa", "united states") or key not in REGION_STATES:
            return False
        ok.update(REGION_STATES[key])
    states = posting_states(posting)
    return bool(states) and not ok.intersection(states)


_PAY_DEFAULTS = {"enabled": True, "company_ratio": 1.4, "max_salary_min": 220000}
_BANDS: dict[str, tuple[int, dict[str, float]]] = {}  # jobs_dir -> (dir mtime_ns, bands)


def _pay_cfg(settings: Settings) -> dict[str, Any]:
    return {**_PAY_DEFAULTS, **((settings.targets.get("seniority") or {}).get("pay") or {})}


def _usd_min(p: Any) -> float | None:
    lo = p.salary_min
    usd = str(p.salary_currency or "USD").upper() == "USD"
    return float(lo) if usd and isinstance(lo, (int, float)) and lo > 0 else None


def is_early_career(title: str, description: str = "") -> bool:
    from careeros.scout import NEW_GRAD, NEW_GRAD_TEXT
    return bool(NEW_GRAD.search(title or "") or NEW_GRAD_TEXT.search(description or ""))


def early_career_bands(settings: Settings, store: Any = None, mid: bool = False) -> dict[str, float]:
    """{normalize_company(company): median USD salary_min (`mid`: midpoint of min and max) of its early-career-titled
    postings in data/jobs}. Cached per jobs dir until a job dir is added or removed."""
    from statistics import median

    from careeros.store import Store

    jobs = (store or Store(settings)).jobs_dir
    if not jobs.is_dir():
        return {}
    key, mtime = f"{jobs}|{mid}", jobs.stat().st_mtime_ns
    if key in _BANDS and _BANDS[key][0] == mtime:
        return _BANDS[key][1]
    by: dict[str, list[float]] = {}
    for f in jobs.glob("*/posting.json"):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        lo, hi = d.get("salary_min"), d.get("salary_max")
        if mid and isinstance(hi, (int, float)) and isinstance(lo, (int, float)) and hi >= lo >= 20000:
            lo = (lo + hi) / 2
        if (isinstance(lo, (int, float)) and lo > 0 and str(d.get("salary_currency") or "USD").upper() == "USD"
                and is_early_career(str(d.get("title") or ""), str(d.get("description_text") or ""))):
            by.setdefault(normalize_company(str(d.get("company") or "")), []).append(float(lo))
    _BANDS[key] = (mtime, bands := {c: median(v) for c, v in by.items()})
    return bands


def pay_senior(settings: Settings, posting: dict[str, Any], bands: dict[str, float] | None = None) -> str | None:
    """Reason text when pay says the role is above early career (REQ-166), else None. Never for early-career marked
    postings. `max_salary_min` is a hard ceiling (user 2026-12-22); the company ratio below it only counts when the
    posting states no years. A heuristic, so it is a visible, reversible skip at scoring."""
    from careeros.models import Posting

    cfg, p = _pay_cfg(settings), Posting.model_validate(posting)
    lo = _usd_min(p)
    if not cfg["enabled"] or lo is None or is_early_career(p.title, p.description_text):
        return None
    k = lambda n: f"${n / 1000:.0f}K"  # noqa: E731
    cap = cfg["max_salary_min"]
    if cap and lo >= float(cap):
        return f"pay_senior: {k(lo)} min at or above the {k(float(cap))} early-career ceiling (seniority.pay.max_salary_min)"
    if min_years_required(p.description_text) is not None:
        return None
    band = (early_career_bands(settings) if bands is None else bands).get(normalize_company(str(p.company or "")))
    ratio = float(cfg["company_ratio"])
    if band and lo > ratio * band:
        return f"pay_senior: {k(lo)} min vs {p.company} early-career {k(band)} \u00d7{ratio:g}"
    return None


def hard_filters(settings: Settings, posting: dict[str, Any], bands: dict[str, float] | None = None) -> list[str]:
    from careeros.models import Posting
    from careeros.scout import Prefilter, scout_config

    p = Posting.model_validate(posting)
    on = scout_config(settings)["filters"]
    pf = Prefilter(settings, filters=on)
    fails = []
    if on["blocklist"] and settings.is_blocklisted(p.company):
        fails.append("company_blocked")
    if on["seniority"] and pf.title_senior(p.title):
        fails.append("title_senior")
    if on["location"] and pf.location_blocked(p):
        fails.append("location_blocked")
    yrs, cap = min_years_required(p.description_text), max_years(settings)
    if yrs is not None and yrs > cap:
        fails.append(f"yoe_gt_{cap}")
    if pay_senior(settings, posting, bands):
        fails.append("pay_senior")
    floor = (settings.targets.get("candidate") or {}).get("min_base_usd")
    usd = str(p.salary_currency or "USD").upper() == "USD"  # explicit other currency: not comparable, leave to the skill
    if usd and isinstance(p.salary_max, (int, float)) and floor and p.salary_max < floor:
        fails.append("salary_below_min")
    if location_nonpreferred(settings, posting):
        fails.append("location_nonpreferred")
    return fails


# "$124,000", "$124,000\u2014$162,000", "$124,000 to 162,000", "$150k"
_MONEY = re.compile(r"\$\s*(?P<n>\d[\d,]*(?:\.\d+)?)\s*(?P<k>[kK]\b)?"
                    r"(?:\s*(?:-|\u2013|\u2014|to)\s*\$?\s*\d[\d,]*(?:\.\d+)?\s*[kK]?\b)?", re.I)
_NOT_BASE = re.compile(r"equity|bonus|sign-?on|signing|rsu|stock|commission|\bOTE\b", re.I)
_PAY = re.compile(r"salary|base|\bpay\b|compensation|wage|\brange\b", re.I)  # the sentence must be about pay
_MAX = re.compile(r"\bup to\b", re.I)
_NOT_USD = re.compile(r"\b(CAD|GBP|EUR|AUD|CHF|INR)\b|[\u00a3\u20ac]|per hour|/\s*hr|hourly|an hour", re.I)


def posted_min_base_usd(text: str) -> float | None:
    """Lowest posted minimum base (USD) found in a posting's description, or None when unsure.

    Conservative because it relaxes a skip: only `$` amounts from 50,000 to 1,000,000 (so "$200 million", funding
    totals and hourly rates drop out) in a sentence that names pay (salary, base, pay, compensation, wage, range);
    a range counts by its first number; "up to" before the amount means a maximum, not a minimum; amounts whose
    sentence names equity, bonus, sign-on or RSUs are ignored; any other currency or an hourly rate near a counted
    amount means unsure (None). Several ranges (location bands): the lowest minimum."""
    mins = []
    for m in _MONEY.finditer(text):
        n = float(m["n"].replace(",", "")) * (1000 if m["k"] else 1)
        if not 50_000 <= n <= 1_000_000:
            continue
        a = max(text.rfind("\n", 0, m.start()), text.rfind(". ", 0, m.start()))
        b = [i for i in (text.find("\n", m.end()), text.find(". ", m.end())) if i >= 0]
        start = max(a, m.start() - 80, 0)
        ctx = text[start:min(b + [m.end() + 40])]
        above = next((ln.strip() for ln in reversed(text[:max(a, 0)].splitlines()) if ln.strip()), "")
        label = len(above) <= 40 and _PAY.search(above)  # "Salary Range" heading on the line above the amount
        if not (_PAY.search(ctx) or label) or _MAX.search(text, start, m.start()) or _NOT_BASE.search(ctx):
            continue
        if _NOT_USD.search(ctx):
            return None
        mins.append(n)
    return min(mins) if mins else None


def pay_exempts_location(settings: Settings, posting: dict[str, Any]) -> bool:
    """True when the posted minimum base (USD) is at least thresholds.any_location_min_base_usd: score-job then
    skips the non-preferred-location fit rule. Unlisted minimum, other currency or key unset = False."""
    cap = (settings.targets.get("thresholds") or {}).get("any_location_min_base_usd")
    lo = posting.get("salary_min")
    if not isinstance(lo, (int, float)):
        lo = posted_min_base_usd(posting.get("description_text") or "")  # Greenhouse etc.: pay only in the text
    usd = str(posting.get("salary_currency") or "USD").upper() == "USD"
    return bool(cap and usd and isinstance(lo, (int, float)) and lo >= cap)


def reasons(settings: Settings, posting: dict[str, Any], fails: list[str]) -> list[str]:
    """One sentence per fail for score.json `fit_reasons` (the UI's "Why" list)."""
    yrs = min_years_required(posting.get("description_text") or "")
    text = {"company_blocked": "Company: on the blocklist.",
            "title_senior": "Seniority: the title names a level above the target (seniority.exclude_title_keywords).",
            "location_blocked": "Location: in a blocked country.",
            "location_nonpreferred": f"prefilter: location_nonpreferred ({', '.join(posting_states(posting))}): "
                                     "outside the preferred places and non-preferred locations are never wanted "
                                     "(thresholds.min_fit_nonpreferred_location above 100).",
            "salary_below_min": f"Salary: posted maximum {posting.get('salary_max')} is below the minimum base."}
    if "pay_senior" in fails:
        text["pay_senior"] = (f"Seniority: {pay_senior(settings, posting)}; pay marks it above early career "
                              "(seniority.pay).")
    return [text.get(f) or f"Experience: requires {yrs}+ years, above the {max_years(settings)}-year limit; "
            "a dealbreaker, so fit is not scored." for f in fails]


def write_skip(settings: Settings, job_id: str, posting: dict[str, Any], fails: list[str], store: Any = None) -> dict:
    """Write the skip score.json + log line for a hard-filter fail (shared by `job filters` and the score run);
    returns the result dict."""
    from careeros.models import now_iso
    from careeros.scout import Prefilter
    from careeros.store import Store

    store = store or Store(settings)
    cat = Prefilter(settings).title_category(str(posting.get("title") or "")) or "unknown"
    res = {"skill": "score-job", "job_id": job_id, "category": cat, "fit": 0, "tier": None, "decision": "skip",
           "skip_reason": fails[0], "hard_filter_fails": fails,
           "pay_exempts_location": pay_exempts_location(settings, posting)}
    why = reasons(settings, posting, fails)
    store._write(job_id, "score.json", {**res, "company": posting.get("company"), "title": posting.get("title"),
                                        "fit_breakdown": {}, "fit_reasons": why, "reasons": why,
                                        "scored_at": now_iso()})
    store.append_log(job_id, f"category={cat} fit=0 tier=None decision=skip {fails[0]}", component="score-job")
    return res


def compare_with_scores(settings: Settings, store: Any = None) -> list[str]:
    """Job ids Claude scored `prepare` that the hard filters would skip: each one is a prefilter bug."""
    from careeros.store import Store

    store = store or Store(settings)
    bad = []
    for d in sorted(p for p in store.jobs_dir.iterdir() if p.is_dir()):
        sc, post = store._read(d.name, "score.json"), store._read(d.name, "posting.json")
        if sc and post and sc.get("decision") == "prepare" and hard_filters(settings, post):
            bad.append(d.name)
    return bad
