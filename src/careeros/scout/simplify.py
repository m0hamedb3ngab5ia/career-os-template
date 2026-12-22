"""SimplifyJobs New-Grad-Positions listings: one public JSON file, many employers (an aggregator, like Handshake).

Board (companies.yaml):
  - {company: SimplifyJobs, ats: simplify, slug: simplify, window_days: 14, categories: [Software, AI/ML/Data]}

`url`        override the listings.json URL (default below, the repo's `dev` branch)
`window_days` keep listings posted within this many days (default 14)
`categories`  keep only these Simplify categories (default: all; the scout title filter does the rest)

A listing whose apply URL is a Greenhouse/Ashby/Lever job is stored with that ats and board slug, so the existing
apply adapters work; anything else is stored as ats "other" (apply by hand). Listings carry no description:
enrich() fetches it per job from the ATS API (a failed fetch drops the listing). ats "other" on Workday gets its
description from Workday's public job JSON; any other (or a failed fetch) is stored with
raw.needs_description=true and the score run skips it.
Workday rate-limits per IP (429), so its fetches go through one WorkdayPacer per scout run: one request every
`interval` seconds, none after a 429 until its Retry-After (or `cooldown`) has passed, kept in data/workday_pace.json.
retry_workday() then fetches stored Workday jobs still marked needs_description, oldest first, a few per run, so a
429 delays a job instead of leaving it unscored for good (TODO.md gap 13).
All listing text is untrusted data: nothing here interprets it, and Store.save_posting runs the injection scan.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from careeros.config import normalize_company
from careeros.models import Posting
from careeros.safety.ghost import history_key
from careeros.scout.base import Adapter, RateLimited, get_json, html_to_text

LISTINGS_URL = ("https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/.github/scripts/listings.json")
WINDOW_DAYS = 14

_GH_HOSTS = ("boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io")
_ASHBY_HOST = "jobs.ashbyhq.com"
_LEVER_HOSTS = ("jobs.lever.co", "jobs.eu.lever.co")


def family_of(url: str) -> tuple[str, str, str, str]:
    """(ats, board slug, job id, clean url) for a Greenhouse/Ashby/Lever job URL; ("other", "", "", url) otherwise."""
    other = ("other", "", "", url or "")
    try:
        u = urlsplit(url or "")
    except ValueError:
        return other
    host, parts = (u.hostname or "").lower(), [x for x in u.path.split("/") if x]
    if u.scheme not in ("http", "https"):
        return other
    if host in _GH_HOSTS:
        if len(parts) >= 3 and parts[1] == "jobs" and parts[2].isdigit():
            return "greenhouse", parts[0], parts[2], f"https://{host}/{parts[0]}/jobs/{parts[2]}"
        q = parse_qs(u.query)
        if parts[:2] == ["embed", "job_app"] and q.get("for") and (q.get("token") or [""])[0].isdigit():
            return "greenhouse", q["for"][0], q["token"][0], f"https://job-boards.greenhouse.io/{q['for'][0]}/jobs/{q['token'][0]}"
    elif host == _ASHBY_HOST and len(parts) >= 2 and re.fullmatch(r"[0-9a-f-]{36}", parts[1], re.I):
        return "ashby", parts[0], parts[1], f"https://{host}/{parts[0]}/{parts[1]}"
    elif host in _LEVER_HOSTS and len(parts) >= 2 and re.fullmatch(r"[0-9a-f-]{36}", parts[1], re.I):
        return "lever", parts[0], parts[1], f"https://{host}/{parts[0]}/{parts[1]}"
    return other


def _iso(epoch: Any) -> str | None:
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class SimplifyAdapter(Adapter):
    ats = "simplify"

    def fetch(self, board: dict[str, Any]) -> list[Posting]:
        return self.parse(get_json(board.get("url") or LISTINGS_URL), board)

    def parse(self, data: Any, board: dict[str, Any]) -> list[Posting]:
        window = int(board.get("window_days") or WINDOW_DAYS)
        cats = {str(c).lower() for c in board.get("categories") or []}
        cutoff = datetime.now(timezone.utc).timestamp() - window * 86400
        out: list[Posting] = []
        seen: set[str] = set()
        for j in data if isinstance(data, list) else []:
            if not isinstance(j, dict) or not j.get("active") or not j.get("is_visible"):
                continue
            sid = str(j.get("id") or "")
            title, company = str(j.get("title") or "").strip(), str(j.get("company_name") or "").strip()
            posted = j.get("date_posted")
            if not (sid and title and company) or sid in seen or not isinstance(posted, (int, float)) or posted < cutoff:
                continue
            if cats and str(j.get("category") or "").lower() not in cats:
                continue
            seen.add(sid)
            fam, slug, jid, url = family_of(str(j.get("url") or ""))
            locs = [str(x).strip() for x in j.get("locations") or [] if str(x).strip()]
            location = "; ".join(locs)
            out.append(Posting(
                company=company, title=title, location=location,
                remote=any("remote" in x.lower() for x in locs) or None,
                url=url, apply_url=url, ats=fam, ats_job_id=jid or sid,
                posted_at=_iso(posted), first_published=_iso(posted), last_updated=_iso(j.get("date_updated")),
                source_slug=slug or board.get("slug") or "simplify",
                raw={"simplify_id": sid, "category": j.get("category"), "sponsorship": j.get("sponsorship"),
                     "degrees": j.get("degrees") or [], "source_url": j.get("url"), "via": "simplify",
                     **({} if fam != "other" else {"needs_description": True})},
            ))
        return out


# <tenant>.wdN.myworkdayjobs.com/[locale/]<site>/job/... and wdN.myworkdaysite.com/[locale/]recruiting/<tenant>/<site>/job/...
_WORKDAY = re.compile(r"https://(?:(?P<t1>[\w-]+)\.(?P<h1>wd\d+\.myworkdayjobs\.com)|(?P<h2>wd\d+\.myworkdaysite\.com))"
                      r"/(?:[a-z]{2}-[a-z]{2}/)?(?:recruiting/(?P<t2>[\w-]+)/)?(?P<site>[\w-]+)/(?P<job>job/[^?#]+)", re.I)


def _workday_html(url: str) -> str:
    """Description from Workday's public job JSON (the one its own careers page reads); "" if not a Workday job URL."""
    m = _WORKDAY.match(url or "")
    tenant = m and (m["t1"] or m["t2"])
    if not tenant:
        return ""
    host = f"{m['t1']}.{m['h1']}" if m["t1"] else m["h2"]
    j = get_json(f"https://{host}/wday/cxs/{tenant}/{m['site']}/{m['job'].removesuffix('/apply')}", retries=0)
    return str(((j or {}).get("jobPostingInfo") or {}).get("jobDescription") or "")


