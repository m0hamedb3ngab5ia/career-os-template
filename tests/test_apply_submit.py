"""`careeros apply submit`: the user's explicit per-job Submit, recorded, then one click. Fake page/browser only."""
from __future__ import annotations

import json
from contextlib import contextmanager

import pytest

from careeros.apply import browser, submit
from careeros.apply.session import ApplySession
from careeros.models import Posting
from careeros.store import Store

pytestmark = pytest.mark.unit
JID = "abc123def456"
CDP = "http://127.0.0.1:9223"
WORDS = "yes submit Acme"
LIVE = [{"id": "T1", "type": "page", "url": "https://job-boards.example/acme/jobs/1"}]


@pytest.fixture(autouse=True)
def qa_now(monkeypatch):
    """What the QA re-run says; these jobs have no résumé files. test_reruns_the_real_qa uses the real one."""
    now = {"pass": True, "fail_reasons": []}
    monkeypatch.setattr("careeros.qa.run_deterministic", lambda jd, root=None, **kw: now)
    return now


def _staged(settings, *, tier="B", qa=True, det=True, verdict="pass", ats="greenhouse", status="needs_review",
            summary=None):
    store = Store(settings)
    store.save_posting(Posting(job_id=JID, company="Acme", title="SWE", ats=ats, url="https://job-boards.example/a"))
    jd = store.job_dir(JID)
    (jd / "score.json").write_text(json.dumps({"tier": tier, "category": "swe_backend", "fit": 80}))
    (jd / "qa.json").write_text(json.dumps({"pass": qa, "deterministic": {"pass": det}}))
    if verdict:
        (jd / "safety.json").write_text(json.dumps({"verdict": verdict}))
    store.set_status(JID, status, "staged")
    if summary is not False:  # what `apply fill` writes
        (jd / "fill_summary.json").write_text(json.dumps(summary or {"filled": 5, "failed": [], "skipped": [],
                                                                    "empty_required": []}))
    browser.save_record(jd, tab_id="T1", url=LIVE[0]["url"], cdp=CDP)
    return store, jd


def _pre(store, words=WORDS, tabs=LIVE, override=None):
    return submit.preflight(store, JID, words, CDP, get=lambda url: tabs, override=override)


# --- refusals (nothing clicked) --------------------------------------------------------------------------

def test_staged_job_passes_preflight(settings):
    store, _ = _staged(settings)
    assert _pre(store)["tab_id"] == "T1"


@pytest.mark.parametrize("words", ["", "   "])
def test_refuses_without_the_users_words(settings, words):
    store, _ = _staged(settings)
    with pytest.raises(submit.Refused, match="approved"):
        _pre(store, words)


def test_refuses_when_an_earlier_session_clicked(settings):
    store, jd = _staged(settings)
    ApplySession(job_id=JID, ats="greenhouse", submit_clicked=True).save(jd)
    with pytest.raises(submit.Refused, match="already"):
        _pre(store)


@pytest.mark.parametrize("status", ["applied", "interview", "rejected"])
def test_refuses_applied_or_later(settings, status):
    store, _ = _staged(settings, status=status)
    with pytest.raises(submit.Refused, match="already"):
        _pre(store)


@pytest.mark.parametrize("qa,det", [(False, True), (True, False)])
def test_refuses_failed_qa(settings, qa, det):
    store, _ = _staged(settings, qa=qa, det=det)
    with pytest.raises(submit.Refused, match="qa"):
        _pre(store)


def test_refuses_missing_qa(settings):
    store, jd = _staged(settings)
    (jd / "qa.json").unlink()
    with pytest.raises(submit.Refused, match="qa"):
        _pre(store)


def test_refuses_when_qa_fails_now_though_qa_json_passed(settings, qa_now):
    store, _ = _staged(settings)
    qa_now.update({"pass": False, "fail_reasons": ["number_audit: orphan numbers: 9"]})
    with pytest.raises(submit.Refused, match="qa fails now.*orphan numbers: 9"):
        _pre(store)


def test_reruns_the_real_qa(settings, monkeypatch):
    monkeypatch.undo()  # drop qa_now: this job has no résumé, so the real check must fail
    store, _ = _staged(settings)
    with pytest.raises(submit.Refused, match="qa fails now.*resume_present"):
        _pre(store)


