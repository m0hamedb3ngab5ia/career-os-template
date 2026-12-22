"""Email digest to self (REQ-155) and the outreach nag (REQ-156). Fake sender + fake keychain: no network, no `security`."""
from __future__ import annotations

import json
import sys
from datetime import date, datetime

import pytest

from careeros import notify
from careeros.follow_ups import raise_reach_outs
from careeros.models import Posting
from careeros.store import Store
from careeros.tracker import Tracker

pytestmark = pytest.mark.unit

TODAY = date(2026, 11, 16)


def _job(settings, tr, n, applied="2026-11-14", status="applied"):
    p = Posting(company="Nimbus", title=f"Engineer {n}", ats="greenhouse", ats_job_id=str(n),
                description_text="x", url=f"https://example.com/{n}")
    Store(settings).save_posting(p)
    tr.upsert_jobs([{"job_id": p.job_id, "company": p.company, "title": p.title, "status": status,
                     "date_applied": applied}])
    return p


@pytest.fixture
def env(settings):
    tr = Tracker(settings=settings)
    tr.init()
    settings.pipeline["notify"] = {"enabled": True, "email": "me@example.com", "send_at": "08:00"}
    return settings, tr


def _reach(tr):
    return [i for i in tr.list_action_items() if i["Type"] == "follow_up" and i["Detail"] == "reach_out"]


def test_reach_out_item_for_recent_applied_job_only(env):
    s, tr = env
    p = _job(s, tr, 1, applied="2026-11-14")
    _job(s, tr, 2, applied="2026-10-01")               # outside the 14-day window
    _job(s, tr, 3, status="queued")
    assert len(raise_reach_outs(s, TODAY)) == 1
    assert raise_reach_outs(s, TODAY) == []             # deduped
    (it,) = _reach(tr)
    assert it["JobID"] == p.job_id and it["Priority"] == "H" and "recruiter or hiring manager" in it["What to do"]
    assert "Engineer 1" in it["What to do"] and "Nimbus" in it["What to do"]


def test_reach_out_closes_when_outreach_sent_or_done_sticks(env):
    s, tr = env
    p = _job(s, tr, 1)
    raise_reach_outs(s, TODAY)
    d = Store(s).job_dir(p.job_id)
    (d / "outreach.json").write_text(json.dumps({"drafts": [{"sent": True, "sent_at": "2026-11-15"}]}))
    raise_reach_outs(s, TODAY)
    assert _reach(tr) == []
    assert raise_reach_outs(s, TODAY) == []             # done item still dedups


def test_digest_sections_and_days(env):
    s, tr = env
    p = _job(s, tr, 1, applied="2026-11-02")
    raise_reach_outs(s, date(2026, 11, 13))             # due 11-13 -> 3 days overdue on 11-16
    tr.add_action_item("Upload transcript", type="other", priority="H")
    body = notify.build_digest(s, TODAY)
    assert "Reach out" in body and "Engineer 1, Nimbus: https://example.com/1" in body
    assert "Applied 14 days ago" in body and "0 days" not in body and "Needs you" in body and "Upload transcript" in body
    assert "Follow up" not in body                       # empty section omitted
    readable = "\n".join(x for x in body.splitlines() if "Paste in Claude:" not in x)
    assert p.job_id not in readable                      # ids only inside the paste-prompt line


def test_digest_none_when_everything_empty(env):
    s, _ = env
    assert notify.build_digest(s, TODAY) is None


class FakeSender:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def __call__(self, cfg, subject, body, password, html=None):
        if self.fail:
            raise OSError("smtp down")
        self.html = html
        self.sent.append((cfg["email"], subject, body, password))


def _due(env):
    s, tr = env
    _job(s, tr, 1)
    raise_reach_outs(s, TODAY)
    return s


def test_send_once_per_day_after_send_at(env):
    s = _due(env)
    snd, kc = FakeSender(), lambda email: "fake-pw"
    early = datetime(2026, 11, 16, 7, 0)
    assert notify.maybe_send_digest(s, early, sender=snd, keychain=kc) == "too_early"
    at = datetime(2026, 11, 16, 8, 5)
    assert notify.maybe_send_digest(s, at, sender=snd, keychain=kc) == "sent"
    assert notify.maybe_send_digest(s, at, sender=snd, keychain=kc) == "already_sent"
    assert len(snd.sent) == 1 and snd.sent[0][3] == "fake-pw" and snd.sent[0][0] == "me@example.com"


def test_failure_is_returned_and_retried_next_tick(env):
    s = _due(env)
    at = datetime(2026, 11, 16, 9, 0)
    assert notify.maybe_send_digest(s, at, sender=FakeSender(fail=True), keychain=lambda e: "pw").startswith("error")
    assert notify.maybe_send_digest(s, at, sender=FakeSender(), keychain=lambda e: "pw") == "sent"


def test_disabled_and_nothing_to_send(env):
    s = _due(env)
    at = datetime(2026, 11, 16, 9, 0)
    s.pipeline["notify"]["enabled"] = False
    assert notify.maybe_send_digest(s, at, sender=FakeSender(), keychain=lambda e: "pw") == "disabled"
    s.pipeline["notify"]["enabled"] = True
    s.pipeline["notify"]["email"] = None
    assert notify.maybe_send_digest(s, at, sender=FakeSender(), keychain=lambda e: "pw") == "no_email"


def test_nothing_sent_when_all_empty(env):
    s, _ = env
    snd = FakeSender()
    assert notify.maybe_send_digest(s, datetime(2026, 11, 16, 9, 0), sender=snd, keychain=lambda e: "pw") == "empty"
    assert snd.sent == []


def test_keychain_uses_security_binary_and_never_leaks(monkeypatch):
    calls = []

    class R:
        returncode, stdout, stderr = 0, "secret-pw\n", ""

    monkeypatch.setattr(notify.subprocess, "run", lambda cmd, **k: calls.append(cmd) or R())
    assert notify.keychain_password("me@example.com") == "secret-pw"
    assert calls[0][:2] == ["security", "find-generic-password"] and "-w" in calls[0]


def test_keychain_missing_gives_clear_error(monkeypatch):
    class R:
        returncode, stdout, stderr = 44, "", "not found"

    monkeypatch.setattr(notify.subprocess, "run", lambda cmd, **k: R())
    with pytest.raises(notify.NotifyError, match="notify setup"):
        notify.keychain_password("me@example.com")


def test_store_password_lets_security_prompt_so_we_never_see_it(monkeypatch):
    seen = {}

    class R:
        returncode = 0

    monkeypatch.setattr(notify.subprocess, "run", lambda cmd, **k: seen.update(cmd=cmd, kw=k) or R())
    notify.store_password("me@example.com")
    assert seen["cmd"][-1] == "-w" and "-U" in seen["cmd"] and "capture_output" not in seen["kw"]


