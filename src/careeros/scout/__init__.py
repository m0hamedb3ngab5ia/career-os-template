from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from careeros.config import ConfigError, Settings, get_settings
from careeros.match import prescore_for
from careeros.models import Posting
from careeros.safety import registry
from careeros import scout_health
from careeros.runs.atomic import write_text
from careeros.safety.ghost import _d, check_ghost, history_key, load_signals
from careeros.safety.registry import is_flagged
from careeros.safety.scam import apply_levels, verdict
from careeros.scout.ashby import AshbyAdapter
from careeros.scout.base import Adapter, BoardNotFound, FetchError
from careeros.scout.greenhouse import GreenhouseAdapter
from careeros.scout.handshake import HandshakeAdapter
from careeros.scout.lever import LeverAdapter
from careeros.scout.simplify import SimplifyAdapter, WorkdayPacer, drop_known, enrich as enrich_simplify, retry_workday
from careeros.store import Store

ADAPTERS: dict[str, type[Adapter]] = {
    "greenhouse": GreenhouseAdapter,
    "lever": LeverAdapter,
    "ashby": AshbyAdapter,
    "handshake": HandshakeAdapter,  # aggregator: one board, many employers; needs the signed-in apply browser
    "simplify": SimplifyAdapter,  # aggregator: SimplifyJobs new-grad listings.json, public, no browser
}

# Built-in location words per ISO country code, used when that code is in `location.blocked_countries`.
# Extend or override per code with `targets.yaml: location.country_aliases`. Codes not listed anywhere
# fall back to matching the code itself as a word ("Remote (DE)").
COUNTRY_ALIASES: dict[str, list[str]] = {
    "DE": ["germany", "berlin", "munich", "hamburg", "frankfurt"],
    "CN": ["china", "beijing", "shanghai", "shenzhen", "hangzhou"],
    "RU": ["russia", "moscow"],
    "IN": ["india", "bangalore", "bengaluru", "hyderabad", "pune", "mumbai", "chennai", "gurgaon", "noida"],
    "GB": ["united kingdom", "uk", "london", "england"],
    "CA": ["canada", "toronto", "vancouver", "montreal"],
}


@dataclass
class BoardResult:
    company: str
    ats: str
    slug: str
    status: str = "ok"  # ok | bad_slug | error | skipped
    fetched: int = 0
    new: int = 0
    stored: int = 0
    filtered_title: int = 0
    filtered_location: int = 0
    filtered_blocklist: int = 0
    filtered_seniority: int = 0
    filtered_flagged: int = 0
    filtered_ghost: int = 0
    filtered_work_mode: int = 0
    filtered_age: int = 0
    error: str = ""
    stored_ids: list[str] = field(default_factory=list)


@dataclass
class ScoutSummary:
    boards: list[BoardResult] = field(default_factory=list)

    @property
    def bad_slugs(self) -> list[BoardResult]:
        return [b for b in self.boards if b.status == "bad_slug"]

    @property
    def errors(self) -> list[BoardResult]:
        return [b for b in self.boards if b.status == "error"]

    @property
    def totals(self) -> dict[str, int]:
        keys = ("fetched", "new", "stored", "filtered_title", "filtered_location", "filtered_blocklist", "filtered_seniority",
                "filtered_flagged", "filtered_ghost", "filtered_work_mode", "filtered_age")
        return {k: sum(getattr(b, k) for b in self.boards) for k in keys}


def _kw_regex(keywords: list[str]) -> re.Pattern[str] | None:
    kws = [k for k in keywords if k]
    if not kws:
        return None
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(re.escape(k) for k in kws) + r")(?![a-z0-9])", re.I)


WORK_MODES = ("remote", "hybrid", "onsite")


def _mode(word: object) -> str:
    return re.sub(r"[^a-z]", "", str(word).lower())  # "On-site", "on_site" -> "onsite"


SCOUT_FILTERS = ("blocklist", "flagged", "title", "seniority", "location", "ghost")


def scout_config(settings: Settings) -> dict[str, Any]:
    """`targets.yaml: scout` with defaults: every adapter source on, every filter on.

    scout:
      sources: [greenhouse, lever, ashby, handshake, simplify]   # ATS families to fetch; boards on others are skipped
      filters:                              # set one to false to keep those postings
        blocklist: true    # companies.yaml blocklist
        flagged: true      # high-confidence entries in data/flagged_registry.yaml
        title: true        # category title_keywords (off = keep every title, category unknown)
        seniority: true    # targets.yaml seniority.exclude_title_keywords
        location: true     # targets.yaml location.blocked_countries
        ghost: true        # ghost-job skip (old, not updated, company not hiring, not evergreen)
    """
    raw = settings.targets.get("scout") or {}
    sources = [str(x).lower() for x in (raw.get("sources") or list(ADAPTERS))]
    filters = {k: bool((raw.get("filters") or {}).get(k, True)) for k in SCOUT_FILTERS}
    return {"sources": sources, "filters": filters}