def _applied_today(store, jid, company):
    store.save_posting(Posting(job_id=jid, company=company, title="SWE", ats="greenhouse", url=f"https://x.example/{jid}"))
    (store.job_dir(jid) / "score.json").write_text(json.dumps({"tier": "B", "category": "swe_backend", "fit": 80}))
    store.set_status(jid, "applied", "sent")


def test_refuses_at_the_daily_cap(settings):
    store, _ = _staged(settings)
    settings.targets["volume"].update(max_applications_per_day=1, season_multiplier={})
    assert _pre(store)["tab_id"] == "T1"
    _applied_today(store, "other1", "Globex")
    with pytest.raises(submit.Refused, match=r"daily cap reached \(1/1"):
        _pre(store)


def test_refuses_when_the_company_gate_blocks(settings):
    store, _ = _staged(settings)
    settings.targets["volume"].update(max_applications_per_day=50, season_multiplier={}, max_per_company_per_90_days=1)
    assert _pre(store)["tab_id"] == "T1"
    _applied_today(store, "other1", "Acme")
    with pytest.raises(submit.Refused, match="company gate: company_cap"):
        _pre(store)


def test_tier_a_passes_preflight_from_score_or_override(settings):
    """User decision 2026-12-10: Tier A is no submit block; the user's explicit yes + every other gate decide."""
    store, _ = _staged(settings, tier="A")
    assert _pre(store)["tab_id"] == "T1"
    store, _ = _staged(settings, tier="B")
    assert _pre(store, override="A")["tab_id"] == "T1"


@pytest.mark.parametrize("verdict,code", [("block", 3), ("skip", 4), (None, 2)])
def test_refuses_safety_block_skip_or_unchecked(settings, verdict, code):
    store, _ = _staged(settings, verdict=verdict)
    with pytest.raises(submit.Refused, match="safety") as e:
        _pre(store)
    assert e.value.code == code


def test_refuses_unsupported_ats(settings):
    store, _ = _staged(settings, ats="workday")
    with pytest.raises(submit.Refused, match="workday"):
        _pre(store)


@pytest.mark.parametrize("tabs", [None, [], [{"id": "OTHER", "type": "page", "url": "x"}]])
def test_refuses_when_no_live_staged_tab(settings, tabs):
    store, _ = _staged(settings)
    with pytest.raises(submit.Refused, match="staged"):
        _pre(store, tabs=tabs)


def test_refuses_never_filled(settings):
    store, jd = _staged(settings)
    (jd / "application.json").unlink()
    with pytest.raises(submit.Refused, match="staged"):
        _pre(store)


# --- approval on the session --------------------------------------------------------------------------

def test_approve_submit_records_the_words_and_allows_one_click(tmp_path):
    s = ApplySession.start(JID, "greenhouse", tier="B")
    assert not s.can_click_submit()
    s.approve_submit(f"  {WORDS} ")
    assert s.submit_approval == WORDS and s.auto_submit is False
    assert s.steps[-1]["action"] == "user_approval" and s.steps[-1]["note"] == WORDS
    s.mark_submit_clicked(tmp_path)
    assert not s.can_click_submit()
    with pytest.raises(RuntimeError, match="already"):
        s.mark_submit_clicked(tmp_path)


def test_approve_submit_refuses_empty_words_and_allows_tier_a():
    with pytest.raises(ValueError):
        ApplySession.start(JID, "greenhouse").approve_submit(" ")
    s = ApplySession.start(JID, "greenhouse", tier="a")
    s.approve_submit(WORDS)
    assert s.can_click_submit() and s.submit_approval == WORDS


def test_approval_still_blocked_by_failed_complete_check(tmp_path):
    s = ApplySession.start(JID, "greenhouse")
    s.approve_submit(WORDS)
    s.step("complete_check", ok=False, note="stored answer not filled: Gender")
    with pytest.raises(RuntimeError, match="Gender"):
        s.mark_submit_clicked(tmp_path)