def test_cli_digest_dry_run_prints_body_and_test_sends(env, monkeypatch, capsys):
    from careeros.cli import main

    s = _due(env)
    sent = FakeSender()
    monkeypatch.setattr("careeros.cli._settings", lambda a: s)
    monkeypatch.setattr(notify, "smtp_send", sent)
    monkeypatch.setattr(notify, "keychain_password", lambda e: "pw")
    assert main(["notify", "digest", "--dry-run"]) == 0
    assert "Reach out" in capsys.readouterr().out and sent.sent == []
    assert main(["notify", "test"]) == 0
    assert len(sent.sent) == 1


def test_tick_sends_digest_and_survives_failure(env, monkeypatch):
    from careeros.runs import tick as t

    s = _due(env)
    monkeypatch.setattr(notify, "keychain_password", lambda e: "pw")
    monkeypatch.setattr(notify, "smtp_send", FakeSender(fail=True))
    out: dict = {}
    t._notify(s, out, lambda m: None, datetime(2026, 11, 16, 9, 0))
    assert out["notify"].startswith("error")


def test_weekly_digest_only_on_its_day_and_off_never(env):
    s = _due(env)
    s.pipeline["notify"]["digest"] = "weekly"
    s.pipeline["notify"]["weekly_day"] = "tue"
    mon, tue = datetime(2026, 11, 16, 9, 0), datetime(2026, 11, 17, 9, 0)
    assert notify.maybe_send_digest(s, mon, sender=FakeSender(), keychain=lambda e: "pw") == "not_today"
    assert notify.maybe_send_digest(s, tue, sender=FakeSender(), keychain=lambda e: "pw") == "sent"
    s.pipeline["notify"]["digest"] = "off"
    assert notify.maybe_send_digest(s, datetime(2026, 11, 18, 9, 0), sender=FakeSender(), keychain=lambda e: "pw") == "disabled"


def test_urgent_sends_immediately_once_per_key_and_can_be_off(env):
    s, _ = env
    snd, kc = FakeSender(), lambda e: "pw"
    assert notify.send_urgent(s, "match:abc", "Big match at Nimbus", "link", sender=snd, keychain=kc) == "sent"
    assert notify.send_urgent(s, "match:abc", "Big match at Nimbus", "link", sender=snd, keychain=kc) == "already_sent"
    assert notify.send_urgent(s, "match:def", "Another", "x", sender=snd, keychain=kc) == "sent"
    assert [m[1] for m in snd.sent] == ["career-os · Jobs · Urgent: Big match at Nimbus", "career-os · Jobs · Urgent: Another"]
    s.pipeline["notify"]["urgent"] = False
    assert notify.send_urgent(s, "match:ghi", "z", "z", sender=snd, keychain=kc) == "disabled"


def test_urgent_failure_is_retried_and_digest_state_survives(env):
    s = _due(env)
    kc = lambda e: "pw"  # noqa: E731
    assert notify.send_urgent(s, "k", "s", "b", sender=FakeSender(fail=True), keychain=kc).startswith("error")
    assert notify.send_urgent(s, "k", "s", "b", sender=FakeSender(), keychain=kc) == "sent"
    at = datetime(2026, 11, 16, 9, 0)
    assert notify.maybe_send_digest(s, at, sender=FakeSender(), keychain=kc) == "sent"
    assert notify.send_urgent(s, "k", "s", "b", sender=FakeSender(), keychain=kc) == "already_sent"


def _scored_job(settings, tr, n, fit, status="queued", closes=None, qa=None, found="2026-11-15"):
    p = Posting(company=f"Co{n}", title=f"Role {n}", ats="greenhouse", ats_job_id=f"s{n}", description_text="x",
                url=f"https://example.com/s{n}", closes_at=closes)
    st = Store(settings)
    st.save_posting(p)
    tr.upsert_jobs([{"job_id": p.job_id, "company": p.company, "title": p.title, "status": status, "fit": fit,
                     "date_found": found}])
    if qa is not None:  # what qa-review writes
        (st.job_dir(p.job_id) / "qa.json").write_text(json.dumps({"pass": qa, "fail_reasons": []}))
    return p


def _submitted(settings, tr, n, applied="2026-11-15", status="applied", tier="B", clicked=True, files=None):
    """A job the system submitted: tracker row + apply_session.json with submit_clicked."""
    p = _scored_job(settings, tr, n, 80, status=status)
    tr.upsert_jobs([{"job_id": p.job_id, "date_applied": applied, "tier": tier}])
    d = Store(settings).job_dir(p.job_id)
    (d / "apply_session.json").write_text(json.dumps({"job_id": p.job_id, "ats": "greenhouse", "submit_clicked": clicked}))
    for name, body in (files or {}).items():
        (d / name).write_text(body if isinstance(body, str) else json.dumps(body))
    return p


def _applied_rows(settings, today=TODAY):
    return {r.title: r for x in notify.build_sections(settings, today) if x.key == "applied" for r in x.rows}


def test_applied_section_lists_only_what_the_system_submitted(env):
    s, tr = env
    p = _submitted(s, tr, 1, tier="B")
    _submitted(s, tr, 2, clicked=False)                      # applied by hand: not "for you"
    _submitted(s, tr, 3, status="needs_review")              # click made, not confirmed (security code): Needs you
    _submitted(s, tr, 4, applied="2026-11-01")               # old
    _scored_job(s, tr, 5, 99)                                # queued: no "apply to these" any more
    body = notify.build_digest(s, TODAY)
    assert "Applied for you (1)" in body and "- Role 1, Co1: https://example.com/s1" in body
    assert not any(f"Role {n}" in body for n in (2, 3, 4, 5)) and "Apply to these" not in body
    (row,) = _applied_rows(s).values()
    assert row.chips == ["tier B"] and row.url == p.url and row.prompt == ""
    assert notify.subject_for(notify.build_sections(s, TODAY)) == "career-os · Jobs: 1 applied"


def test_applied_row_names_documents_blank_fields_and_open_items(env):
    s, tr = env
    p = _submitted(s, tr, 1, files={
        "resume_choice.json": {"action": "reuse", "name": "backend", "version": 3},
        "fill_plan.json": {"fields": [{"label": "Cover Letter", "type": "file", "value": "/x/cover_letter.pdf"}]},
        "fill_summary.json": {"failed": [{"label": "Pronouns"}], "skipped": ["Twitter", "School (not on this form)"]}})
    tr.add_action_item("Take the assessment", type="other", job_id=p.job_id, priority="H")
    _submitted(s, tr, 2, files={"resume_choice.json": {"action": "tailor"}, "cover_letter.txt": "x",
                                "fill_plan.json": {"fields": [{"label": "Resume", "type": "file", "value": "/x/resume.pdf"}]}})
    rows = _applied_rows(s)
    assert rows["Role 1"].note == "Résumé: backend v3 · cover letter attached · left blank: Pronouns, Twitter"
    assert rows["Role 1"].action == "Take the assessment"
    assert rows["Role 2"].note == "Résumé: tailored for this job · no cover letter field on the form"
    assert rows["Role 2"].action == ""


