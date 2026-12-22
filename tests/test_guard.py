"""Stall safeguards of the scheduled apply pipeline (2026-12-15: slots paused on a logged-out `claude` and a sleeping
Mac missed a whole day, and nobody was told): pause alert, catch-up on wake, 48 h watchdog."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from careeros.runs import guard
from careeros.runs.store import RunStore
from careeros.runs.tick import load_state, tick

pytestmark = pytest.mark.unit

UTC = timezone.utc
EVENING = datetime(2026, 9, 26, 20, 0, tzinfo=UTC)
LOGGED_OUT = "Claude Code is not logged in (authentication_failed): run `claude` and /login"


@pytest.fixture
def s(settings):
    settings.pipeline = {**settings.pipeline, "schedule": {
        "timezone": "UTC", "quiet_hours": {"start": "09:00", "end": "18:00"}, "missed_after_minutes": 60,
        "jobs": {"scout": {"enabled": False}, "scout_targets": {"enabled": False}, "score": {"enabled": False},
                 "prepare": {"enabled": False}, "prune": {"enabled": False},
                 "apply": {"at": ["03:00", "20:00"], "enabled": True}}}}
    return settings


class Pushes(list):
    def __call__(self, s, title, body):
        self.append((title, body))
        return "sent"


class Apply:
    """Fake `apply` action: returns the queued (status, detail) results in order."""

    def __init__(self, *results):
        self.results, self.calls = list(results), 0

    def __call__(self, trigger):
        self.calls += 1
        return self.results.pop(0) if self.results else ("ok", "submitted 1, staged 0, failed 0, excluded 0")


def _tick(s, at, apply, pushes):
    if load_state(RunStore(s))["last_tick"] is None:  # a time-of-day slot never fires on the very first tick
        tick(s, now=at - timedelta(minutes=10), actions={"apply": apply}, push=pushes)
    return tick(s, now=at, actions={"apply": apply}, push=pushes)


# --- cause classification --------------------------------------------------------------------------------------

def test_cause_names_the_one_fix_command():
    assert guard.cause_of(LOGGED_OUT) == ("claude_logged_out", "claude auth login")
    assert guard.cause_of("Chrome not connected (claude-in-chrome MCP missing at startup): open Chrome")[0] == \
        "chrome_disconnected"
    assert guard.cause_of("gmail_signed_out: open Chrome with the Claude extension on")[0] == "chrome_disconnected"
    assert guard.cause_of("MCP server(s) gmail need auth: run `claude` and /mcp once")[0] == "mcp_login"
    assert guard.cause_of("usage limit reached (runs.on_usage_limit: pause)")[0] == "usage_limit"
    assert guard.cause_of("paused by you") is None


# --- 1. pause alert ----------------------------------------------------------------------------------------------

def test_cause_is_read_from_the_latest_run_record_of_that_kind(s):
    rs = RunStore(s)
    run = rs.new_run("apply", "batch", {}, EVENING)
    rs.save_run({**run, "stop_reason": "auth_required", "detail": LOGGED_OUT})
    pushes = Pushes()
    _tick(s, EVENING, Apply(("paused", "batch b1: 1 job(s), paused (auth_required: batch paused)")), pushes)
    assert len(pushes) == 1 and "claude auth login" in pushes[0][1]


def test_pause_alert_from_a_blocked_slot_names_cause_and_fix_without_job_data(s, monkeypatch):
    monkeypatch.setattr(guard, "_latest_run_detail", lambda rs, kind: LOGGED_OUT)
    pushes = Pushes()
    apply = Apply(("paused", "batch b1: 1 job(s), paused (auth_required: batch paused)"),
                  ("paused", "batch b2: 1 job(s), paused (auth_required: batch paused)"))
    _tick(s, EVENING, apply, pushes)
    assert len(pushes) == 1
    title, body = pushes[0]
    assert title == "claude CLI logged out" and body == "Cause: claude CLI logged out.\nFix: claude auth login"
    assert "b1" not in body  # no batch/job ids, titles or companies in a push
    # next slot blocked the same way: no second push
    _tick(s, EVENING + timedelta(hours=7), apply, pushes)
    assert apply.calls == 2 and len(pushes) == 1
    st = load_state(RunStore(s))["guard"]
    assert "claude_logged_out" in st["causes"]


def test_pause_alert_clears_after_a_good_slot_and_fires_again_next_time(s, monkeypatch):
    monkeypatch.setattr(guard, "_latest_run_detail", lambda rs, kind: LOGGED_OUT)
    pushes = Pushes()
    apply = Apply(("paused", "auth_required: batch paused"), ("ok", "submitted 1, staged 0, failed 0, excluded 0"),
                  ("paused", "auth_required: batch paused"))
    _tick(s, EVENING, apply, pushes)
    _tick(s, EVENING + timedelta(hours=7), apply, pushes)
    assert load_state(RunStore(s))["guard"]["causes"] == {}
    _tick(s, EVENING + timedelta(hours=24), apply, pushes)
    assert len(pushes) == 2


def test_usage_limit_pause_file_pushes_once_and_clears_on_resume(s):
    rs = RunStore(s)
    rs.set_pause(None, "usage limit reached (runs.on_usage_limit: pause); `careeros run resume` when it resets",
                 EVENING)
    pushes = Pushes()
    apply = Apply()
    _tick(s, EVENING, apply, pushes)
    _tick(s, EVENING + timedelta(minutes=15), apply, pushes)
    assert len(pushes) == 1 and "careeros run resume" in pushes[0][1]
    rs.clear_pause()
    _tick(s, EVENING + timedelta(minutes=30), apply, pushes)
    assert "usage_limit" not in load_state(rs)["guard"]["causes"]


def test_a_pause_the_user_set_is_not_alerted(s):
    RunStore(s).set_pause(None, "vacation", EVENING)
    pushes = Pushes()
    _tick(s, EVENING, Apply(), pushes)
    assert pushes == []


def test_failed_push_is_retried_next_tick(s, monkeypatch):
    monkeypatch.setattr(guard, "_latest_run_detail", lambda rs, kind: LOGGED_OUT)
    calls = []

    def flaky(s_, title, body):
        calls.append(title)
        return "error: URLError" if len(calls) == 1 else "sent"

    apply = Apply(("auth_required", "run x"))
    tick(s, now=EVENING - timedelta(minutes=10), actions={"apply": apply}, push=flaky)
    tick(s, now=EVENING, actions={"apply": apply}, push=flaky)
    assert len(calls) == 1
    tick(s, now=EVENING + timedelta(minutes=15), actions={"apply": apply}, push=flaky)
    assert len(calls) == 2
    tick(s, now=EVENING + timedelta(minutes=30), actions={"apply": apply}, push=flaky)
    assert len(calls) == 2


# --- 2. catch-up on wake -----------------------------------------------------------------------------------------

def test_apply_slot_missed_while_asleep_runs_once_on_wake(s):
    pushes = Pushes()
    apply = Apply()
    _tick(s, datetime(2026, 9, 26, 2, 50, tzinfo=UTC), apply, pushes)  # last tick before sleep
    assert apply.calls == 0
    wake = datetime(2026, 9, 26, 7, 0, tzinfo=UTC)  # 03:00 slot missed 4 h ago, outside quiet hours
    out = _tick(s, wake, apply, pushes)
    assert apply.calls == 1
    entry = load_state(RunStore(s))["jobs"]["apply"]
    assert entry["last_status"] == "ok" and "catch-up on wake" in entry["last_detail"]
    _tick(s, wake + timedelta(minutes=15), apply, pushes)
    assert apply.calls == 1  # never twice
    assert {d["kind"]: d["action"] for d in out["decisions"]}["apply"] == "run"


def test_apply_slot_missed_more_than_12h_ago_is_logged_not_run(s):
    apply = Apply()
    _tick(s, datetime(2026, 9, 26, 2, 50, tzinfo=UTC), apply, Pushes())
    _tick(s, datetime(2026, 9, 26, 16, 0, tzinfo=UTC) + timedelta(hours=3), apply, Pushes())  # 03:00 is 16 h old
    assert apply.calls == 0
    assert load_state(RunStore(s))["jobs"]["apply"]["last_status"] == "missed"


def test_recent_missed_slot_waits_out_quiet_hours_then_runs(s):
    apply = Apply()
    _tick(s, datetime(2026, 9, 26, 2, 50, tzinfo=UTC), apply, Pushes())
    _tick(s, datetime(2026, 9, 26, 10, 0, tzinfo=UTC), apply, Pushes())  # woke at 10:00, quiet until 18:00
    assert apply.calls == 0
    assert load_state(RunStore(s))["jobs"]["apply"].get("last_status") != "missed"
    for h in range(11, 18):  # launchd keeps ticking meanwhile
        _tick(s, datetime(2026, 9, 26, h, 0, tzinfo=UTC), apply, Pushes())
    assert apply.calls == 0
    _tick(s, datetime(2026, 9, 26, 18, 0, tzinfo=UTC), apply, Pushes())
    assert apply.calls == 1


# --- 3. watchdog -------------------------------------------------------------------------------------------------

def test_watchdog_pushes_once_after_48h_without_an_applying_slot_and_rearms(s):
    pushes = Pushes()
    empty = ("applied_0", "batch b9: 3 job(s), done; submitted 0, staged 0, failed 0, excluded 3; "
                          "excluded by: filtered: age 3")
    apply = Apply(*[empty] * 10)
    t = EVENING
    _tick(s, t, apply, pushes)  # baseline: the watchdog clock starts at the first tick it sees
    for h in (7, 24, 31):
        _tick(s, t + timedelta(hours=h), apply, pushes)
    assert pushes == []
    _tick(s, t + timedelta(hours=48), apply, pushes)
    assert len(pushes) == 1
    title, body = pushes[0]
    assert "48" in title + body and "nothing to apply" in body and "Fix: careeros run catch-up" in body
    assert not any(x in body for x in ("b9", "filtered", "3", "excluded"))
    _tick(s, t + timedelta(hours=55), apply, pushes)
    assert len(pushes) == 1  # once
    apply.results = [("ok", "submitted 1, staged 0, failed 0, excluded 0")]
    _tick(s, t + timedelta(hours=72), apply, pushes)
    g = load_state(RunStore(s))["guard"]
    assert g["watchdog"] is None and g["apply_ok_at"] == (t + timedelta(hours=72)).isoformat()


def test_watchdog_reason_names_an_active_pause_cause(s, monkeypatch):
    monkeypatch.setattr(guard, "_latest_run_detail", lambda rs, kind: LOGGED_OUT)
    pushes = Pushes()
    apply = Apply(*[("paused", "auth_required: batch paused")] * 10)
    for h in (0, 7, 24, 31, 48):
        _tick(s, EVENING + timedelta(hours=h), apply, pushes)
    assert len(pushes) == 2 and "claude auth login" in pushes[1][1]


def test_watchdog_is_off_while_apply_is_disabled(s):
    s.pipeline["schedule"]["jobs"]["apply"]["enabled"] = False
    pushes = Pushes()
    for h in (0, 49, 100):
        _tick(s, EVENING + timedelta(hours=h), Apply(), pushes)
    assert pushes == []


# --- status -----------------------------------------------------------------------------------------------------

def test_schedule_overview_shows_the_guard(s, monkeypatch):
    from careeros.runs.tick import schedule_overview

    monkeypatch.setattr(guard, "_latest_run_detail", lambda rs, kind: LOGGED_OUT)
    _tick(s, EVENING, Apply(("paused", "auth_required: batch paused")), Pushes())
    g = schedule_overview(s, now=EVENING + timedelta(minutes=1))["guard"]
    assert g["causes"]["claude_logged_out"]["fix"] == "claude auth login"
    assert g["apply_ok_at"] == (EVENING - timedelta(minutes=10)).isoformat() and g["watchdog"] is None
    assert g["wake_catch_up_hours"] == 12 and g["watchdog_hours"] == 48


def test_stall_email_is_urgent_to_self_and_skips_when_email_is_off(settings):
    from careeros import notify

    sent = []
    settings.pipeline["notify"] = {"enabled": True, "email": "me@example.com"}
    res = notify.stall_email(settings, "claude CLI logged out", "Cause: claude CLI logged out.\nFix: claude auth login",
                             sender=lambda c, subj, body, pw, headers=None, **k: sent.append((subj, body, headers)),
                             keychain=lambda e: "pw")
    assert res == "sent"
    subj, body, headers = sent[0]
    assert subj == "URGENT: career-os stalled: claude CLI logged out"
    assert headers == {"Importance": "high", "X-Priority": "1"} and body.endswith("Fix: claude auth login")
    settings.pipeline["notify"] = {"enabled": False, "email": "me@example.com"}
    assert notify.stall_email(settings, "t", "b", sender=lambda *a, **k: sent.append(a)) == "disabled"
    assert len(sent) == 1


def test_smtp_send_sets_the_urgent_headers(monkeypatch):
    from careeros import notify

    got = []

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, *a): pass
        def send_message(self, msg): got.append(msg)

    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    notify.smtp_send({"email": "me@example.com", "smtp_host": "h", "smtp_port": 587}, "s", "b", "pw",
                     headers=notify.URGENT_HEADERS)
    assert got[0]["Importance"] == "high" and got[0]["X-Priority"] == "1"


def test_scheduled_apply_detail_tallies_why_jobs_were_left_out(settings):
    from careeros.runs.tick import scheduled_apply
    from careeros.store import Store

    st = Store(settings)
    for jid in ("a", "b"):
        st._write(jid, "posting.json", {"id": jid, "first_published": "2026-12-10"})
        st._write(jid, "score.json", {"job_id": jid, "fit": 80})
        st.set_status(jid, "queued")
    out = scheduled_apply(settings, cap={"remaining": 2}, create=lambda *a, **k: {"id": "b3"},
                          drive=lambda *a, **k: {"id": "b3", "status": "done", "selected": [],
                                                 "excluded": [{"job_id": "a", "reason": "filtered: age"},
                                                              {"job_id": "b", "reason": "filtered: age"}]})
    assert out[0] == "applied_0" and "excluded by: filtered: age 2" in out[1]

    def none_runnable(*a, **k):
        raise ValueError("no job in this selection can run (a: filtered: age; b: company gate: closed)")

    out = scheduled_apply(settings, cap={"remaining": 2}, create=none_runnable, drive=None)
    assert out[0] == "applied_0" and "excluded by: filtered: age 1, company gate: closed 1" in out[1]


def test_left_out_tally_drops_reason_details():
    from careeros.runs.tick import _left_out

    assert _left_out(["company gate: cooldown (applied to Acme 3 days ago)", "filtered: age"]) == \
        "; excluded by: company gate: cooldown 1, filtered: age 1"


def test_schedule_status_cli_prints_the_guard(s, monkeypatch, capsys):
    import argparse

    from careeros import cli
    from careeros.runs import launchd

    monkeypatch.setattr(guard, "_latest_run_detail", lambda rs, kind: LOGGED_OUT)
    _tick(s, EVENING, Apply(("paused", "auth_required: batch paused")), Pushes())
    monkeypatch.setattr(cli, "_settings", lambda args: s)
    monkeypatch.setattr(launchd, "status", lambda label: {"label": label, "installed": True, "loaded": True,
                                                          "plist": "x.plist"})
    assert cli.cmd_schedule_status(argparse.Namespace(json=False)) == 0
    out = capsys.readouterr().out
    assert "BLOCKED: claude_logged_out" in out and "claude auth login" in out and "apply watchdog" in out