def test_never_twice_across_a_reloaded_and_a_fresh_session(tmp_path):
    s = ApplySession.start(JID, "greenhouse")
    s.approve_submit(WORDS)
    s.mark_submit_clicked(tmp_path)
    again = ApplySession.load(tmp_path)
    again.approve_submit(WORDS)
    with pytest.raises(RuntimeError, match="already"):
        again.mark_submit_clicked(tmp_path)
    fresh = ApplySession.start(JID, "greenhouse")  # a second session must never reset the flag on disk
    fresh.save(tmp_path)
    assert ApplySession.already_submitted(tmp_path) and ApplySession.load(tmp_path).submit_clicked


def test_refuses_without_fill_summary(settings):
    store, _ = _staged(settings, summary=False)
    with pytest.raises(submit.Refused, match="fill_summary"):
        _pre(store)


@pytest.mark.parametrize("summ", [{"failed": [{"label": "Phone"}]}, {"empty_required": ["Visa status"]}])
def test_refuses_failed_or_empty_required_fields(settings, summ):
    store, _ = _staged(settings, summary={"filled": 3, "failed": [], "skipped": [], "empty_required": [], **summ})
    with pytest.raises(submit.Refused, match="Phone|Visa status"):
        _pre(store)


def test_security_code_page_is_a_human_handoff():
    assert submit.classify("https://x/1", "Enter the security code sent to your email", False) == "verification"
    assert submit.classify("https://x/1", "Verification code was sent to your email. Thank you for applying", False) == "verification"


# --- click + outcome with a fake page ------------------------------------------------------------------

class Loc:
    def __init__(self, page, kind, n=1):
        self.page, self.kind, self.n = page, kind, n

    def count(self):
        return self.n

    @property
    def first(self):
        return self

    def nth(self, i):
        return self

    def is_visible(self):
        return self.page.captcha

    def inner_text(self, timeout=None):
        return self.page.text

    def click(self, **kw):
        if self.kind == "decline":
            self.page.covered = False
            return
        if kw.get("trial"):
            if self.page.covered:
                raise TimeoutError("intercepts pointer events")
            return
        self.page.clicks += 1
        if self.page.on_click:
            self.page.on_click(self.page)


class Page:
    def __init__(self, url="https://job-boards.example/acme/jobs/1", text="Apply for SWE", buttons=1,
                 on_click=None):
        self.url, self.text, self.buttons, self.on_click = url, text, buttons, on_click
        self.captcha, self.clicks = False, 0
        self.covered, self.banner = False, False

    def locator(self, sel):
        if sel == submit.CAPTCHA:
            return Loc(self, "captcha", 1 if self.captcha else 0)
        if sel == "body":
            return Loc(self, "body")
        return Loc(self, "other", 0)  # no Greenhouse iframe: the form is the page

    def get_by_role(self, role, name=None):
        if name != submit.SUBMIT_BUTTON:
            return Loc(self, "decline", 1 if self.banner else 0)
        return Loc(self, "button", self.buttons)


def _click(page, tmp_path, s=None):
    s = s or ApplySession.start(JID, "greenhouse")
    s.approve_submit(WORDS)
    return s, submit.click_once(s, tmp_path, page, wait_s=0, sleep=lambda _: None)


def _then(url=None, text=None, captcha=False):
    def go(p):
        p.url, p.text, p.captcha = url or p.url, text or p.text, captcha
    return go


def test_confirmation_after_one_click(tmp_path):
    page = Page(on_click=_then(text="Thank you for applying to Acme!"))
    s, (kind, text) = _click(page, tmp_path)
    assert (kind, page.clicks) == ("confirmed", 1) and "Thank you" in text
    assert ApplySession.load(tmp_path).submit_clicked  # persisted before the click


def test_greenhouse_confirmation_url_counts(tmp_path):
    page = Page(on_click=_then(url="https://job-boards.example/acme/jobs/1/confirmation", text="Done"))
    assert _click(page, tmp_path)[1][0] == "confirmed"


def test_bot_text_is_a_bot_handoff(tmp_path):
    page = Page(on_click=_then(text="There was an error verifying your application."))
    assert _click(page, tmp_path)[1][0] == "bot" and page.clicks == 1


def test_visible_captcha_is_a_bot_handoff(tmp_path):
    page = Page(on_click=_then(captcha=True))
    assert _click(page, tmp_path)[1][0] == "bot" and page.clicks == 1