class WorkdayPacer:
    """Paces Workday fetches: one every `interval` s; after a 429 none until `not_before` (stored in `state_file`,
    so the next scout run honours it too). Counts this run's 429s for telemetry."""

    def __init__(self, state_file: Path | None, interval: float = 6, cooldown: float = 1800,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep):
        self.state_file, self.interval, self.cooldown, self.clock, self.sleep = state_file, interval, cooldown, clock, sleep
        self.rate_limited, self._last = 0, None
        try:
            self.not_before = float(json.loads(state_file.read_text(encoding="utf-8"))["not_before"]) if state_file else 0.0
        except (OSError, ValueError, KeyError, TypeError):
            self.not_before = 0.0

    def blocked(self) -> bool:
        return self.clock() < self.not_before

    def html(self, url: str) -> str:
        """_workday_html(url), paced. Raises RateLimited when blocked or on a 429 (then records not_before)."""
        if self.blocked():
            raise RateLimited(url, self.not_before - self.clock())
        if self._last is not None and (wait := self._last + self.interval - self.clock()) > 0:
            self.sleep(wait)
        self._last = self.clock()
        try:
            return _workday_html(url)
        except RateLimited as e:
            self.rate_limited += 1
            self.not_before = self.clock() + (e.retry_after if e.retry_after is not None else self.cooldown)
            if self.state_file:
                self.state_file.write_text(json.dumps({"not_before": self.not_before}), encoding="utf-8")
            raise


def is_workday(url: str | None) -> bool:
    return bool(_WORKDAY.match(url or ""))


def _fill(p: Posting, desc: str) -> bool:
    """Put a Workday description (and the deadline it states) on p and clear needs_description; False if empty."""
    text = html_to_text(desc)
    if not text:
        return False
    p.description_html, p.description_text = desc, text
    p.raw.pop("needs_description", None)
    Adapter.with_close_date([p])  # a deadline stated in the text, as the native adapters store it
    return True


