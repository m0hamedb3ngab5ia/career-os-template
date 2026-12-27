"""`careeros apply submit`: the user's explicit per-job Submit, recorded on the ApplySession, then exactly one click
on the tab `apply fill` staged. Every gate runs first (`preflight`); nothing here retries or clicks twice."""
from __future__ import annotations

import json
import re
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterator

from careeros.apply import browser
from careeros.apply.gh_fill import IFRAME
from careeros.apply.session import ApplySession, bot_text_type
from careeros.models import STATUSES
from careeros.store import Store

SUPPORTED_ATS = ("greenhouse", "ashby")  # the ATSs `apply fill` stages
WAIT_S = 20  # seconds to wait for a confirmation (apply-job's "Success detection" window)
CAPTCHA = 'iframe[title*="challenge" i]'  # reCAPTCHA / hCaptcha challenge frame, only shown when it asks
SUBMIT_BUTTON = re.compile(r"^\s*submit( (your|my))?( application)?\s*$", re.I)
# only ever the privacy-preserving choice: never "Accept", and no bare "Decline" (a form may use it)
DECLINE_COOKIES = re.compile(r"^\s*((use )?necessary( cookies)? only|(reject|decline) (all|non-essential|optional)"
                             r"( cookies)?)\s*$", re.I)
CONFIRM = re.compile(r"thank(s| you)( so much)? for (applying|your application|submitting)|"
                     r"application (has been |was )?(successfully )?(submitted|received)|"
                     r"we('ve| have) received your application", re.I)
VERIFY = re.compile(r"security code|verification code|code (was )?sent to your e-?mail", re.I)
_DONE = set(STATUSES[STATUSES.index("applied"):])  # applied or later


class Refused(Exception):
    """A gate failed before any click; `code` is the CLI exit code."""

    def __init__(self, reason: str, code: int = 2):
        super().__init__(reason)
        self.reason, self.code = reason, code


def _volume_gates(store: Store, job_id: str) -> None:
    """Today's apply cap and the per-company gate: the same two checks apply-job runs before a click."""
    from careeros.company_policy import Policy, gate, load_records
    from careeros.runs.policy import cap_status

    records = load_records(store.settings)
    cap = cap_status(store.settings.targets, records, date.today())
    if cap["reached"]:
        raise Refused(f"daily cap reached ({cap['applied']}/{cap['cap']} applications today); submit tomorrow or raise "
                      "volume.max_applications_per_day in targets.yaml")
    g = gate(job_id, records=records, policy=Policy.from_settings(store.settings))
    if not g["allowed"]:
        raise Refused(f"company gate: {g['reason']} ({g['detail']})")


def _gates_now(store: Store, job_id: str) -> None:
    """QA re-run on the files as they are, then today's cap and the company gate. Raises Refused."""
    from careeros.qa import run_deterministic  # the saved verdict is only as good as the files are unchanged since

    now = run_deterministic(store.job_dir(job_id), store.settings.root, form_only=True)
    if now.get("pass") is not True:
        raise Refused(f"qa fails now, whatever qa.json says: {'; '.join(now.get('fail_reasons') or [])[:300]}; "
                      "run qa-review again")
    _volume_gates(store, job_id)


def recheck(job_dir: str | Path) -> None:
    """`_gates_now` for a job dir: ApplySession.mark_submit_clicked calls it, so no path can click without it."""
    from careeros.config import Settings
    from careeros.qa import find_root

    jd = Path(job_dir).resolve()
    s = Settings.load()  # the active root, whose tracker has today's count; jobs_dir may sit in another folder with a config/
    if s.paths["jobs_dir"].resolve() != jd.parent:
        s = Settings.load(find_root(jd))
    _gates_now(Store(s, jobs_dir=jd.parent), jd.name)


