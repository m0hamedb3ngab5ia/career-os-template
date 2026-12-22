"""Apply-pipeline telemetry + developer digest. Fake sender + fake keychain: no network, no `security`."""
from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from careeros import telemetry
from careeros.models import Posting
from careeros.store import Store
from careeros.tracker import Tracker

pytestmark = pytest.mark.unit

TODAY = date(2026, 11, 28)


def _plan(ats="greenhouse"):
    return {"ats": ats, "fields": [
        {"field_id": "first_name", "label": "First Name", "type": "input_text", "value": "Ada", "source": "profile"},
        {"field_id": "race", "label": "Race", "type": "multi_value_single_select", "value": None, "source": "pause:eeo"},
        {"field_id": "q1", "label": "Why us?", "type": "textarea", "value": "secret essay", "source": "ai_draft"},
    ]}


def test_fill_record_keeps_labels_and_types_never_values():
    summary = {"filled": 1, "failed": [{"field_id": "race", "label": "Race", "error": "read-back mismatch"}],
               "skipped": ["Why us?", "School (not on this form)"], "fill_s": 4.2,
               "empty_required": ["Veteran Status"]}
    rec = telemetry.fill_record("j1", _plan(), summary=summary, exit_code=1, total_s=6.0,
                                at="2026-11-28T10:00:00")
    assert rec["ats"] == "greenhouse" and rec["exit"] == 1 and rec["fill_s"] == 4.2 and rec["total_s"] == 6.0
    assert rec["failed"] == [{"label": "Race", "type": "multi_value_single_select", "error": "read-back mismatch"}]
    assert rec["not_on_form"] == ["School"] and rec["skipped"] == ["Why us?"]
    assert rec["empty_required"] == ["Veteran Status"]
    assert "Ada" not in json.dumps(rec) and "secret essay" not in json.dumps(rec)


def test_fill_record_parses_refusals_into_kind_and_label():
    rec = telemetry.fill_record("j1", _plan(), refusals=["needs input (required): Military status",
                                                         "unreviewed AI draft: Why us?",
                                                         "unanswered (pause:eeo): Race"], exit_code=2, total_s=0.1)
    assert rec["refusals"] == [{"kind": "needs input (required)", "label": "Military status"},
                               {"kind": "unreviewed AI draft", "label": "Why us?"},
                               {"kind": "unanswered (pause:eeo)", "label": "Race"}]
    assert rec["filled"] == 0 and rec["fill_s"] is None


def test_error_strings_are_trimmed_to_one_short_line():
    summary = {"filled": 0, "failed": [{"label": "Race", "error": "Timeout 10000ms exceeded.\n  value=Ada"}],
               "skipped": [], "fill_s": 1}
    rec = telemetry.fill_record("j1", _plan(), summary=summary, exit_code=1, total_s=1)
    assert rec["failed"][0]["error"] == "timeout"   # error class only: an error line can quote a typed value


def test_append_and_load_round_trip_plus_legacy_fill_summary(settings):
    store = Store(settings)
    telemetry.append(settings, telemetry.fill_record("j1", _plan(), refusals=["unreviewed AI draft: Why us?"],
                                                     exit_code=2, total_s=0.1))
    jd = store.job_dir("old")
    jd.mkdir(parents=True)
    (jd / "fill_plan.json").write_text(json.dumps(_plan("ashby")))
    (jd / "fill_summary.json").write_text(json.dumps({"filled": 3, "failed": [], "skipped": [], "fill_s": 9.0,
                                                      "empty_required": ["Disability"]}))
    recs = telemetry.load_fills(settings)
    assert [r["job_id"] for r in recs] == ["j1", "old"]
    assert recs[1]["ats"] == "ashby" and recs[1]["exit"] is None and recs[1]["empty_required"] == ["Disability"]


def test_reason_code_from_status_notes():
    assert telemetry.reason("company_cap: score-job (run 20261014-214)") == ("company_cap", "")
    assert telemetry.reason("qa fail: relevance=6 (no production ML)") == ("qa fail", "relevance")
    assert telemetry.reason("prefilter: yoe_gt_2 (run 2026)") == ("prefilter", "yoe_gt_2")
    assert telemetry.reason("stale: posted >14 days, scored under pre") == ("stale", "")
    assert telemetry.reason("") == ("(no note)", "")


def _job(s, n, status, note, company="Nimbus"):
    p = Posting(company=company, title=f"Engineer {n}", ats="greenhouse", ats_job_id=str(n),
                description_text="x", url=f"https://example.com/{n}")
    st = Store(s)
    st.save_posting(p)
    st.set_status(p.job_id, status, note)
    return p.job_id