def retry_workday(store, pacer: WorkdayPacer, limit: int = 20, too_old: Callable[[Posting], bool] = lambda _p: False,
                  log=print, prescore: Callable[[dict[str, Any]], int] | None = None) -> dict[str, Any]:
    """Fetch the description of up to `limit` stored Workday jobs still marked needs_description, oldest posted first,
    through `pacer`; stop at the first 429. Skips jobs past the post-age limit (`too_old`) and jobs no longer
    `found`. Returns telemetry: Workday jobs stored, how many still have no description (and %), retried, filled,
    this run's 429s (enrich's included: same pacer) and the not-before time. `prescore` (match.prescore_for) redoes
    the quick match stored at scout time from the title alone, so scoring.min_prescore sees the description."""
    workday, todo = 0, []
    for jid in store.iter_job_ids():
        try:
            p = store.load_posting(jid)
        except Exception:  # noqa: BLE001 - a corrupt posting.json must not stop the scout run
            continue
        if not p or not is_workday(p.url):
            continue
        workday += 1
        if (p.raw or {}).get("needs_description"):
            todo.append(p)
    missing, retried, filled = len(todo), 0, 0
    todo.sort(key=lambda p: p.posted_at or p.first_published or p.fetched_at or "")
    for p in todo:
        if retried >= limit or pacer.blocked():
            break
        if too_old(p) or store.get_status(p.job_id) not in (None, "found"):
            continue
        retried += 1
        try:
            desc = pacer.html(p.url)
        except RateLimited:
            log(f"[scout] workday: 429 after {retried - 1} fetches; next try after "
                f"{datetime.fromtimestamp(pacer.not_before, tz=timezone.utc).isoformat(timespec='seconds')}")
            break
        except Exception as e:  # noqa: BLE001 - one dead posting must not stop the batch; it is retried next run
            log(f"[scout] workday: no description for {p.company}: {type(e).__name__}")
            continue
        if _fill(p, desc):
            if prescore:
                p.raw["prescore"] = prescore(p.model_dump())
            store.save_posting(p)  # runs the injection scan on the new text
            store.append_log(p.job_id, "description fetched from Workday (retry)", component="scout")
            filled += 1
            missing -= 1
    return {"workday_jobs": workday, "workday_no_description": missing,
            "pct_no_description": round(100 * missing / workday, 1) if workday else 0.0,
            "retried": retried, "filled": filled, "rate_limited": pacer.rate_limited,
            "not_before": datetime.fromtimestamp(pacer.not_before, tz=timezone.utc).isoformat(timespec="seconds")
            if pacer.blocked() else None}


def drop_known(postings: list[Posting], history: dict[str, dict[str, Any]]) -> list[Posting]:
    """Drop listings the other adapters already found (same ATS job id, or same company + title in any location)
    and repeats inside the batch. `history` is Store.load_history(), read before this batch is recorded."""
    ids = {str(i) for e in history.values() for i in e.get("ats_job_ids") or []}
    roles = {k.rsplit("|", 1)[0] for k in history}
    out: list[Posting] = []
    for p in postings:
        role = history_key(p.company, p.title).rsplit("|", 1)[0]
        if p.ats != "other" and p.ats_job_id in ids or role in roles:
            continue
        roles.add(role)
        out.append(p)
    return out


def enrich(postings: list[Posting], log=print, want=lambda _p: True, pacer: WorkdayPacer | None = None) -> list[Posting]:
    """Fill description (and close date, salary) for Greenhouse/Ashby/Lever listings from the ATS API, reusing the
    native adapters' parsers. A failed fetch drops the listing (it is retried next run) rather than storing an empty
    description score-job would refuse. ats "other" passes through; Workday ones
    get a description through `pacer` (after a 429, none for the rest of the run); the rest stay marked
    raw.needs_description, and retry_workday() comes back for the Workday ones."""
    from careeros.scout.ashby import API as ASHBY_API, AshbyAdapter
    from careeros.scout.greenhouse import API as GH_API, GreenhouseAdapter
    from careeros.scout.lever import API as LEVER_API, LeverAdapter

    pacer = pacer or WorkdayPacer(None, interval=0)
    ashby_boards: dict[str, dict[str, Posting] | None] = {}
    out: list[Posting] = []
    for p in postings:
        if p.ats == "other":
            try:
                # only for listings that will be stored: Workday answers 429 after a few hundred fetches
                desc = pacer.html(p.url) if want(p) and is_workday(p.url) and not pacer.blocked() else ""
            except Exception as e:  # noqa: BLE001 - keep the listing; it stays "needs_description" as other ATSs do
                log(f"[scout] simplify: no Workday description for {p.company}: {type(e).__name__}")
                desc = ""
            _fill(p, desc)
            out.append(p)
            continue
        board = {"company": p.company, "slug": p.source_slug}
        try:
            if p.ats == "greenhouse":
                j = get_json(f"{GH_API.format(slug=p.source_slug)}/{p.ats_job_id}", params={"content": "true"})
                full = GreenhouseAdapter().parse({"jobs": [j]}, board)[0]
            elif p.ats == "lever":
                j = get_json(f"{LEVER_API.format(slug=p.source_slug)}/{p.ats_job_id}", params={"mode": "json"})
                full = LeverAdapter().parse([j], board)[0]
            else:
                if p.source_slug not in ashby_boards:
                    data = get_json(ASHBY_API.format(slug=p.source_slug), params={"includeCompensation": "true"})
                    ashby_boards[p.source_slug] = {x.ats_job_id: x for x in AshbyAdapter().parse(data, board)}
                full = (ashby_boards[p.source_slug] or {})[p.ats_job_id]
        except Exception as e:  # noqa: BLE001 - one dead listing must not fail the board
            log(f"[scout] simplify: no description for {p.ats}/{p.source_slug}/{p.ats_job_id}, skipped: {type(e).__name__}")
            continue
        if not (full.description_text or "").strip():
            continue
        for f in ("description_html", "description_text", "closes_at", "departments", "salary_min", "salary_max", "salary_currency"):
            setattr(p, f, getattr(full, f))
        out.append(p)
    return out