def preflight(store: Store, job_id: str, approved: str, cdp: str, get: Callable[[str], Any] | None = None,
              override: str | None = None) -> dict[str, Any]:
    """Every check before a click, in order; returns the staged tab record (application.json) or raises Refused.
    `override` = the tracker's Override column (A/B/C replace score.json's tier, as in apply-job)."""
    jd = store.job_dir(job_id)
    if not (approved or "").strip():
        raise Refused("--approved is empty: pass the user's verbatim words")
    status = store.get_status(job_id)
    if ApplySession.already_submitted(jd) or status in _DONE:
        raise Refused(f"already submitted (status {status}, or submit clicked in an earlier session); "
                      "check the ATS by hand")
    qa = store._read(job_id, "qa.json") or {}
    if not (qa.get("pass") is True and (qa.get("deterministic") or {}).get("pass") is True):
        raise Refused("qa not passed (qa.json pass and deterministic.pass must be true); never bypass qa-review")
    _gates_now(store, job_id)
    tier = override if str(override or "").upper() in ("A", "B", "C") else (store._read(job_id, "score.json") or {}).get("tier")
    verdict = (store._read(job_id, "safety.json") or {}).get("verdict")
    if verdict in ("block", "skip"):
        raise Refused(f"safety verdict {verdict}; see safety.json", 3 if verdict == "block" else 4)
    if not verdict:
        raise Refused(f"no safety verdict; run `careeros safety check {job_id}` first")
    ats = str(getattr(store.load_posting(job_id), "ats", "") or "").lower()
    if ats not in SUPPORTED_ATS:
        raise Refused(f"ats {ats or '?'} is not supported by apply submit ({', '.join(SUPPORTED_ATS)}); "
                      "submit in the open tab")
    try:
        fs = json.loads((jd / "fill_summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Refused(f"no fill_summary.json; run `careeros apply fill {job_id}` first") from None
    left = [str(f.get("label") if isinstance(f, dict) else f) for f in (fs.get("failed") or []) + (fs.get("empty_required") or [])]
    if left:
        raise Refused(f"fill left fields unfilled (fill_summary.json): {', '.join(left)[:200]}; fix them in the open tab "
                      "and submit there")
    rec = browser.record(jd)
    if not rec or browser.status(jd, cdp, get)["tab"] != "open":
        raise Refused(f"not staged: no live apply-browser tab; run `careeros apply fill {job_id}` first")
    return rec


@contextmanager
def staged_page(cdp: str, tab_id: str) -> Iterator[Any]:
    """The Playwright page for the staged tab (CDP target id `tab_id`), or None when it is gone. Only connects:
    leaving the block disconnects, the browser and tab stay open."""
    from careeros.apply.gh_fill import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp(cdp)
        for ctx in b.contexts:
            for pg in ctx.pages:
                try:
                    tid = ctx.new_cdp_session(pg).send("Target.getTargetInfo")["targetInfo"]["targetId"]
                except Exception:  # noqa: BLE001 - a closing tab: not ours
                    continue
                if tid == tab_id:
                    yield pg
                    return
        yield None


def _root(page: Any) -> Any:
    """The form: a company careers page embeds the Greenhouse form in an iframe (as in gh_fill.fill)."""
    return page.frame_locator(IFRAME).first if page.locator(IFRAME).count() else page


def _text(page: Any, root: Any) -> str:
    out = []
    for r in (page,) if root is page else (page, root):
        try:
            out.append(r.locator("body").inner_text(timeout=2000))
        except Exception:  # noqa: BLE001 - mid-navigation: read again next poll
            pass
    return "\n".join(out)


def _captcha(page: Any, root: Any) -> bool:
    for r in (page,) if root is page else (page, root):
        loc = r.locator(CAPTCHA)
        try:
            if any(loc.nth(i).is_visible() for i in range(loc.count())):
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def classify(url: str, text: str, captcha: bool) -> str | None:
    """bot | verification | confirmed | None (no signal yet). A bot rejection wins over any confirmation wording;
    an emailed security code page is a human hand-off."""
    if captcha or bot_text_type(text):
        return "bot"
    if VERIFY.search(text or ""):
        return "verification"
    if browser.is_confirmation(url) or CONFIRM.search(text or ""):
        return "confirmed"
    return None


def _clear_banner(page: Any, btn: Any) -> None:
    """A cookie banner can sit over Submit and swallow the click: decline it, then prove (trial click, nothing
    dispatched) that the button is reachable. Raises Refused while nothing is marked, so a retry stays possible."""
    try:
        decline = page.get_by_role("button", name=DECLINE_COOKIES)
        if decline.count():
            decline.first.click(timeout=3000)
    except Exception:  # noqa: BLE001 - the trial click below decides
        pass
    try:
        btn.first.click(trial=True, timeout=5000)
    except Exception as e:  # noqa: BLE001
        raise Refused(f"the submit button is covered or disabled ({type(e).__name__}); nothing was clicked, "
                      "fix the open tab and run again") from None


def click_once(session: ApplySession, job_dir: Any, page: Any, *, wait_s: float | None = None,
               sleep: Callable[[float], None] = time.sleep) -> tuple[str, str]:
    """Find the one submit button, clear anything covering it, persist `submit_clicked` (mark_submit_clicked enforces approval, never-twice and
    the complete check), click once, then wait for a signal. Returns (bot | verification | confirmed | other, page text).
    Raises Refused before marking when the form has no single reachable submit button."""
    root = _root(page)
    btn = root.get_by_role("button", name=SUBMIT_BUTTON)
    if btn.count() != 1:
        raise Refused(f"found {btn.count()} submit buttons on the staged form, need exactly 1; submit in the open tab")
    _clear_banner(page, btn)
    session.mark_submit_clicked(job_dir)
    try:
        btn.first.click()
    except Exception as e:  # noqa: BLE001 - it may still have gone through: read the page, never click again
        session.step("submit_click_error", ok=False, note=type(e).__name__)
    end = time.monotonic() + (WAIT_S if wait_s is None else wait_s)
    while True:
        text = _text(page, root)
        kind = classify(str(page.url), text, _captcha(page, root))
        if kind or time.monotonic() >= end:
            return kind or "other", text
        sleep(1)


def excerpt(text: str, n: int = 300) -> str:
    one = " ".join((text or "").split())
    return one if len(one) <= n else one[: n - 1] + "…"


def auto_verdict(store: Store, settings: Any, job_id: str, tier: str | None) -> tuple[bool, str]:
    """May `apply submit --auto` click without the user's words (user 2026-12-12; Tier A too since 2026-12-14:
    tiers with `auto_submit: true` go on their own once QA passes; AI-written answers still wait)? (ok, reason). preflight still runs every other gate."""
    if not ((settings.targets.get("tiers") or {}).get(str(tier or "").upper()) or {}).get("auto_submit"):
        return False, f"tier {tier or '?'} has auto_submit off (targets.yaml tiers); needs the user's yes"
    from careeros.runs.policy import AutoSubmitPolicy, _matches
    from careeros.runs.runner import tracker_override

    _, manual_why = tracker_override(settings, job_id)
    if manual_why:
        return False, manual_why
    score = store._read(job_id, "score.json") or {}
    p = store.load_posting(job_id)
    job = {"tier": tier, "fit": score.get("fit"), "category": score.get("category"),
           "dream": settings.is_dream(str(p.company or ""))}
    for rule in AutoSubmitPolicy.from_config(settings.pipeline.get("runs") or {}).manual:
        if _matches(rule, job):
            return False, f"runs.auto_submit.manual rule {rule} keeps this job manual; needs the user's yes"
    safety = store._read(job_id, "safety.json") or {}
    if safety.get("auto_submit_allowed") is not True:
        return False, "safety.json auto_submit_allowed is not true (paused, ATS or domain); needs the user's yes"
    answers = store._read(job_id, "answers.json") or []
    review = [str(a.get("question", ""))[:60] for a in answers if isinstance(a, dict) and a.get("needs_review")]
    if review:
        return False, f"answers need the user's review: {'; '.join(review)}"
    return True, f"auto-submit: tier {str(tier).upper()}, QA and safety pass"


def tidy(store: Store, cdp: str, set_status: Callable[[str, str, str], None],
         get: Callable[[str], Any] | None = None, settings: Any = None) -> dict[str, list[str]]:
    """After applying: confirm a clicked job whose live tab now shows the confirmation page (late redirect), close
    apply-browser tabs of finished jobs (applied or later, skipped), and list jobs where Submit was clicked but no
    confirmation was ever seen (the inbox check settles those). Never clicks anything."""
    out: dict[str, list[str]] = {"confirmed": [], "closed": [], "unconfirmed": []}
    dirs = {f.parent for pat in ("*/apply_session.json", "*/application.json") for f in store.jobs_dir.glob(pat)}
    for jd in sorted(dirs):
        jid = jd.name
        status = store.get_status(jid)
        clicked = ApplySession.already_submitted(jd)
        tab = browser.status(jd, cdp, get) if browser.record(jd) else {"tab": "none", "submitted": False}
        if clicked and status not in _DONE and tab.get("submitted"):
            sess = ApplySession.load(jd)
            if sess is not None:  # session, telemetry and snapshot agree with the status
                sess.finish("submitted", reason="late confirmation (apply tidy)",
                            confirmation_text="confirmation page seen in the apply tab")
                sess.save(jd)
            set_status(jid, "applied", "confirmation page seen in the apply tab (apply tidy)")
            if settings is not None:
                _close_review_items(settings, jid)
            out["confirmed"].append(jid)
            status = "applied"
        if tab["tab"] == "open" and (status in _DONE or status == "skipped"):
            if browser.close(jd, cdp, get):
                out["closed"].append(jid)
        elif clicked and status == "needs_review":
            out["unconfirmed"].append(jid)
    return out


def _close_review_items(settings: Any, job_id: str) -> None:
    """Close the job's open `review` Action Items (the "check whether it went through" one) once it is confirmed."""
    from careeros.tracker import Tracker

    tr = Tracker(settings=settings)
    for a in tr.list_action_items():
        if str(a.get("JobID") or "") == job_id and str(a.get("Type") or "") == "review":
            tr.mark_action_done(str(a["ID"]), note="confirmed (apply tidy)")