def test_pipeline_stops_only_jobs_that_stopped(settings):
    _job(settings, 1, "skipped", "company_cap: score-job (run 1)")
    _job(settings, 2, "needs_review", "qa fail: relevance=5 (coverage 0.25)")
    _job(settings, 3, "applied", "submitted by user")
    stops = telemetry.pipeline_stops(Store(settings))
    assert sorted((x["status"], x["reason"], x["detail"]) for x in stops) == [
        ("needs_review", "qa fail", "relevance"), ("skipped", "company_cap", "")]


def _fill(job, at, **kw):
    return {"job_id": job, "at": at, "ats": kw.pop("ats", "greenhouse"), "exit": 0, "failed": [], "skipped": [],
            "not_on_form": [], "empty_required": [], "refusals": [], "filled": 3, "fill_s": 5.0, **kw}


def test_bottlenecks_group_across_jobs_rank_and_suggest_a_fix():
    fills = [_fill("a", "2026-11-27", empty_required=["Veteran Status"]),
             _fill("b", "2026-11-26", empty_required=["veteran status "]),
             _fill("b", "2026-11-26", empty_required=["Veteran Status"]),        # same job twice counts once
             _fill("c", "2026-11-10", refusals=[{"kind": "needs input (required)", "label": "Pronouns"}])]
    stops = [{"job_id": "x", "status": "skipped", "reason": "company_cap", "detail": "", "at": "2026-11-27"},
             {"job_id": "y", "status": "skipped", "reason": "company_cap", "detail": "", "at": "2026-11-27"},
             {"job_id": "z", "status": "skipped", "reason": "company_cap", "detail": "", "at": "2026-11-01"}]
    top = telemetry.bottlenecks(fills, stops, [], TODAY)
    assert [(b["kind"], b["label"], b["jobs"]) for b in top] == [
        ("stop", "skipped: company_cap", 3), ("empty_required", "veteran status", 2),
        ("needs input (required)", "pronouns", 1)]
    vet = top[1]
    assert vet["ats"] == ["greenhouse"] and vet["recent"] == 2 and vet["prior"] == 0
    assert "react-select" in vet["fix"] or "plan" in vet["fix"]
    assert "learn answer" in top[2]["fix"]


def test_open_action_items_count_as_waiting_on_you():
    items = [{"Type": "question", "JobID": "a"}, {"Type": "question", "JobID": "b"}, {"Type": "bottleneck", "JobID": ""}]
    (b,) = telemetry.bottlenecks([], [], items, TODAY)
    assert (b["kind"], b["label"], b["jobs"]) == ("waiting", "question", 2)   # our own bottleneck items never feed back


def test_analyze_raises_deduped_items_only_after_sample_size(settings):
    Tracker(settings=settings).init()
    settings.pipeline["telemetry"] = {"sample_size": 2, "min_jobs": 2}
    rec = lambda j: telemetry.append(settings, {**_fill(j, "2026-11-27"), "empty_required": ["Veteran Status"]})
    rec("a")
    assert telemetry.maybe_analyze(settings, TODAY) is None              # 1 new sample < 2
    rec("b")
    raised = telemetry.maybe_analyze(settings, TODAY)
    assert len(raised) == 1
    assert telemetry.maybe_analyze(settings, TODAY) is None              # no new samples since
    rec("c"), rec("d")
    telemetry.maybe_analyze(settings, TODAY)
    items = [i for i in Tracker(settings=settings).list_action_items() if i["Type"] == "bottleneck"]
    assert len(items) == 1 and "veteran status" in items[0]["What to do"]   # deduped across analyses


def test_digest_text_names_bottleneck_count_trend_and_fix(settings):
    Tracker(settings=settings).init()
    for j in ("a", "b"):
        telemetry.append(settings, {**_fill(j, "2026-11-27"), "empty_required": ["Veteran Status"]})
    _job(settings, 9, "skipped", "company_cap: score-job (run 1)")
    subject, body = telemetry.digest(settings, TODAY)
    assert subject.startswith("career-os · Telemetry:")
    assert "veteran status" in body and "2 jobs" in body and "Fix:" in body
    assert "Fill health" in body and "fills: 2" in body and "company_cap" in body