def test_anything_else_is_other_and_no_second_click(tmp_path):
    page = Page(on_click=_then(text="Please complete this required field"))
    assert _click(page, tmp_path)[1][0] == "other" and page.clicks == 1


def test_cookie_banner_is_declined_before_the_click(tmp_path):
    page = Page(on_click=_then(text="Thank you for applying to Acme!"))
    page.covered = page.banner = True
    assert _click(page, tmp_path)[1][0] == "confirmed" and page.clicks == 1


def test_covered_submit_button_refuses_before_marking(tmp_path):
    page = Page()
    page.covered = True  # an overlay with no decline button
    with pytest.raises(submit.Refused, match="covered"):
        _click(page, tmp_path)
    assert page.clicks == 0 and not ApplySession.already_submitted(tmp_path)


@pytest.mark.parametrize("label,ok", [("Necessary Only", True), ("Reject all", True), ("Accept All", False),
                                      ("Decline", False)])
def test_only_declining_banner_buttons_are_clicked(label, ok):
    assert bool(submit.DECLINE_COOKIES.match(label)) is ok


@pytest.mark.parametrize("n", [0, 2])
def test_no_single_submit_button_refuses_before_marking(tmp_path, n):
    page = Page(buttons=n)
    with pytest.raises(submit.Refused, match="submit button"):
        _click(page, tmp_path)
    assert page.clicks == 0 and not ApplySession.already_submitted(tmp_path)


def test_click_once_refuses_without_approval(tmp_path):
    page = Page()
    with pytest.raises(RuntimeError, match="auto_submit is off"):
        submit.click_once(ApplySession.start(JID, "greenhouse"), tmp_path, page, wait_s=0, sleep=lambda _: None)
    assert page.clicks == 0


# --- the CLI end to end (fake browser) ------------------------------------------------------------------

@pytest.fixture
def cli_env(settings, monkeypatch):
    from careeros import cli
    from careeros.tracker import Tracker

    Tracker(settings=settings).init()
    monkeypatch.setattr(cli, "_settings", lambda a: settings)
    monkeypatch.setattr(browser, "_get", lambda url: LIVE)
    pages: list[Page] = []

    @contextmanager
    def staged_page(cdp, tab_id):
        yield pages[0] if pages else None

    monkeypatch.setattr(submit, "staged_page", staged_page)
    monkeypatch.setattr(submit, "WAIT_S", 0)
    return cli, pages


def _run(cli, *extra):
    return cli.main(["apply", "submit", JID, "--approved", WORDS, *extra])


def test_cli_confirmed_sets_applied_with_the_words_and_freezes(settings, cli_env):
    cli, pages = cli_env
    store, jd = _staged(settings)
    pages.append(Page(on_click=_then(text="Thank you for applying")))
    assert _run(cli) == 0
    st = json.loads((jd / "status.json").read_text())
    assert st["status"] == "applied" and st["history"][-1]["note"] == f"approved: {WORDS}"
    sess = json.loads((jd / "apply_session.json").read_text())
    assert sess["outcome"] == "submitted" and sess["submit_clicked"] and sess["submit_approval"] == WORDS
    assert "Thank you" in sess["confirmation_text"]
    assert [x["action"] for x in sess["steps"]].count("submit_click") == 1
    assert (jd / "submitted").is_dir()
    assert _run(cli) == 2 and pages[0].clicks == 1  # never twice


def test_cli_bot_detection_hands_off(settings, cli_env):
    cli, pages = cli_env
    store, jd = _staged(settings)
    pages.append(Page(on_click=_then(text="Are you a robot?")))
    assert _run(cli) == 1
    sess = json.loads((jd / "apply_session.json").read_text())
    assert sess["outcome"] == "blocked" and sess["reason"].startswith("bot_detection:")
    assert store.get_status(JID) == "needs_review"


def test_cli_unconfirmed_is_needs_review_with_excerpt(settings, cli_env):
    cli, pages = cli_env
    store, jd = _staged(settings)
    pages.append(Page(on_click=_then(text="Something odd happened")))
    assert _run(cli) == 1
    sess = json.loads((jd / "apply_session.json").read_text())
    assert sess["outcome"] == "needs_review" and "Something odd" in sess["reason"]
    assert store.get_status(JID) == "needs_review" and pages[0].clicks == 1