# Early-career markers, one definition (REQ-166): the new-grad post-age window and the pay_senior exemption.
_EARLY = (r"new[\s-]*(college[\s-]*)?grad\w*|university[\s-]*(grad\w*|recruit\w*)|entry[\s-]*level|early[\s-]*career"
          r"|emerging[\s-]*talent|residen(cy|t)\b|20\d\d[\s-]*(start|grad(uate)?s?)|class[\s-]+of[\s-]+20\d\d")
NEW_GRAD = re.compile(rf"\b({_EARLY}|graduate|campus|associate)\b|\(20\d\d\)"  # titles; "(2027)" = class year
                      r"|\b(engineer|developer|scientist|analyst)\s+(I|1)\b(?![\w.])", re.I)
# Descriptions talk about "graduate degrees" and "campuses": only the unambiguous markers, plus "0-1 years".
NEW_GRAD_TEXT = re.compile(rf"\b({_EARLY}|0\s*(-|\u2013|to)\s*[12]\s*years?)\b", re.I)


class Prefilter:
    def __init__(self, settings: Settings, flagged: list[dict[str, Any]] | None = None,
                 filters: dict[str, bool] | None = None):
        self.s = settings
        self.flagged = [e for e in flagged or [] if str(e.get("confidence", "high")) == "high"]
        self.on = filters or {k: True for k in SCOUT_FILTERS}
        self.active: dict[str, re.Pattern[str] | None] = {
            cat: _kw_regex(kws) for cat, kws in settings.title_keywords().items()
        }
        self.excluded = _kw_regex(settings.excluded_title_keywords())
        self.senior = _kw_regex(settings.seniority_exclude_keywords())
        self.blocked_countries = settings.blocked_countries()
        self.country_aliases = {**COUNTRY_ALIASES, **settings.country_aliases()}
        age = (settings.targets.get("scout") or {}).get("max_post_age_days")
        self.max_age = int(age) if age else None  # null/0 = off
        grad_age = (settings.targets.get("scout") or {}).get("new_grad_max_post_age_days")
        self.new_grad_max_age = int(grad_age) if grad_age else self.max_age  # unset = same window
        modes = (settings.targets.get("location") or {}).get("work_modes") or WORK_MODES
        self.work_modes = {_mode(m) for m in modes}

    def title_category(self, title: str) -> str | None:
        t = title.lower()
        for cat, rx in self.active.items():
            if rx and rx.search(t):
                return cat
        return None

    def title_excluded(self, title: str) -> bool:
        return bool(self.excluded and self.excluded.search(title.lower()))

    def title_senior(self, title: str) -> bool:
        return bool(self.senior and self.senior.search(title.lower()))

    def location_blocked(self, p: Posting) -> bool:
        if not self.blocked_countries:
            return False
        raw_country = str(p.raw.get("country") or "").upper()
        if raw_country and raw_country in self.blocked_countries:
            return True
        addr = p.raw.get("address") or {}
        addr_country = ""
        if isinstance(addr, dict):
            pa = addr.get("postalAddress") or {}
            addr_country = str(pa.get("addressCountry") or "")
            if addr_country.upper() in self.blocked_countries:
                return True
        # Ashby's addressCountry is usually a full name ("Germany"), so run it through the aliases too.
        loc = f"{p.location or ''} {addr_country}".lower()
        for code in self.blocked_countries:
            for alias in self.country_aliases.get(code, [code.lower()]):
                if re.search(r"(?<![a-z])" + re.escape(alias) + r"(?![a-z])", loc):
                    return True
        return False

    def too_old(self, p: Posting) -> bool:
        """Posted more than `scout.max_post_age_days` ago by the posting's own dates (no date = kept); new-grad
        titles use `scout.new_grad_max_post_age_days` (campus roles stay open for months). Dream firms
        (`Settings.is_dream`) have no window: they keep reqs open for months, so a posting still on their board is
        live (user 2026-12-16, docs/research/pay-gap-analysis.md)."""
        if self.s.is_dream(p.company or ""):
            return False
        known = [d for d in (_d(p.posted_at), _d(p.first_published)) if d]
        cap = self.new_grad_max_age if NEW_GRAD.search(p.title or "") else self.max_age
        return bool(cap and known and (date.today() - min(known)).days > cap)

    def work_mode(self, p: Posting) -> str | None:
        """remote | hybrid | onsite from the ATS field or the location/title words; None = can't tell."""
        mode = _mode(p.raw.get("workplaceType") or "")
        if mode in WORK_MODES:
            return mode
        text = f"{p.location} {p.title}".lower()
        for word, found in (("hybrid", "hybrid"), ("on-site", "onsite"), ("onsite", "onsite"), ("remote", "remote")):
            if word in text:
                return found
        return "remote" if p.remote else None

    def mode_blocked(self, p: Posting) -> bool:
        return not self.work_modes >= set(WORK_MODES) and self.work_mode(p) not in (None, *self.work_modes)

    def check(self, p: Posting) -> tuple[bool, str, str | None]:
        """Return (passes, reason, category)."""
        if self.on["blocklist"] and self.s.is_blocklisted(p.company):
            return False, "blocklist", None
        if self.on["flagged"] and self.flagged and is_flagged(self.flagged, p.company, p.apply_url or p.url):
            return False, "flagged", None
        cat = self.title_category(p.title)
        if self.on["title"] and (cat is None or self.title_excluded(p.title)):
            return False, "title", cat
        if self.on["seniority"] and self.title_senior(p.title):
            return False, "seniority", cat
        if self.on["location"] and self.location_blocked(p):
            return False, "location", cat
        if self.mode_blocked(p):
            return False, "work_mode", cat
        if self.too_old(p):
            return False, "age", cat
        return True, "ok", cat