def test_dev_digest_sends_on_its_own_cadence(settings):
    Tracker(settings=settings).init()
    settings.pipeline["notify"] = {"enabled": True, "email": "me@example.com", "send_at": "08:00"}
    settings.pipeline["telemetry"] = {"digest": "weekly", "weekly_day": "sat"}
    telemetry.append(settings, {**_fill("a", "2026-11-27"), "empty_required": ["Veteran Status"]})
    sent = []
    send = lambda c, subj, body, pw, html=None: sent.append(subj)
    now = datetime(2026, 11, 28, 9, 0)                                    # a Saturday
    assert telemetry.maybe_send_dev_digest(settings, now, sender=send, keychain=lambda e: "pw") == "sent"
    assert telemetry.maybe_send_dev_digest(settings, now, sender=send, keychain=lambda e: "pw") == "already_sent"
    assert telemetry.maybe_send_dev_digest(settings, datetime(2026, 11, 30, 9), sender=send,
                                           keychain=lambda e: "pw") == "not_today"
    assert len(sent) == 1 and sent[0].startswith("career-os · Telemetry:")


def test_dev_digest_off_by_default(settings):
    settings.pipeline["notify"] = {"enabled": True, "email": "me@example.com"}
    assert telemetry.maybe_send_dev_digest(settings, datetime(2026, 11, 28, 9), sender=lambda *a, **k: None,
                                           keychain=lambda e: "pw") == "disabled"


def test_failed_run_attempts_count_as_stops(settings):
    from careeros.runs.store import RunStore

    rs = RunStore(settings)
    for rid, outcome in (("r1", "auth_required"), ("r2", "ok")):
        rs.run_dir(rid).mkdir(parents=True)
        (rs.run_dir(rid) / "run.json").write_text(json.dumps({"id": rid, "kind": "inbox_sync"}))
        rs.save_attempt(rid, {"n": 1, "job_id": "j9", "stage": "inbox_sync", "outcome": outcome,
                              "ended_at": "2026-11-27T10:00:00"})
    (x,) = telemetry.run_stops(settings)
    assert (x["status"], x["reason"], x["job_id"]) == ("run inbox_sync", "auth_required", "j9")


def test_legacy_records_never_count_in_trend():
    fills = [{**_fill("a", "2026-11-27", empty_required=["Disability"]), "legacy": True}]
    (b,) = telemetry.bottlenecks(fills, [], [], TODAY)
    assert b["jobs"] == 1 and b["recent"] == 0 and b["prior"] == 0


def test_candidate_digest_leaves_bottleneck_items_out(settings):
    from careeros import notify

    Tracker(settings=settings).init()
    settings.pipeline["notify"] = {"enabled": True, "email": "me@example.com"}
    from careeros.tracker import add_action
    add_action(settings, "bottleneck: empty_required 'x' in 2 jobs", "bottleneck")
    assert "bottleneck" not in notify.render_text(notify.build_sections(settings, TODAY), TODAY)


def test_blockers_rank_above_benign_not_on_form_noise():
    fills = [_fill(j, "2026-11-27", not_on_form=["Gender"]) for j in "abcde"] + \
            [_fill("f", "2026-11-27", empty_required=["Veteran Status"])]
    top = telemetry.bottlenecks(fills, [], [], TODAY)
    assert [b["kind"] for b in top] == ["empty_required", "not_on_form"]


def test_waiting_items_trend_by_created_date():
    items = [{"Type": "question", "JobID": "a", "Created": "2026-11-01 10:00:00"}]
    (b,) = telemetry.bottlenecks([], [], items, TODAY)
    assert b["recent"] == 0 and b["prior"] == 0


def test_empty_consent_style_field_gets_its_own_fix_and_long_labels_are_cut():
    fills = [_fill("a", "2026-11-27", empty_required=["Privacy policy acknowledgement " + "x" * 200])]
    (b,) = telemetry.bottlenecks(fills, [], [], TODAY)
    assert "consent" in b["fix"] and len(b["label"]) <= 90


def test_tick_reports_the_dev_digest_status(settings):
    from careeros.runs import tick

    Tracker(settings=settings).init()
    out: dict = {}
    tick._notify(settings, out, lambda m: None, datetime(2026, 11, 28, 9).astimezone())
    assert out["dev_digest"] == "disabled"                                # telemetry.digest defaults to off


def test_done_bottleneck_comes_back_only_when_it_recurs(settings):
    tr = Tracker(settings=settings)
    tr.init()
    settings.pipeline["telemetry"] = {"sample_size": 2, "min_jobs": 2}
    rec = lambda j, lb="Veteran Status": telemetry.append(settings, {**_fill(j, "2026-11-27"), "empty_required": [lb]})
    rec("a"), rec("b")
    telemetry.maybe_analyze(settings, TODAY)
    (it,) = [i for i in tr.list_action_items() if i["Type"] == "bottleneck"]
    tr.mark_action_done(it["ID"])
    rec("c", "Other"), rec("d", "Other")                                  # 2 new fills, the old problem did not recur
    telemetry.maybe_analyze(settings, TODAY)
    assert not [i for i in tr.list_action_items() if "veteran" in i["What to do"]]
    rec("e"), rec("f")                                                    # it hits 2 more jobs: raise it again
    telemetry.maybe_analyze(settings, TODAY)
    assert len([i for i in tr.list_action_items() if "veteran" in i["What to do"]]) == 1


