"""Whole-process retro (apply attempts, stage times, QA, follow-up coverage, replies, confirmations)."""
from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from careeros import retro
from careeros.apply.session import ApplySession
from careeros.store import Store

pytestmark = pytest.mark.unit

TODAY = date(2026, 12, 1)


def _w(p, d):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d), encoding="utf-8")


def _job(s, jid, history, *, channel="cold", qa=None, drafts=None, attempts=()):
    jd = Store(s).job_dir(jid)
    st = {"status": history[-1][0], "history": [{"status": a, "at": t, "note": n} for a, t, n in history]}
    if channel != "cold":
        st["channel"] = channel
    _w(jd / "status.json", st)
    if qa is not None:
        _w(jd / "qa.json", qa)
    if drafts is not None:
        _w(jd / "outreach.json", {"drafts": drafts})
    if attempts:
        (jd / "attempts.jsonl").write_text("".join(json.dumps(a) + "\n" for a in attempts), encoding="utf-8")
    return jd


def test_session_save_appends_one_attempt_record_without_values(tmp_path):
    jd = tmp_path / "jobs" / "j1"
    s = ApplySession.start("j1", "greenhouse", apply_url="https://example.com/a")
    s.started = "2026-12-01T10:00:00+00:00"
    s.step("open_tab", ok=True, note="https://example.com/a")
    s.record_field("First name", "Ada", "standard")
    s.step("verify", ok=False, note="Race read back 'Ada'")
    s.finish("needs_review", reason="validation_error: required field Race empty")
    s.finished = "2026-12-01T10:03:00+00:00"
    s.save(jd)
    s.save(jd)  # every save is one attempt line; the skill saves once per session
    recs = [json.loads(x) for x in (jd / "attempts.jsonl").read_text().splitlines()]
    assert len(recs) == 2
    r = recs[0]
    assert r["job_id"] == "j1" and r["ats"] == "greenhouse" and r["outcome"] == "needs_review"
    assert r["reason"] == "validation_error" and r["duration_s"] == 180
    assert r["failed_steps"] == ["verify"] and r["verify_errors"] == 1 and r["source"] == "chrome"
    assert "Ada" not in json.dumps(r) and "example.com" not in json.dumps(r)


def _world(settings):
    # a: cold, fast; applied, confirmation mail seen, outreach sent 5 days ago (follow-up due), rejected later
    _job(settings, "a", [("found", "2026-11-20T10:00:00+00:00", None), ("scored", "2026-11-20T11:00:00+00:00", None),
                         ("queued", "2026-11-20T15:00:00+00:00", "qa pass"),
                         ("applied", "2026-11-21T10:00:00+00:00", None),
                         ("applied", "2026-11-22T10:00:00+00:00", "confirmation 2026-11-22"),
                         ("rejected", "2026-11-28T10:00:00+00:00", "rejection")],
         qa={"reviewed_at": "2026-11-20T13:00:00+00:00", "mean": 8.2, "pass": True, "fail_reasons": []},
         drafts=[{"contact": "X", "sent": True, "sent_at": "2026-11-21"}],
         attempts=[{"at": "2026-11-21T10:00:00+00:00", "outcome": "submitted", "reason": "", "duration_s": 300,
                    "failed_steps": [], "verify_errors": 0}])
    # b: referral, applied 10 days ago, no outreach, no confirmation: a missed follow-up
    _job(settings, "b", [("found", "2026-11-20T10:00:00+00:00", None), ("scored", "2026-11-20T13:00:00+00:00", None),
                         ("queued", "2026-11-21T13:00:00+00:00", "qa pass"),
                         ("applied", "2026-11-21T14:00:00+00:00", None)], channel="referral",
         qa={"reviewed_at": "2026-11-21T09:00:00+00:00", "mean": 7.1, "pass": True, "fail_reasons": []},
         attempts=[{"at": "2026-11-21T13:30:00+00:00", "outcome": "needs_review", "reason": "validation_error",
                    "duration_s": 600, "failed_steps": ["verify"], "verify_errors": 1},
                   {"at": "2026-11-21T14:00:00+00:00", "outcome": "submitted", "reason": "", "duration_s": 120,
                    "failed_steps": [], "verify_errors": 0}])
    # c: QA fail, never applied
    _job(settings, "c", [("found", "2026-11-25T10:00:00+00:00", None), ("scored", "2026-11-25T11:00:00+00:00", None),
                         ("needs_review", "2026-11-25T12:00:00+00:00", "qa fail: relevance=5")],
         qa={"reviewed_at": "2026-11-25T12:00:00+00:00", "mean": 5.4, "pass": False,
             "fail_reasons": ["relevance=5 (coverage 0.25)", "relevance: no ML"]})