def test_applied_row_survives_missing_and_broken_files(env):
    s, tr = env
    _submitted(s, tr, 1, files={"resume_choice.json": "{not json", "fill_summary.json": "[]", "cover_letter.txt": "x"})
    assert _applied_rows(s)["Role 1"].note == "cover letter written"


def test_applied_report_lists_each_job_once_and_catches_later_same_day(env):
    s, tr = env
    snd, kc = FakeSender(), lambda e: "pw"
    _submitted(s, tr, 1, applied="2026-11-16")
    assert notify.maybe_send_digest(s, datetime(2026, 11, 16, 9), sender=snd, keychain=kc) == "sent"
    _submitted(s, tr, 2, applied="2026-11-16")               # submitted after that email
    _submitted(s, tr, 3, applied="2026-11-17")
    assert set(_applied_rows(s, date(2026, 11, 18))) == {"Role 2", "Role 3"}


def test_applied_list_is_never_capped(env):
    s, tr = env
    s.pipeline["notify"]["section_max"] = 2
    for n in range(1, 5):
        _submitted(s, tr, n)
    (sec,) = [x for x in notify.build_sections(s, TODAY) if x.key == "applied"]
    assert len(sec.rows) == 4 and sec.more == 0


def test_deadlines_section_soonest_first_and_window(env):
    s, tr = env
    s.pipeline["notify"]["deadline_days"] = 7
    _scored_job(s, tr, 1, 70, closes="2026-11-22")
    _scored_job(s, tr, 2, 70, closes="2026-11-19")
    _scored_job(s, tr, 3, 70, closes="2026-12-30")          # outside the window
    _scored_job(s, tr, 4, 70, status="applied", closes="2026-11-18")
    tr.add_action_item("Send transcript", type="other", priority="M", due="2026-11-20", due_reason="portal closes")
    body = notify.build_digest(s, TODAY)
    sec = body.split("Deadlines")[1].split("\n\n")[0]
    assert sec.index("Role 2") < sec.index("Send transcript") < sec.index("Role 1")
    assert "Role 3" not in sec and "Role 4" not in sec and "3 days left" in sec


def test_sections_ordered_applied_follow_up_deadlines_needs_you(env):
    s, tr = env
    p = _job(s, tr, 1, applied="2026-11-02")
    tr.add_action_item("Reply to recruiter", type="follow_up", job_id=p.job_id, priority="M", detail="follow_up:applied")
    _scored_job(s, tr, 2, 80, closes="2026-11-18")
    _submitted(s, tr, 3)
    tr.add_action_item("Upload transcript", type="other", priority="H")
    body = notify.build_digest(s, TODAY)
    heads = [h for h in ("Applied for you", "Follow up", "Deadlines", "Needs you") if h in body]
    assert heads == sorted(heads, key=body.index) and len(heads) == 4


def test_every_days_cadence(env):
    s, tr = env
    s.pipeline["notify"]["every_days"] = 3
    _submitted(s, tr, 1)
    snd, kc = FakeSender(), lambda e: "pw"
    assert notify.maybe_send_digest(s, datetime(2026, 11, 16, 9), sender=snd, keychain=kc) == "sent"
    _submitted(s, tr, 2, applied="2026-11-17")
    assert notify.maybe_send_digest(s, datetime(2026, 11, 18, 9), sender=snd, keychain=kc) == "not_today"
    assert notify.maybe_send_digest(s, datetime(2026, 11, 19, 7), sender=snd, keychain=kc) == "too_early"
    assert notify.maybe_send_digest(s, datetime(2026, 11, 19, 9), sender=snd, keychain=kc) == "sent"
    s.pipeline["notify"]["digest"] = "off"
    assert notify.maybe_send_digest(s, datetime(2026, 11, 25, 9), sender=snd, keychain=kc) == "disabled"


def test_html_part_subject_and_escaping(env):
    s, tr = env
    _submitted(s, tr, 1)
    p = _submitted(s, tr, 2)
    tr.upsert_jobs([{"job_id": p.job_id, "title": "R&D <b>Lead</b>"}])
    Store(s).save_posting(p.model_copy(update={"title": "R&D <b>Lead</b>"}))
    tr.add_action_item("Upload transcript", type="other", priority="H")
    snd = FakeSender()
    assert notify.maybe_send_digest(s, datetime(2026, 11, 16, 9), sender=snd, keychain=lambda e: "pw") == "sent"
    subject = snd.sent[0][1]
    assert subject.startswith("career-os · Jobs: ") and "2 applied" in subject and len(subject) <= 52
    h = snd.html
    assert "<table" in h and 'href="https://example.com/s1"' in h and "R&amp;D &lt;b&gt;" in h and "<b>Lead" not in h
    assert "max-width:600px" in h and "prefers-color-scheme: dark" in h and "http://" not in h.replace("https://", "").replace("http://127.0.0.1", "")
    assert "<img" not in h and "<link" not in h


def test_smtp_send_is_multipart_alternative(env, monkeypatch):
    s, _ = env
    got = {}

    class SM:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def starttls(self): pass
        def login(self, *a): pass
        def send_message(self, m): got["m"] = m

    monkeypatch.setattr(notify.smtplib, "SMTP", SM)
    notify.smtp_send(notify.config(s), "subj", "plain body", "pw", html="<p>hi</p>")
    m = got["m"]
    assert m.get_content_type() == "multipart/alternative"
    assert m.get_body(("plain",)).get_content().strip() == "plain body"
    assert "<p>hi</p>" in m.get_body(("html",)).get_content()


def test_cli_digest_html_file(env, monkeypatch, tmp_path):
    from careeros.cli import main

    s, tr = env
    _submitted(s, tr, 1, applied=date.today().isoformat())
    monkeypatch.setattr("careeros.cli._settings", lambda a: s)
    out = tmp_path / "d.html"
    assert main(["notify", "digest", "--dry-run", "--html", str(out)]) == 0
    assert "Role 1" in out.read_text()


# ---- brief digest (REQ-155): one row per job, grouped Needs you, caps, LinkedIn-alert look -------------------------
def _outreach(s, p, *names, sent_at="2026-11-14", fu7=None, fu7_sent=None, replied=False):
    drafts = [{"contact": n, "to": "x@example.com", "sent": True, "sent_at": sent_at, "followup_7d": fu7,
               "followup_7d_sent_at": fu7_sent, "replied": replied} for n in names]
    (Store(s).job_dir(p.job_id) / "outreach.json").write_text(json.dumps({"drafts": drafts}))


def _follow_items(s, tr, p):
    from careeros.follow_ups import raise_follow_ups
    raise_follow_ups(s, TODAY)