def test_cli_refusal_clicks_nothing(settings, cli_env):
    cli, pages = cli_env
    _staged(settings, qa=False)
    pages.append(Page())
    assert _run(cli) == 2 and pages[0].clicks == 0


def test_cli_tab_gone_between_check_and_click(settings, cli_env):
    cli, pages = cli_env
    _staged(settings)
    assert _run(cli) == 2


def test_cli_security_code_is_a_human_handoff(settings, cli_env):
    cli, pages = cli_env
    store, jd = _staged(settings)
    pages.append(Page(on_click=_then(text="Enter the security code sent to your email")))
    assert _run(cli) == 1 and pages[0].clicks == 1
    sess = json.loads((jd / "apply_session.json").read_text())
    assert sess["outcome"] == "blocked" and sess["reason"] == "verification_code"
    assert store.get_status(JID) == "needs_review"
    from careeros.tracker import Tracker
    assert any("security code" in str(it).lower() for it in Tracker(settings=settings).list_action_items(open_only=True))


def test_cli_second_run_while_lock_held_clicks_nothing(settings, cli_env):
    from careeros.runs import locks
    from careeros.runs.store import RunStore

    cli, pages = cli_env
    _staged(settings)
    pages.append(Page(on_click=_then(text="Thank you for applying")))
    path = RunStore(settings).job_lock_path(JID)
    lk = locks.acquire(path, owner="other", ttl_seconds=600)
    assert _run(cli) == 2 and pages[0].clicks == 0
    locks.release(path, lk.token)
    assert _run(cli) == 0 and not path.exists()  # lock released after the run


def test_cli_submits_tier_a_on_approval(settings, cli_env):
    cli, pages = cli_env
    _staged(settings, tier="A")
    pages.append(Page(on_click=_then(text="Thank you for applying")))
    assert _run(cli) == 0 and pages[0].clicks == 1


def test_cli_override_b_lets_score_a_through(settings, cli_env, monkeypatch):
    from careeros.tracker import Tracker

    cli, pages = cli_env
    _staged(settings, tier="A")
    pages.append(Page(on_click=_then(text="Thank you for applying")))
    monkeypatch.setattr(Tracker, "read_overrides", lambda self: {JID: "B"})
    assert _run(cli) == 0 and pages[0].clicks == 1


# --- confirm, close the tab, auto-submit, tidy (user 2026-12-12) -----------------------------------------

@pytest.fixture
def calls(monkeypatch):
    seen: list[str] = []

    def get(url):
        seen.append(url)
        return LIVE
    monkeypatch.setattr(browser, "_get", get)
    return seen


def test_cli_confirmed_closes_the_tab(settings, cli_env, calls):
    cli, pages = cli_env
    _staged(settings)
    pages.append(Page(on_click=_then(text="Thank you for applying")))
    assert _run(cli) == 0
    assert f"{CDP}/json/close/T1" in calls


def test_cli_unconfirmed_keeps_the_tab(settings, cli_env, calls):
    cli, pages = cli_env
    _staged(settings)
    pages.append(Page(on_click=_then(text="Something odd happened")))
    assert _run(cli) == 1
    assert not any("/json/close/" in c for c in calls)


def _auto_ok(settings, jd, tier="B"):
    settings.targets.setdefault("tiers", {}).setdefault(tier, {})["auto_submit"] = True
    (jd / "safety.json").write_text(json.dumps({"verdict": "pass", "auto_submit_allowed": True}))


def test_cli_auto_submits_tier_b_when_every_gate_passes(settings, cli_env):
    cli, pages = cli_env
    store, jd = _staged(settings)
    _auto_ok(settings, jd)
    pages.append(Page(on_click=_then(text="Thank you for applying")))
    assert cli.main(["apply", "submit", JID, "--auto"]) == 0
    sess = json.loads((jd / "apply_session.json").read_text())
    assert sess["auto_submit"] and not sess.get("submit_approval") and pages[0].clicks == 1
    assert store.get_status(JID) == "applied"