def test_compute_covers_the_whole_process(settings):
    _world(settings)
    m = retro.compute(settings, TODAY)
    assert m["applied"] == 2
    st = m["stages_h"]
    assert st["score"] == 1.0 and st["prepare"] == 2.0 and st["qa"] == 3.0  # medians over a/b/c
    assert m["slowest"] == "to_apply"  # queued -> applied: a 19 h, b 1 h -> 10 h
    at = m["attempts"]
    assert at["n"] == 3 and at["submitted"] == 2 and at["verify_errors"] == 1
    assert at["top_reasons"] == [["validation_error", 1]] and at["median_s"] == 300
    qa = m["qa"]
    assert qa["n"] == 3 and qa["failed"] == 1 and qa["top_fails"] == [["relevance", 1]]
    assert qa["buckets"] == {"<6": 1, "6-7": 0, "7-8": 1, "8+": 1}
    fu = m["follow_up"]
    assert fu["outreach_pct"] == 50 and fu["missed"] == ["b"]
    assert fu["overdue"] == 1  # a's message sent 2026-11-21, nudge due after the config's after_days
    ch = {r["channel"]: r for r in m["channels"]}
    assert ch["cold"]["n"] == 1 and ch["cold"]["responses"] == 1 and ch["cold"]["rejected"] == 1
    assert ch["referral"]["n"] == 1 and ch["referral"]["responses"] == 0
    assert m["confirmation"] == {"n": 2, "confirmed": 1, "unconfirmed": ["b"]}


def test_render_names_slowest_stage_and_trend(settings):
    _world(settings)
    m = retro.compute(settings, TODAY)
    prev = {**m, "date": "2026-11-30", "applied": 1, "qa": {**m["qa"], "pass_pct": 100}}
    text = retro.render(m, prev)
    assert "slowest stage: to_apply" in text
    assert "Follow-up coverage" in text and "missed" in text
    assert "vs 2026-11-30" in text and "applied 1 -> 2" in text
    assert "Action Item" not in text.replace("no Action Items", "")


def test_maybe_retro_daily_and_every_n_applied(settings):
    _world(settings)
    now = datetime(2026, 12, 1, 9, 0)
    assert retro.maybe_retro(settings, now) == "written"
    out = retro.out_dir(settings)
    assert (out / "retro-2026-12-01.txt").exists()
    assert retro.maybe_retro(settings, now) == "not_due"
    for i in range(10):  # ten more submitted applications the same day: due again
        _job(settings, f"n{i}", [("applied", "2026-12-01T08:00:00+00:00", None)])
    assert retro.maybe_retro(settings, now) == "written"
    snaps = [json.loads(x) for x in (out / "retro.jsonl").read_text().splitlines()]
    assert [x["applied"] for x in snaps] == [2, 12]
    assert retro.maybe_retro(settings, datetime(2026, 12, 2, 9, 0)) == "written"  # next day: daily


def test_tick_writes_the_retro_and_dev_digest_carries_it(settings):
    from careeros import telemetry
    from careeros.runs import tick
    from careeros.tracker import Tracker

    Tracker(settings=settings).init()
    _world(settings)
    out: dict = {}
    tick._notify(settings, out, lambda m: None, datetime(2026, 12, 1, 9).astimezone())
    assert out["retro"] == "written"
    _subject, body = telemetry.digest(settings, TODAY)
    assert "career-os retro 2026-12-01" in body and "Follow-up coverage" in body


def test_cli_telemetry_retro_prints_report(settings, monkeypatch, capsys):
    from careeros import cli

    _world(settings)
    monkeypatch.setattr(cli, "_settings", lambda a: settings)
    assert cli.main(["telemetry", "retro"]) == 0
    assert "slowest stage" in capsys.readouterr().out
    assert not (retro.out_dir(settings) / "retro.jsonl").exists()  # printing never writes a snapshot


def test_attempt_logging_never_breaks_save(tmp_path):
    s = ApplySession.start("j2", "ashby")
    s.started = "2026-12-01T10:00:00"            # naive, while finished is tz-aware: must not raise
    s.finish("submitted")
    s.save(tmp_path)
    assert json.loads((tmp_path / "attempts.jsonl").read_text())["duration_s"] is None