def run_scout(
    settings: Settings | None = None,
    store: Store | None = None,
    only: list[str] | None = None,
    log=print,
) -> ScoutSummary:
    s = settings or get_settings()
    st = store or Store(s)
    cfg = scout_config(s)
    pf = Prefilter(s, flagged=registry.load(registry.default_path(s)), filters=cfg["filters"])
    if cfg["filters"]["title"] and not any(pf.active.values()):
        # Every title would fail the prefilter and be marked seen for good; refuse instead.
        raise ConfigError("no active category has title_keywords in config/categories.yaml; refusing to scout")
    seen = st.load_seen()
    signals = load_signals(s)
    summary = ScoutSummary()
    wd = s.pipeline.get("workday") or {}  # Workday rate-limits per IP: pace every fetch (TODO.md gap 13)
    pacer = WorkdayPacer(st.seen_file.with_name("workday_pace.json"), interval=float(wd.get("interval_seconds", 6)),
                         cooldown=60 * float(wd.get("cooldown_minutes", 30)))

    for jid in [] if only else list(st.iter_job_ids()):  # REQ-133: backfill raw.prescore (data/ is canonical)
        try:
            if (st.job_dir(jid) / "score.json").exists():
                continue
            doc = st._read(jid, "posting.json")
            raw = doc.get("raw") if isinstance(doc, dict) else None
            if not isinstance(doc, dict) or not isinstance(raw, dict) or "prescore" in raw:
                continue
            raw["prescore"] = prescore_for(s, doc)
            st._write(jid, "posting.json", doc)  # only raw.prescore changes: no model round trip, no re-scan
        except Exception as e:  # noqa: BLE001 - one bad job must not abort the scout run
            log(f"[scout] prescore backfill skipped {jid}: {e}")

    # Simplify last: its listings are dropped when a native board already has the job (full record first).
    for board in sorted(s.boards, key=lambda b: str(b.get("ats", "")).lower() == "simplify"):
        company = str(board.get("company", "?"))
        ats = str(board.get("ats", "")).lower()
        slug = str(board.get("slug") or board.get("url") or "")
        if only and not any(o.lower() in (company.lower(), slug.lower()) for o in only):
            continue
        res = BoardResult(company=company, ats=ats, slug=slug)
        summary.boards.append(res)

        if ats not in cfg["sources"] and ats != "custom":
            res.status = "skipped"
            res.error = f"source {ats} disabled in targets.yaml scout.sources"
            log(f"[scout] {company}: {res.error}")
            continue
        if ats == "custom":
            res.status = "skipped"
            res.error = "custom scraper not implemented"
            log(f"[scout] {company}: custom scraper not implemented ({slug})")
            continue
        cls = ADAPTERS.get(ats)
        if cls is None:
            res.status = "error"
            res.error = f"unknown ats '{ats}'"
            log(f"[scout] {company}: {res.error}")
            continue

        try:
            postings = cls().fetch(board)
        except BoardNotFound:
            res.status = "bad_slug"
            res.error = "404 bad slug"
            log(f"[scout] {company} ({ats}/{slug}): 404 bad slug")
            continue
        except FetchError as e:
            res.status = "error"
            res.error = str(e)[:200]
            log(f"[scout] {company} ({ats}/{slug}): error {res.error}")
            continue
        except Exception as e:  # noqa: BLE001
            res.status = "error"
            res.error = f"{type(e).__name__}: {e}"[:200]
            log(f"[scout] {company} ({ats}/{slug}): error {res.error}")
            continue

        if ats == "simplify":  # drop what the Greenhouse/Ashby/Lever boards already found
            postings = enrich_simplify(drop_known(postings, st.load_history()), log=log,
                                       want=lambda p: p.job_id not in seen and pf.check(p)[0], pacer=pacer)
        res.fetched = len(postings)
        history = st.update_history(postings)
        full_history = st.load_history()
        new_ids: list[str] = []
        for p in postings:
            if p.job_id in seen:
                continue
            new_ids.append(p.job_id)
            ok, reason, cat = pf.check(p)
            if not ok:
                setattr(res, f"filtered_{reason}", getattr(res, f"filtered_{reason}") + 1)
                continue
            if cfg["filters"]["ghost"]:
                ghost = apply_levels(check_ghost(p, history.get(history_key(p.company, p.title, p.location)),
                                                 signals, s, company_history=full_history), s)
                if verdict(ghost) in ("skip", "block"):
                    res.filtered_ghost += 1
                    continue
            p.raw["prefilter_category"] = cat
            p.raw["prescore"] = prescore_for(s, p.model_dump())  # REQ-133: keyword pre-score, no Claude call
            st.save_posting(p)
            st.append_log(p.job_id, f"found via {ats}/{slug}; prefilter category={cat}", component="scout")
            res.stored += 1
            res.stored_ids.append(p.job_id)
        res.new = len(new_ids)
        seen.update(new_ids)
        st.save_seen(seen)
        log(
            f"[scout] {company:<22} {ats:<10} fetched={res.fetched:<4} new={res.new:<4} stored={res.stored:<3} "
            f"(title-{res.filtered_title} loc-{res.filtered_location} block-{res.filtered_blocklist} senior-{res.filtered_seniority} flagged-{res.filtered_flagged} ghost-{res.filtered_ghost} mode-{res.filtered_work_mode} old-{res.filtered_age})"
        )

    workday = None  # stored Workday jobs a 429 left without a description: a few more each run, oldest first
    if not only and "simplify" in cfg["sources"]:
        workday = retry_workday(st, pacer, limit=int(wd.get("retry_per_run", 20)), too_old=pf.too_old, log=log,
                                prescore=lambda d: prescore_for(s, d))
        log(f"[scout] workday: {workday['pct_no_description']}% of {workday['workday_jobs']} without description; "
            f"filled {workday['filled']}/{workday['retried']}, 429s {workday['rate_limited']}")

    # The funnel `careeros view` shows (Search tab): what each filter removed from this run's new postings.
    t, at = summary.totals, datetime.now(timezone.utc).isoformat(timespec="seconds")
    write_text(st.seen_file.with_name("scout_last.json"), json.dumps({
        "at": at, "fetched": t["fetched"], "new": t["new"],
        "stored": t["stored"], "filtered": {k[len("filtered_"):]: v for k, v in t.items() if k.startswith("filtered_")}, "workday": workday}))
    scout_health.record(s, summary, at=at)  # per-board outcomes for the telemetry digest (gap 11)
    return summary


__all__ = ["run_scout", "Prefilter", "ScoutSummary", "BoardResult", "ADAPTERS", "scout_config", "SCOUT_FILTERS"]


def sync_to_tracker(settings: Settings, store: Store, summary: ScoutSummary) -> dict[str, int]:
    """Upsert every posting this scout stored into the tracker (`careeros scout --sync`, scheduled scouts)."""
    from datetime import datetime

    from careeros.models import TrackerRow
    from careeros.tracker import Tracker

    rows = []
    for b in summary.boards:
        for jid in b.stored_ids:
            p = store.load_posting(jid)
            if p:
                rows.append(TrackerRow.from_posting(p, folder=str(store.job_dir(jid))))
    if not rows:
        return {}
    tr = Tracker(settings=settings)
    counts = tr.upsert_jobs(rows)
    tr.set_config("last_scout", datetime.now().strftime("%Y-%m-%d %H:%M"))
    return counts