def test_follow_up_one_row_per_job_merges_applied_and_outreach(env):
    s, tr = env
    p = _job(s, tr, 1, applied="2026-11-04")
    _outreach(s, p, "Tom Rickards", sent_at="2026-11-14")
    s.pipeline.setdefault("follow_ups", {})["after_days"] = 2
    _follow_items(s, tr, p)
    assert len([i for i in tr.list_action_items() if i["Type"] == "follow_up"]) == 2     # two nudges, same job
    (sec,) = [x for x in notify.build_sections(s, TODAY) if x.key == "follow"]
    assert len(sec.rows) == 1 and sec.rows[0].title == "Engineer 1"
    assert sec.rows[0].note == "Applied 4 Nov \u00b7 emailed Tom Rickards 14 Nov \u00b7 no reply (2 days)"


def test_follow_up_applied_only_subtitle_ready_chip_and_order(env):
    s, tr = env
    s.pipeline["follow_ups"] = {"after_days": 2}
    a = _job(s, tr, 1, applied="2026-11-10")                  # applied-only, 6 days
    b = _job(s, tr, 2, applied="2026-11-12")                  # outreach, 4 days, follow-up text ready
    c = _job(s, tr, 3, applied="2026-11-01")                  # outreach, 10 days
    _outreach(s, b, "Ann Lee", "Bo Chen", sent_at="2026-11-12", fu7="Hi again")
    _outreach(s, c, "Cy Day", sent_at="2026-11-06")
    _follow_items(s, tr, a)
    (sec,) = [x for x in notify.build_sections(s, TODAY) if x.key == "follow"]
    assert [r.title for r in sec.rows] == ["Engineer 3", "Engineer 2", "Engineer 1"]       # outreach first, longest wait first
    assert sec.rows[2].note == "Applied 10 Nov \u00b7 no reply (6 days)" and sec.rows[2].chips == []
    assert sec.rows[1].chips == ["follow-up ready"] and sec.rows[0].chips == []
    assert sec.rows[1].note == "Applied 12 Nov \u00b7 emailed Ann Lee, Bo Chen 12 Nov \u00b7 no reply (4 days)"


def test_reach_out_shows_days_since_applied_and_skips_jobs_in_follow_up(env):
    s, tr = env
    s.pipeline["follow_ups"] = {"after_days": 2}
    a = _job(s, tr, 1, applied="2026-11-10")
    b = _job(s, tr, 2, applied="2026-11-15")
    raise_reach_outs(s, TODAY)                                # items due today: the old "0 days" bug
    _follow_items(s, tr, a)                                   # a also has an applied nudge
    secs = {x.key: x for x in notify.build_sections(s, TODAY)}
    assert [r.title for r in secs["follow"].rows] == ["Engineer 1"]
    assert [r.title for r in secs["reach"].rows] == ["Engineer 2"]
    assert secs["reach"].rows[0].note == "Applied 1 day ago \u00b7 no contact yet"


def _needs(tr, type_, n, what="x", job_id=""):
    for i in range(n):
        tr.add_action_item(f"{what} {i}" if n > 1 else what, type=type_, job_id=job_id, priority="L")


def test_needs_you_groups_by_type_with_counts_most_urgent_first(env):
    s, tr = env
    for n in range(1, 6):
        p = _scored_job(s, tr, n, 80, status="needs_review")
        tr.add_action_item("Review and submit", type="review", job_id=p.job_id, priority="M")
    _needs(tr, "question", 7)
    _needs(tr, "injection_suspected", 18, "Possible prompt injection")
    _needs(tr, "qa_fail", 3)
    _needs(tr, "scam_suspected", 2)
    _needs(tr, "ghost_job", 4)
    _needs(tr, "other", 2)
    (sec,) = [x for x in notify.build_sections(s, TODAY) if x.key == "needs"]   # priority M beats L, then type order
    assert [r.title for r in sec.rows] == [
        "5 applications ready for your review: Co1, Co2, Co3 +2", "2 scam warnings", "3 QA failures to decide",
        "18 postings with hidden text to check", "7 form questions to answer"] and sec.more == 2
    assert sec.count == 2 + 5 + 3 + 18 + 7 + 4 + 2 and len(sec.rows) <= 6


def test_needs_you_single_item_text_is_shortened_to_one_line(env):
    s, tr = env
    tr.add_action_item("Upload the transcript to the portal. " * 6, type="other", priority="L")
    (sec,) = [x for x in notify.build_sections(s, TODAY) if x.key == "needs"]
    assert sec.rows[0].title.startswith("Upload the transcript") and len(sec.rows[0].title) <= 90
    assert sec.rows[0].title.endswith("\u2026") and "\n" not in sec.rows[0].title


def test_section_max_caps_every_section_with_more_line(env):
    s, tr = env
    s.pipeline["notify"]["section_max"] = 2
    for n in range(1, 6):
        _scored_job(s, tr, n, 50 + n, closes=f"2026-11-{17 + n}")
    secs = {x.key: x for x in notify.build_sections(s, TODAY)}
    assert len(secs["deadlines"].rows) == 2 and secs["deadlines"].more == 3
    text = notify.render_text(list(secs.values()))
    assert text.count("+3 more: open Today (`careeros ui`)") == 1
    assert "5 due soon" in notify.subject_for(list(secs.values()))     # subject counts all, not shown
    assert notify.config(s)["section_max"] == 2
    del s.pipeline["notify"]["section_max"]
    assert notify.config(s)["section_max"] == 5


def test_html_looks_like_a_job_alert(env):
    s, tr = env
    p = _submitted(s, tr, 1)
    Store(s).save_posting(p.model_copy(update={"location": "Austin, TX", "remote": True}))
    s.pipeline["notify"]["every_days"] = 3
    secs = notify.build_sections(s, TODAY)
    h = notify.render_html(secs, TODAY, footer=notify.footer(notify.config(s)))
    assert "Your job search today" in h and "Mon 16 Nov 2026" in h
    assert 'href="https://example.com/s1"' in h and ">Role 1</a>" in h and "font-size:16px" in h
    assert "Co1 &middot; Austin, TX" in h and ">CO<" in h and "border-radius" in h and "tier B" in h
    assert "Sent every 3 days by career-os. Change it in pipeline.yaml notify.every_days." in h
    assert ">https://example.com/s1<" not in h and "<img" not in h