@pytest.mark.parametrize("why", ["tier_a", "paused", "essay", "tier_off", "manual_rule"])
def test_cli_auto_refuses_without_clicking(settings, cli_env, why):
    cli, pages = cli_env
    store, jd = _staged(settings, tier="A" if why == "tier_a" else "B")
    _auto_ok(settings, jd, tier="B")
    if why == "paused":
        (jd / "safety.json").write_text(json.dumps({"verdict": "pass", "auto_submit_allowed": False}))
    if why == "essay":
        (jd / "answers.json").write_text(json.dumps([{"question": "Why us?", "answer": "x", "needs_review": True}]))
    if why == "tier_off":
        settings.targets["tiers"]["B"]["auto_submit"] = False
    if why == "manual_rule":  # runs.auto_submit.manual still holds for --auto
        (jd / "score.json").write_text(json.dumps({"tier": "B", "fit": 90}))
        settings.pipeline.setdefault("runs", {})["auto_submit"] = {"manual": ["fit_gte_85"]}
    pages.append(Page(on_click=_then(text="Thank you for applying")))
    assert cli.main(["apply", "submit", JID, "--auto"]) == 2
    assert pages[0].clicks == 0 and store.get_status(JID) == "needs_review"


def test_tidy_confirms_late_confirmation_closes_done_tabs_and_lists_unconfirmed(settings, monkeypatch):
    store, jd = _staged(settings)  # clicked, page now shows the Greenhouse confirmation
    s = ApplySession.start(JID, "greenhouse")
    s.approve_submit(WORDS)
    s.mark_submit_clicked(jd)
    tabs = [{"id": "T1", "type": "page", "url": LIVE[0]["url"] + "/confirmation"}]
    seen: list[str] = []
    monkeypatch.setattr(browser, "_get", lambda url: seen.append(url) or tabs)
    out = submit.tidy(store, CDP, set_status=lambda jid, st, note: store.set_status(jid, st, note))
    assert out["confirmed"] == [JID] and out["closed"] == [JID] and out["unconfirmed"] == []
    assert store.get_status(JID) == "applied" and f"{CDP}/json/close/T1" in seen


def test_tidy_lists_clicked_but_unconfirmed_and_keeps_its_tab(settings, monkeypatch):
    store, jd = _staged(settings)
    s = ApplySession.start(JID, "greenhouse")
    s.approve_submit(WORDS)
    s.mark_submit_clicked(jd)
    seen: list[str] = []
    monkeypatch.setattr(browser, "_get", lambda url: seen.append(url) or LIVE)
    out = submit.tidy(store, CDP, set_status=lambda *a: None)
    assert out["unconfirmed"] == [JID] and out["closed"] == []
    assert not any("/json/close/" in c for c in seen)


def test_tidy_closes_tabs_of_skipped_jobs(settings, monkeypatch):
    store, jd = _staged(settings, status="skipped")
    seen: list[str] = []
    monkeypatch.setattr(browser, "_get", lambda url: seen.append(url) or LIVE)
    assert submit.tidy(store, CDP, set_status=lambda *a: None)["closed"] == [JID]


def test_tidy_visits_a_job_once_when_both_files_exist(settings, monkeypatch):
    store, jd = _staged(settings, status="needs_review")
    s = ApplySession.start(JID, "greenhouse")
    s.approve_submit(WORDS)
    s.mark_submit_clicked(jd)  # apply_session.json + application.json both present
    seen: list[str] = []
    monkeypatch.setattr(browser, "_get", lambda url: seen.append(url) or LIVE)
    assert submit.tidy(store, CDP, set_status=lambda *a: None)["unconfirmed"] == [JID]
    assert len(seen) == 1


@pytest.mark.parametrize("override", ["manual", "skip"])
def test_cli_auto_refuses_tracker_override_manual_or_skip(settings, cli_env, monkeypatch, override):
    from careeros.tracker import Tracker
    cli, pages = cli_env
    store, jd = _staged(settings)
    _auto_ok(settings, jd)
    monkeypatch.setattr(Tracker, "read_overrides", lambda self: {JID: override})
    pages.append(Page(on_click=_then(text="Thank you for applying")))
    assert cli.main(["apply", "submit", JID, "--auto"]) == 2 and pages[0].clicks == 0