def test_attempt_record_says_whether_a_confirmation_was_seen(tmp_path):
    s = ApplySession.start("j3", "greenhouse", auto_submit=True)
    s.mark_submit_clicked(tmp_path)
    s.finish("submitted")
    assert s.attempt_record()["confirmed"] is False and s.attempt_record()["submit_clicked"] is True
    s.finish("submitted", confirmation_text="Thanks for applying")
    assert s.attempt_record()["confirmed"] is True


def test_retro_counts_bounces_and_submission_problems(settings):
    _world(settings)
    _job(settings, "d", [("applied", "2026-11-25T10:00:00+00:00", None)],
         drafts=[{"contact": "Y", "sent": True, "sent_at": "2026-11-26", "to": "y.z@d.example",
                  "bounced": [{"to": "yz@d.example", "date": "2026-11-26", "error": "550 5.1.1", "pattern": "firstlast"}]},
                 {"contact": "Z", "sent": False, "hold": True, "hold_reason": "every address guess bounced",
                  "bounced": [{"to": "z.q@d.example", "date": "2026-11-26", "error": "550", "pattern": "first.last"},
                              {"to": "z@d.example", "date": "2026-11-27", "error": "550"}]}],
         attempts=[{"at": "2026-11-25T09:00:00+00:00", "outcome": "blocked", "reason": "bot_detection",
                    "submit_clicked": False, "verify_errors": 0},
                   {"at": "2026-11-25T10:00:00+00:00", "outcome": "needs_review", "reason": "validation_error",
                    "submit_clicked": True, "verify_errors": 1},
                   {"at": "2026-11-25T10:05:00+00:00", "outcome": "submitted", "submit_clicked": True,
                    "confirmed": False}])
    m = retro.compute(settings, TODAY)
    b = m["bounces"]
    assert b["addresses"] == 5 and b["bounced"] == 3 and b["rate_pct"] == 60 and b["held"] == 1
    assert b["by_pattern"] == [["first.last", 1], ["firstlast", 1], ["unknown", 1]]
    sp = m["submit_problems"]
    assert sp["clicked_not_submitted"] == ["d"] and sp["blocked"] == 1 and sp["no_confirmation_page"] == 1
    assert sp["no_email"] == ["b", "d"]  # applied >= confirm_after_days (2) ago, no confirmation or reply
    text = retro.render(m)
    assert "Email bounces" in text and "3 of 5 addresses bounced (60%)" in text
    assert "Submission problems" in text


def test_email_result_bounce_records_the_address_pattern(settings, monkeypatch):
    from careeros import cli

    jd = _job(settings, "e", [("applied", "2026-11-25T10:00:00+00:00", None)],
              drafts=[{"contact": "Ada Lovelace", "sent": True, "to": "ada.lovelace@e.example"}])
    monkeypatch.setattr(cli, "_settings", lambda a: settings)
    assert cli.main(["outreach", "email-result", "e", "--contact", "Ada Lovelace", "--bounced", "550 5.1.1"]) == 0
    d = json.loads((jd / "outreach.json").read_text())["drafts"][0]
    assert d["bounced"][0]["pattern"] == "{first}.{last}" and d["bounced"][0]["to"] == "ada.lovelace@e.example"


def test_older_bounces_without_a_pattern_get_one_derived(settings):
    _job(settings, "f", [("applied", "2026-11-25T10:00:00+00:00", None)],
         drafts=[{"contact": "Ada Lovelace", "sent": False,
                  "bounced": [{"to": "ada.lovelace@f.example", "date": "2026-11-26", "error": "550"}]}])
    assert retro.compute(settings, TODAY)["bounces"]["by_pattern"] == [["{first}.{last}", 1]]


def test_validation_reason_alone_counts_as_a_verification_error():
    s = ApplySession.start("j4", "greenhouse")                       # the skill's exact path: no verify step
    s.finish("needs_review", reason="validation: Race is required")
    r = s.attempt_record()
    assert r["reason"] == "validation" and r["verify_errors"] == 1


def test_confirm_after_zero_days_is_honoured(settings):
    settings.pipeline = {**settings.pipeline, "telemetry": {"confirm_after_days": 0}}
    assert retro.config(settings)["confirm"] == 0