def test_badge_colour_is_stable_and_readable():
    def lum(hex_):
        ch = [int(hex_[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        ch = [c / 12.92 if c <= .03928 else ((c + .055) / 1.055) ** 2.4 for c in ch]
        return .2126 * ch[0] + .7152 * ch[1] + .0722 * ch[2]

    assert notify.badge_colour("Acme") == notify.badge_colour("Acme") != notify.badge_colour("Zed Corp")
    for i in range(400):
        assert 1.05 / (lum(notify.badge_colour(f"Company {i}")) + .05) >= 4.5
    assert notify.initials("Jane Street") == "JS" and notify.initials("OpenAI") == "OP" and notify.initials("") == "?"


def test_text_body_one_link_per_job_and_no_bare_urls_elsewhere(env):
    s, tr = env
    _submitted(s, tr, 1)
    body = notify.build_digest(s, TODAY)
    assert body.count("https://") == 1 and "- Role 1, Co1: https://example.com/s1" in body


def test_subject_stays_short_with_big_counts(env):
    secs = [notify.Section("follow", "Follow up", [notify.Row("a")], count=123),
            notify.Section("deadlines", "Deadlines", [notify.Row("a")], count=45),
            notify.Section("applied", "Applied for you", [notify.Row("a")], count=678),
            notify.Section("needs", "Needs you", [notify.Row("a")], count=999)]
    assert len(notify.subject_for(secs)) <= 45


def test_long_location_is_shortened(env):
    s, tr = env
    s.targets["location"] = {}
    p = _submitted(s, tr, 1)
    p.location = "San Juan, Puerto Rico, New York, NY, District of Columbia, Europe | Spain"
    Store(s).save_posting(p)
    body = notify.build_digest(s, TODAY)
    assert "San Juan, Puerto Rico and more" in body and "Spain" not in body


# ---- digest answers the reader's questions: why, where to click, how fresh, which office -------------------------
def test_follow_up_row_states_basis_dates_and_next_action(env):
    s, tr = env
    s.pipeline["follow_ups"] = {"after_days": 2}
    b = _job(s, tr, 2, applied="2026-11-04")
    _outreach(s, b, "Ann Lee", sent_at="2026-11-12", fu7="Hi again")
    a = _job(s, tr, 1, applied="2026-11-10")
    _follow_items(s, tr, a)
    (sec,) = [x for x in notify.build_sections(s, TODAY) if x.key == "follow"]
    out, app = sec.rows
    assert out.note == "Applied 4 Nov · emailed Ann Lee 12 Nov · no reply (4 days)"
    assert out.action == "" and "follow-up ready" in out.chips          # drafted: the section note says how, once
    assert "send the follow-ups" in sec.note
    assert app.note == "Applied 10 Nov · no reply (6 days)" and "draft" in app.action.lower()
    assert "applied" in sec.note.lower() and "no reply" in sec.note.lower()
    text = notify.render_text([sec], TODAY)
    assert "Applied 4 Nov" in text and "send the follow-ups" in text


def test_needs_you_rows_have_an_action_and_a_today_link(env):
    s, tr = env
    _needs(tr, "question", 7)
    _needs(tr, "injection_suspected", 3)
    secs = notify.build_sections(s, TODAY)
    (sec,) = [x for x in secs if x.key == "needs"]
    assert all(r.action for r in sec.rows)
    assert "answer" in sec.rows[1].action.lower() and "chat" in sec.rows[1].action.lower()
    assert "http://127.0.0.1:8765" in sec.note and "laptop" in sec.note
    assert "http://127.0.0.1:8765" in notify.render_text(secs, TODAY)
    s.pipeline["ui"] = {"port": 9000}
    assert "http://127.0.0.1:9000" in notify.build_digest(s, TODAY)
    summary = notify._summary(secs)
    assert "10 tasks waiting on you" in summary


def test_location_shows_the_candidate_preferred_office(env):
    s, tr = env
    s.targets["location"] = {"preferred": ["Boston MA", "Seattle WA"], "preferred_regions": ["US"], "remote_ok": True}
    p = _submitted(s, tr, 1)
    Store(s).save_posting(p.model_copy(update={"location": "San Francisco, CA; Seattle, WA; New York, NY"}))
    q = _submitted(s, tr, 2)
    Store(s).save_posting(q.model_copy(update={"location": "Austin, TX; Denver, CO"}))
    r = _submitted(s, tr, 3)
    Store(s).save_posting(r.model_copy(update={"location": "Chicago, IL", "remote": True}))
    (sec,) = [x for x in notify.build_sections(s, TODAY) if x.key == "applied"]
    loc = {r_.title: r_.location for r_ in sec.rows}
    assert loc["Role 1"] == "Seattle, WA · +2 other offices"
    assert loc["Role 2"] == "Austin, TX · +1 other office"           # nothing preferred: first one
    assert loc["Role 3"] == "Chicago, IL (remote)"


def test_city_list_without_states_shows_the_preferred_city(env):
    s, tr = env
    s.targets["location"] = {"preferred": ["New York NY"]}
    p = _job(s, tr, 1, applied="2026-11-10")
    p.location = "San Francisco, Seattle, New York"
    assert notify._place(p, s) == "New York, NY · +2 other offices"


def test_needs_you_urgent_types_first_and_every_type_has_its_own_action(env):
    from careeros.models import ACTION_TYPES
    s, tr = env
    for k in range(3):
        tr.add_action_item(f"Answer q{k}", type="question", priority="L")
    tr.add_action_item("Solve captcha", type="captcha", priority="H", due="2026-11-15")
    (sec,) = [x for x in notify.build_sections(s, TODAY) if x.key == "needs"]
    assert sec.rows[0].title == "Solve captcha"                       # overdue + high beats type order
    generic = notify._ACT["other"]
    assert all(notify._ACT.get(t, generic) != generic for t in ACTION_TYPES if t not in ("other", "follow_up", "bottleneck"))  # bottleneck: dev digest only


# ---- paste-prompts: every actionable row carries one prompt to paste into Claude; it names the job or the item
# type so Claude can look the items up and close them. Action item ids never appear in the email (user 2026-12-14).
def test_rows_carry_a_paste_prompt_with_job_and_item_lookup_not_ids(env):
    s, tr = env
    s.pipeline["follow_ups"] = {"after_days": 2}
    b = _job(s, tr, 2, applied="2026-11-04")
    _outreach(s, b, "Ann Lee", sent_at="2026-11-12", fu7="Hi again")
    a = _job(s, tr, 1, applied="2026-11-10")
    _follow_items(s, tr, a)
    _needs(tr, "question", 2)
    secs = {x.key: x for x in notify.build_sections(s, TODAY)}
    out, app = secs["follow"].rows
    assert out.prompt.startswith("career-os digest: send the 7d follow-up for Engineer 2 at Nimbus")
    assert f"(job {b.job_id})" in out.prompt and "on my yes" in out.prompt
    assert app.prompt.startswith("career-os digest: ") and f"job {a.job_id}" in app.prompt
    assert f"`careeros action list --job {a.job_id}`" in app.prompt and "only once each is resolved" in app.prompt
    (q,) = secs["needs"].rows
    assert "answer my form questions" in q.prompt and "`careeros action list --type question`" in q.prompt
    text = notify.render_text(list(secs.values()), TODAY)
    ids = [str(i["ID"]) for i in tr.list_action_items(open_only=True)]
    assert ids and not [i for i in ids if i in text or i in notify.render_html(list(secs.values()), TODAY)]
    assert f"Paste in Claude: {q.prompt}" in text
    assert q.prompt in notify.render_html(list(secs.values()), TODAY)


def test_paste_prompts_are_configurable_and_bad_templates_fall_back(env):
    s, tr = env
    _needs(tr, "question", 1)
    s.pipeline["notify"]["prompts"] = {"prefix": "cos:", "question": "do {items} now", "review": "{nope}"}
    (q,) = [x for x in notify.build_sections(s, TODAY) if x.key == "needs"][0].rows
    iid = tr.list_action_items(open_only=True)[0]["ID"]
    assert q.prompt == f"cos: do {iid} now"
    assert notify._prompt(notify.config(s), "review", items=[iid]).startswith("cos: walk me through each application")


def test_bad_template_with_items_falls_back_and_keeps_the_close_step(env):
    s, tr = env
    s.pipeline["notify"]["prompts"] = {"question": "{items} {nope}"}
    pr = notify._prompt(notify.config(s), "question", items=["a1"], group="question")
    assert pr == ("career-os digest: answer my form questions. Mark each open question action item done only once it "
                  "is resolved (`careeros action list --type question` lists them).")


def test_big_review_group_prompt_has_no_id_wall(env):
    s, tr = env
    _needs(tr, "review", 40)
    secs = notify.build_sections(s, TODAY)
    text = notify.render_text(secs, TODAY)
    assert "`careeros action list --type review`" in text
    assert not [str(i["ID"]) for i in tr.list_action_items(open_only=True) if str(i["ID"]) in text]


def test_deadline_reach_first_and_watch_rows_get_prompts(env):
    s, tr = env
    p = _scored_job(s, tr, 1, 90, closes="2026-11-19")
    tr.add_action_item("Send transcript", type="other", priority="M", due="2026-11-18", due_reason="portal closes")
    tr.add_action_item("Reach out first", type="follow_up", priority="M", detail="reach_first")
    secs = {x.key: x for x in notify.build_sections(s, TODAY)}
    assert secs["deadlines"].rows and all(r.prompt.startswith("career-os digest: ") for r in secs["deadlines"].rows)
    assert any("Send transcript" in r.prompt for r in secs["deadlines"].rows)
    assert secs["reach_first"].rows and all(r.prompt for r in secs["reach_first"].rows)
    # one item, no job: named by its text, so Claude never closes every open follow_up item
    assert 'the open follow_up action item "Reach out first"' in secs["reach_first"].rows[0].prompt
    notify._save(s, watch_pending=[p.job_id])
    (w,) = [x for x in notify.build_sections(s, TODAY) if x.key == "watch"][0].rows
    assert w.prompt.startswith("career-os digest: prepare Role 1")


def test_second_follow_up_row_when_on_and_none_when_off(env):
    """follow_ups.second_after_days: when on, the 14d nudge row keeps its "emailed" date and "follow-up ready"
    chip; when off (default), a drafted 14d text is never offered."""
    s, tr = env
    s.pipeline["follow_ups"] = {"after_days": 2, "second_after_days": 5}
    p = _job(s, tr, 1, applied="2026-12-31")
    d = {"contact": "Ann Lee", "to": "x@example.com", "sent": True, "sent_at": "2026-11-10", "followup_7d": "a",
         "followup_7d_sent_at": "2026-11-12", "followup_14d": "b"}
    (Store(s).job_dir(p.job_id) / "outreach.json").write_text(json.dumps({"drafts": [d]}))
    _follow_items(s, tr, p)
    (sec,) = [x for x in notify.build_sections(s, TODAY) if x.key == "follow"]
    assert sec.rows[0].chips == ["follow-up ready"] and "emailed Ann Lee 10 Nov" in sec.rows[0].note
    s.pipeline["follow_ups"]["second_after_days"] = 0
    tr.add_action_item("nudge", type="follow_up", job_id=p.job_id, detail="follow_up:outreach14", priority="M")
    secs = [x for x in notify.build_sections(s, TODAY) if x.key == "follow"]
    assert all("follow-up ready" not in r.chips for x in secs for r in x.rows)


def _moved(s, tr, n, company, *hist, title="SWE"):
    """A job whose status.json history is `hist` = (status, date, note) tuples; the last one is current."""
    p = Posting(company=company, title=title, ats="greenhouse", ats_job_id=f"m{n}", description_text="x",
                url=f"https://example.com/m{n}")
    st = Store(s)
    st.save_posting(p)
    history = [{"status": a, "at": f"{d}T10:00:00+00:00", "note": note} for a, d, note in hist]
    (st.job_dir(p.job_id) / "status.json").write_text(json.dumps({"status": hist[-1][0], "history": history}))
    tr.upsert_jobs([{"job_id": p.job_id, "company": company, "title": title, "status": hist[-1][0]}])
    return p


def test_moved_forward_section_first_newest_first_from_status_history(env):
    s, tr = env
    old = _moved(s, tr, 1, "Oldco", ("applied", "2026-11-01", None), ("interview", "2026-11-02", None))  # outside 7 days
    rob = _moved(s, tr, 2, "Globex", ("applied", "2026-11-10", None), ("screening", "2026-11-14", "assessment invite"))
    acme = _moved(s, tr, 3, "Acme", ("applied", "2026-11-10", None), ("interview", "2026-11-15", "recruiter call"))
    _moved(s, tr, 4, "Gone", ("applied", "2026-11-10", None), ("interview", "2026-11-12", None),
           ("rejected", "2026-11-15", None))                                             # rejected after: never listed
    _moved(s, tr, 5, "Conf", ("applied", "2026-11-15", "confirmation"))                  # confirmation only
    tr.add_action_item("Complete the Globex assessment", type="other", job_id=rob.job_id, priority="H",
                       due="2026-12-08", due_reason="assessment due")
    tr.add_action_item("Upload transcript", type="other", priority="H")
    secs = notify.build_sections(s, TODAY)
    assert secs[0].key == "moved" and secs[0].heading == "You moved forward"
    rows = secs[0].rows
    assert [r.company for r in rows] == ["Acme", "Globex"]
    assert rows[1].url == "https://example.com/m2" and "assessment" in " ".join(rows[1].chips)
    assert "Complete the Globex assessment" in rows[1].note and "due Tue 8 Dec" in rows[1].when
    assert "interview" in " ".join(rows[0].chips) and "Sent 15 Nov" in rows[0].when
    body = notify.build_digest(s, TODAY)
    assert body.index("You moved forward") < body.index("Needs you")
    assert "Oldco" not in body.split("You moved forward")[1].split("\n\n")[0] and old
    assert acme


def test_moved_forward_days_config(env):
    s, tr = env
    _moved(s, tr, 1, "Acme", ("applied", "2026-11-01", None), ("offer", "2026-11-06", None))
    assert not any(x.key == "moved" for x in notify.build_sections(s, TODAY))           # default 7 days
    s.pipeline["notify"]["moved_forward_days"] = 14
    assert notify.config(s)["moved_forward_days"] == 14
    assert notify.build_sections(s, TODAY)[0].key == "moved"


def test_subject_leads_with_next_round(env):
    s, tr = env
    rob = _moved(s, tr, 1, "Globex", ("applied", "2026-11-10", None), ("screening", "2026-11-14", "assessment invite"))
    tr.add_action_item("Complete the assessment", type="other", job_id=rob.job_id, priority="H", due="2026-12-08")
    _scored_job(s, tr, 9, 80)
    assert notify.subject_for(notify.build_sections(s, TODAY)) == "career-os · Jobs: Next round: Globex assessment due Dec 8"
    _moved(s, tr, 2, "Acme", ("applied", "2026-11-10", None), ("interview", "2026-11-15", None))
    assert notify.subject_for(notify.build_sections(s, TODAY)) == "career-os · Jobs: Next round at 2 companies"


def test_subject_next_round_without_deadline_names_stage(env):
    s, tr = env
    _moved(s, tr, 1, "Acme", ("applied", "2026-11-10", None), ("interview", "2026-11-15", None))
    assert notify.subject_for(notify.build_sections(s, TODAY)) == "career-os · Jobs: Next round: Acme interview"


def test_moved_row_ignores_actions_created_before_the_move(env, monkeypatch):
    s, tr = env
    rob = _moved(s, tr, 1, "Globex", ("applied", "2026-11-10", None), ("screening", "2026-11-14", "assessment invite"))
    old = tr.add_action_item("Review before submitting", type="review", job_id=rob.job_id, priority="H",
                             due="2026-11-11")
    tr.add_action_item("Complete the assessment", type="other", job_id=rob.job_id, priority="H", due="2026-12-08")
    real = notify.Tracker.list_action_items

    def aged(self, *a, **kw):  # the review item predates the move to screening
        return [{**i, "Created": "2026-11-10 09:00:00"} if i.get("ID") == old else i for i in real(self, *a, **kw)]

    monkeypatch.setattr(notify.Tracker, "list_action_items", aged)
    (sec,) = [x for x in notify.build_sections(s, TODAY) if x.key == "moved"]
    assert "Complete the assessment" in sec.rows[0].note and "due Tue 8 Dec" in sec.rows[0].when
    assert sec.subject == "Next round: Globex assessment due Dec 8"


def test_day_reads_utc_timestamp_as_local_date():
    """status.json `at` is UTC; the digest compares with the local date, so 01:00Z must become the local day."""
    from datetime import datetime

    from careeros.notify import _day

    v = "2026-12-02T01:00:00+00:00"
    assert _day(v) == datetime.fromisoformat(v).astimezone().date()
    assert _day("2026-12-01") == datetime(2026, 12, 1).date()


def test_action_due_date_taken_from_text_when_not_given(env):
    """Globex 2026-12-01: the assessment item said 'Due Tue 2026-12-08' only in its text, so no digest ever showed it."""
    from careeros.tracker import add_action

    s, tr = env
    add_action(s, "Globex assessments, Due Tue 2026-12-08 10:00 PT", type="review", priority="H")
    add_action(s, "No date here", type="review", priority="H")
    due = {i["What to do"][:2]: i["Due"] for i in tr.list_action_items()}
    assert str(due["Gl"])[:10] == "2026-12-08" and not due["No"]


def test_high_priority_deadline_shows_every_day_until_due_and_names_subject(env):
    s, tr = env
    s.pipeline["notify"]["deadline_days"] = 7
    tr.add_action_item("Globex assessments", type="review", priority="H", due="2026-12-01", due_reason="assessment due")
    tr.add_action_item("Low task far out", type="other", priority="M", due="2026-12-01")
    secs = notify.build_sections(s, TODAY)                   # 15 days out: outside the 7-day window
    rows = next(x for x in secs if x.key == "deadlines").rows
    assert [r.title for r in rows] == ["Globex assessments"]
    assert notify.subject_for(secs) == "career-os · Jobs: Due in 15 days: Globex assessments"


def test_urgent_email_once_per_high_priority_deadline(env):
    s, tr = env
    tr.add_action_item("Globex assessments", type="review", priority="H", due="2026-11-20", due_reason="assessment due")
    tr.add_action_item("Medium thing", type="other", priority="M", due="2026-11-20")
    snd, kc = FakeSender(), lambda e: "pw"
    assert notify.deadline_urgents(s, TODAY, sender=snd, keychain=kc) == ["sent"]
    assert notify.deadline_urgents(s, TODAY, sender=snd, keychain=kc) == ["already_sent"]
    assert [m[1] for m in snd.sent] == ["career-os · Jobs · Urgent: Due in 4 days: Globex assessments"]


def test_two_high_priority_items_same_day_and_cap_keeps_them(env):
    s, tr = env
    s.pipeline["notify"]["section_max"] = 2
    for n in range(3):
        _scored_job(s, tr, 10 + n, 70, closes="2026-11-18")
    tr.add_action_item("Assessment A", type="review", priority="H", due="2026-12-10")
    tr.add_action_item("Assessment B", type="review", priority="H", due="2026-12-10")
    rows = next(x for x in notify.build_sections(s, TODAY) if x.key == "deadlines").rows
    assert {r.title for r in rows} == {"Assessment A", "Assessment B"}


def test_text_date_needs_a_due_word_and_overdue_gets_no_urgent(env):
    from careeros.tracker import add_action

    s, tr = env
    add_action(s, "Applied 2026-11-14, check status", type="review", priority="H")
    assert not tr.list_action_items()[0]["Due"]
    tr.add_action_item("Old assessment", type="review", priority="H", due="2026-11-10")
    assert notify.deadline_urgents(s, TODAY, sender=FakeSender(), keychain=lambda e: "pw") == []


def test_urgent_email_has_html_with_a_button_for_the_link(env):
    s, _ = env
    snd = FakeSender()
    body = "Role at Nimbus\nFit: 91\nhttps://example.com/job/1\n\nApply today."
    assert notify.send_urgent(s, "job:1", "Fresh: Role at Nimbus (fit 91)", body, sender=snd, keychain=lambda e: "pw") == "sent"
    assert 'href="https://example.com/job/1"' in snd.html
    assert "Apply today." in snd.html and snd.sent[0][2] == body                    # plain-text part unchanged


def test_digest_opens_with_start_here_top_three_from_the_most_urgent_sections():
    S, R = notify.Section, notify.Row
    secs = [S("follow", "Follow up", [R("f1", prompt="p-f1"), R("f2")]), S("applied", "Applied for you", [R("a1"), R("a2")]),
            S("needs", "Needs you", [R("n1")]), S("moved", "You moved forward", [R("m1", prompt="p-m1")])]
    secs = [secs[3], *secs[:3]]
    assert [r.title for r in notify.start_here(secs)] == ["m1", "f1", "n1"]   # one per section first, most urgent first
    text = notify.render_text(secs, TODAY)
    assert text.index("Start here") < text.index("You moved forward") and "1. m1" in text and "p-m1" in text
    html = notify.render_html(secs, TODAY)
    assert html.index("Start here") < html.index("You moved forward")
    assert notify.start_here([S("needs", "Needs you", [R("n1"), R("n2")])])[0].title == "n1"


def test_when_line_shows_sent_and_due_with_days_left_or_late():
    t = date(2026, 12, 2)
    assert notify._when(date(2026, 12, 1), date(2026, 12, 8), t) == "Sent 1 Dec (1 day ago) · due Tue 8 Dec (6 days left)"
    assert notify._when(date(2026, 11, 20), date(2026, 11, 30), t) == "Sent 20 Nov (12 days ago) · due Mon 30 Nov (2 days late)"
    assert notify._when(t, None, t) == "Sent 2 Dec (today) · no due date recorded"
    r = notify.Row("m1", when="Sent 2 Dec (today) · no due date recorded")
    secs = [notify.Section("moved", "You moved forward", [r])]
    assert "no due date recorded" in notify.render_text(secs, t).split("You moved forward")[0]   # in Start here
    assert "no due date recorded" in notify.render_html(secs, t)


def test_deadline_urgent_body_has_the_sent_and_due_line_and_one_sentence_per_line(env):
    s, tr = env
    tr.add_action_item("Globex assessments (one set): Puzzles 25m. Due Tue 8 Dec. Practice: sample set.", type="other",
                       priority="H", due="2026-11-20")
    snd = FakeSender()
    notify.deadline_urgents(s, TODAY, sender=snd, keychain=lambda e: "pw")
    subj, body = snd.sent[0][1], snd.sent[0][2]
    assert subj == "career-os · Jobs · Urgent: Due in 4 days: Globex assessments" and "due Fri 20 Nov (4 days left)" in body
    assert "Puzzles 25m.\n   Due Tue 8 Dec.\n   Practice: sample set." in body and "4 days left" in snd.html


def test_all_pending_next_steps_go_in_one_email_and_only_when_one_is_new(env):
    s, tr = env
    a = _scored_job(s, tr, 1, 80, status="screening")
    b = _scored_job(s, tr, 2, 80, status="screening")
    tr.add_action_item("Assessment A.", type="review", priority="H", job_id=a.job_id, due="2026-11-20")
    tr.add_action_item("Assessment B, no deadline.", type="review", priority="H", job_id=b.job_id)
    snd, kc = FakeSender(), lambda e: "pw"
    assert notify.deadline_urgents(s, TODAY, sender=snd, keychain=kc) == ["sent"]
    assert notify.deadline_urgents(s, TODAY, sender=snd, keychain=kc) == ["already_sent"]
    assert len(snd.sent) == 1 and snd.sent[0][1] == "career-os · Jobs · Urgent: 2 next steps: Co1 Nov 20, Co2"
    assert snd.html.count(f'href="{a.url}"') == 1 and snd.html.count(f'href="{b.url}"') == 1   # each role linked once
    c = _scored_job(s, tr, 3, 80, status="interview")
    tr.add_action_item("Interview prep.", type="review", priority="H", job_id=c.job_id, due="2026-11-25")
    assert notify.deadline_urgents(s, TODAY, sender=snd, keychain=kc) == ["sent"]
    assert len(snd.sent) == 2 and snd.sent[1][1].startswith("career-os · Jobs · Urgent: 3 next steps")   # one email lists all three


def test_job_urgent_links_the_role_once_and_digest_links_each_role_once(env):
    s, _ = env
    snd = FakeSender()
    notify.send_urgent(s, "job:1", "Apply early: Nimbus (fit 91)", "Role at Nimbus\nFit: 91\nhttps://example.com/j1",
                       sender=snd, keychain=lambda e: "pw")
    assert snd.html.count('href="https://example.com/j1"') == 1 and ">Role at Nimbus</a>" in snd.html
    r = notify.Row("SWE", company="Nimbus", url="https://example.com/j2")
    html = notify.render_html([notify.Section("reach", "Reach out", [r])], TODAY)
    assert html.count('href="https://example.com/j2"') == 1 and html.index("Start here") < html.index("example.com/j2")


def test_next_round_item_with_no_deadline_still_gets_one_urgent_email(env):
    s, tr = env
    p = _scored_job(s, tr, 1, 80, status="screening")
    tr.add_action_item("Assessment from Co1: cognitive test (15 min), no deadline stated.", type="review", priority="H",
                       job_id=p.job_id)
    tr.add_action_item("Unrelated, no job", type="other", priority="H")     # not a next round: no email
    snd, kc = FakeSender(), lambda e: "pw"
    assert notify.deadline_urgents(s, TODAY, sender=snd, keychain=kc) == ["sent"]
    assert notify.deadline_urgents(s, TODAY, sender=snd, keychain=kc) == ["already_sent"]
    assert snd.sent[0][1] == "career-os · Jobs · Urgent: Next step at Co1: no deadline given"
    assert "no due date recorded" in snd.sent[0][2]


def test_pending_steps_email_again_every_morning_after_send_at_until_done(env):
    """User 2026-12-05: the assessment email came once; they want it every morning until the due date."""
    s, tr = env
    tr.add_action_item("Globex assessments", type="review", priority="H", due="2026-11-20")
    snd, kc = FakeSender(), lambda e: "pw"
    assert notify.deadline_urgents(s, TODAY, sender=snd, keychain=kc, hm="09:00") == ["sent"]       # new: at once
    assert notify.deadline_urgents(s, TODAY, sender=snd, keychain=kc, hm="10:00") == ["already_sent"]
    nxt = date(2026, 11, 17)
    assert notify.deadline_urgents(s, nxt, sender=snd, keychain=kc, hm="07:00") == ["already_sent"]  # before send_at
    assert notify.deadline_urgents(s, nxt, sender=snd, keychain=kc, hm="08:05") == ["sent"]
    assert notify.deadline_urgents(s, nxt, sender=snd, keychain=kc, hm="12:00") == ["already_sent"]
    assert len(snd.sent) == 2 and snd.sent[1][1] == snd.sent[0][1].replace("4 days", "3 days")
    tr.mark_action_done(tr.list_action_items()[0]["ID"])
    assert notify.deadline_urgents(s, date(2026, 11, 18), sender=snd, keychain=kc, hm="09:00") == []


def test_paste_the_posting_text_tasks_are_not_called_applications_ready_for_review(env):
    """Gap 5 / PR 283: alert-imported jobs have no text; their `review` Action Items ask for it. Name them for that."""
    s, tr = env
    for n in range(1, 4):
        p = _scored_job(s, tr, n, 80, status="needs_review")
        tr.add_action_item(f"Paste the posting text for Engineer at Co{n}, then run: careeros job describe {p.job_id}",
                           type="review", job_id=p.job_id, priority="M")
    p = _scored_job(s, tr, 9, 80, status="needs_review")
    tr.add_action_item("Review and submit", type="review", job_id=p.job_id, priority="M")
    (sec,) = [x for x in notify.build_sections(s, TODAY) if x.key == "needs"]
    titles = [r.title for r in sec.rows]
    assert "3 postings need their text pasted: Co1, Co2, Co3" in titles
    assert any(t.startswith("Review and submit") or t.startswith("1 application") for t in titles)
    assert not any(t.startswith("4 applications ready") for t in titles)