def test_cli_auto_refuses_a_skipped_field_with_a_stored_answer(settings, cli_env, monkeypatch):
    cli, pages = cli_env
    store, jd = _staged(settings, summary={"filled": 5, "failed": [], "skipped": ["Gender"], "empty_required": []})
    _auto_ok(settings, jd)
    monkeypatch.setattr(ApplySession, "check_complete", lambda self, fields, path, company=None: ["Gender"])
    pages.append(Page(on_click=_then(text="Thank you for applying")))
    assert cli.main(["apply", "submit", JID, "--auto"]) == 2 and pages[0].clicks == 0


def test_tidy_late_confirmation_settles_the_session_and_closes_the_review_item(settings, monkeypatch):
    from careeros.tracker import Tracker
    Tracker(settings=settings).init()
    store, jd = _staged(settings)
    s = ApplySession.start(JID, "greenhouse")
    s.approve_submit(WORDS)
    s.mark_submit_clicked(jd)
    s.finish("needs_review", reason="no confirmation detected")
    s.save(jd)
    Tracker(settings=settings).add_action_item(what="Check whether the application went through", type="review",
                                               job_id=JID, priority="H")
    monkeypatch.setattr(browser, "_get", lambda url: [{"id": "T1", "type": "page", "url": LIVE[0]["url"] + "/confirmation"}])
    submit.tidy(store, CDP, set_status=lambda jid, st, note: store.set_status(jid, st, note), settings=settings)
    sess = json.loads((jd / "apply_session.json").read_text())
    assert sess["outcome"] == "submitted" and sess["confirmation_text"]
    assert not [a for a in Tracker(settings=settings).list_action_items() if a.get("JobID") == JID]


# --- the click guard itself: apply-job clicks by hand after mark_submit_clicked ---------------------------

@pytest.fixture
def real_root(settings, monkeypatch):
    monkeypatch.setattr("careeros.config.Settings.load", classmethod(lambda cls, root=None: settings))
    return settings


@pytest.mark.submit_recheck
def test_click_guard_refuses_when_qa_fails_now(real_root, qa_now):
    _, jd = _staged(real_root)
    qa_now.update({"pass": False, "fail_reasons": ["number_audit: orphan numbers: 9"]})
    s = ApplySession.start(JID, "greenhouse", auto_submit=True)
    with pytest.raises(RuntimeError, match="refusing to click submit.*orphan numbers: 9"):
        s.mark_submit_clicked(jd)
    assert not s.submit_clicked and not (jd / "apply_session.json").exists()  # nothing recorded: it may be retried
    qa_now.update({"pass": True, "fail_reasons": []})
    s.mark_submit_clicked(jd)
    assert ApplySession.already_submitted(jd)


@pytest.mark.submit_recheck
def test_click_guard_refuses_at_the_daily_cap(real_root):
    store, jd = _staged(real_root)
    real_root.targets["volume"].update(max_applications_per_day=1, season_multiplier={})
    _applied_today(store, "other1", "Globex")
    s = ApplySession.start(JID, "greenhouse", auto_submit=True)
    with pytest.raises(RuntimeError, match="daily cap reached"):
        s.mark_submit_clicked(jd)
    assert not ApplySession.already_submitted(jd)


@pytest.mark.submit_recheck
def test_click_guard_refuses_when_the_company_gate_blocks(real_root):
    store, jd = _staged(real_root)
    real_root.targets["volume"].update(max_applications_per_day=50, season_multiplier={}, max_per_company_per_90_days=1)
    _applied_today(store, "other1", "Acme")
    with pytest.raises(RuntimeError, match="company gate: company_cap"):
        ApplySession.start(JID, "greenhouse", auto_submit=True).mark_submit_clicked(jd)


@pytest.mark.submit_recheck
def test_click_guard_uses_the_active_root_not_a_config_next_to_the_jobs(real_root, monkeypatch):
    """`init --link`: jobs live in a private folder that has its own config/, the tracker in the active root."""
    _, jd = _staged(real_root)
    near = jd.parents[2] / "config"
    near.mkdir()
    (near / "pipeline.yaml").write_text("{}")
    asked = []
    monkeypatch.setattr("careeros.config.Settings.load",
                        classmethod(lambda cls, root=None: asked.append(root) or real_root))
    ApplySession.start(JID, "greenhouse", auto_submit=True).mark_submit_clicked(jd)
    assert asked[0] is None and len(asked) == 1