def test_clean_run_stops_are_not_blockers(settings):
    from careeros.runs.store import RunStore

    rs = RunStore(settings)
    for rid, outcome in (("r1", "time_budget"), ("r2", "cancelled")):
        rs.run_dir(rid).mkdir(parents=True)
        (rs.run_dir(rid) / "run.json").write_text(json.dumps({"id": rid}))
        rs.save_attempt(rid, {"n": 1, "job_id": "j9", "stage": "score", "outcome": outcome})
    assert telemetry.run_stops(settings) == []


def test_every_kind_has_a_fix_even_unknown_ones():
    fills = [_fill("a", "2026-11-27", refusals=[{"kind": "fill crashed", "label": "TimeoutError"},
                                                {"kind": "something new", "label": "x"}])]
    assert all(b["fix"] for b in telemetry.bottlenecks(fills, [], [], TODAY))


def test_trend_windows_are_seven_days_each():
    fills = [_fill("a", "2026-11-21", empty_required=["X"]), _fill("b", "2026-11-22", empty_required=["X"])]
    (b,) = telemetry.bottlenecks(fills, [], [], TODAY)
    assert (b["recent"], b["prior"]) == (1, 1)                            # 11-22..11-28 vs 11-15..11-21


def test_dev_digest_leads_with_a_verdict_groups_same_fix_and_sends_html(settings):
    Tracker(settings=settings).init()
    settings.pipeline["notify"] = {"enabled": True, "email": "me@example.com", "send_at": "08:00"}
    settings.pipeline["telemetry"] = {"digest": "daily"}
    for j in ("a", "b"):
        telemetry.append(settings, {**_fill(j, "2026-11-27"), "empty_required": ["Veteran Status", "Disability"]})
    subject, body = telemetry.digest(settings, TODAY)
    first = next(x for x in body.splitlines() if "problem" in x.lower())   # the funnel block comes first (gap 5)
    assert "career-os developer digest" not in first   # a verdict, not a title
    assert "2 required questions left empty" in body and "disability" in body and "veteran status" in body
    assert body.count("Fix:") == 1                                                       # one row per shared fix
    got = {}
    send = lambda c, subj, b, pw, html=None: got.update(subj=subj, html=html)  # noqa: E731
    assert telemetry.maybe_send_dev_digest(settings, datetime(2026, 11, 28, 9), sender=send, keychain=lambda e: "pw") == "sent"
    assert got["html"] and "Fix first" in got["html"] and "form fills" in got["html"]
    assert "Fill health" not in got["html"] and "careeros telemetry digest" in got["html"]   # short: details stay in the CLI
    subj, text, _html = telemetry.digest_email(settings, TODAY)
    assert len(text.splitlines()) <= 15 and "Fix first" in text and "Fill health" not in text and len(subj) <= 58   # 23-char filter prefix + 35-char head


def test_email_names_stuck_jobs_and_keeps_ids_in_one_list_at_the_bottom(settings, monkeypatch):
    """User 2026-12-14: no raw id walls. Problems name the job (company, title); ids only in a list at the end."""
    from careeros import retro
    Tracker(settings=settings).init()
    jid = _job(settings, 7, "applied", "submitted")
    real = retro.compute
    monkeypatch.setattr(retro, "compute", lambda s, t: (lambda m: {**m, "submit_problems": {
        **m["submit_problems"], "clicked_not_submitted": [jid]}})(real(s, t)))
    subject, text, html = telemetry.digest_email(settings, TODAY)
    assert subject.startswith("career-os · Telemetry: ")
    assert "Nimbus" in text and "Engineer 7" in text
    head, _, tail = text.partition("Job ids")
    assert jid not in head and jid in tail
    assert html.rindex(jid) > html.index("Job ids")


def test_freelance_feed_stats_go_to_telemetry(settings, tmp_path):
    from careeros import freelance as fl
    settings.root = tmp_path   # the shared fixture's root is examples/: never write there
    Tracker(settings=settings).init()
    fl.save_stats(settings, TODAY, {"low fit": 4}, ["feed remoteok failed: timeout"])
    _s, text, html = telemetry.digest_email(settings, TODAY)
    assert "low fit: 4" in text and "feed remoteok failed" in text and "low fit: 4" in html
