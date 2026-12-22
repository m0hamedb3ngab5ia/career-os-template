"""Gap 6: a prepared job never sits stuck with no retry scheduled and no Action Item (runs/stuck.py)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from careeros.store import Store
from careeros.tracker import Tracker, add_action

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)


def job(settings, jid, status="needs_review", note=None, qa=True, essays=0, session=None, company="Fictional Co",
        posted=None):
    st = Store(settings)
    st._write(jid, "posting.json", {"company": company, "title": "Backend Software Engineer", "ats": "greenhouse",
                                    "ats_job_id": jid, "url": f"https://boards.greenhouse.io/x/jobs/{jid}",
                                    "posted_at": posted or datetime.now(timezone.utc).isoformat(),
                                    "description_text": "build apis " * 50})
    st._write(jid, "score.json", {"job_id": jid, "fit": 80, "tier": "C", "decision": "prepare"})
    st._write(jid, "prepare.json", {"qa_pass": qa})
    st._write(jid, "answers.json", [{"question": f"essay {i}", "answer": "draft", "needs_review": True}
                                    for i in range(essays)])
    if session is not None:
        st._write(jid, "apply_session.json", session)
    st.set_status(jid, status, note)
    return jid


def open_items(settings, jid):
    return [i for i in Tracker(settings=settings).list_action_items(open_only=True) if i.get("JobID") == jid]


def sweep(settings, now=NOW):
    from careeros.runs.stuck import sweep as _sweep
    return _sweep(settings, now=now)


# --- class 1: mechanical -> retried automatically, with a cap and backoff -------------------------------------------

def test_mechanical_needs_review_is_requeued_with_a_count(settings):
    job(settings, "mech", note="qa pass tier C; new category review swe_platform")
    out = sweep(settings)
    assert out["requeued"] == ["mech"]
    assert Store(settings).get_status("mech") == "queued"
    assert open_items(settings, "mech") == []


def test_apply_stall_is_requeued_and_its_hand_off_item_closed(settings):
    job(settings, "stall", note="blocker: apply stalled: no output 20 min", session={"outcome": "failed"})
    add_action(settings, "Apply stalled on this job: open the page and finish it by hand", "review", job_id="stall",
               detail="careeros run r1: /apply-job stalled (no output); session log x")
    assert sweep(settings)["requeued"] == ["stall"]
    assert open_items(settings, "stall") == []


def test_retry_waits_for_backoff_then_stops_at_the_cap_with_one_action_item(settings):
    settings.pipeline = {**settings.pipeline, "runs": {**(settings.pipeline.get("runs") or {}),
                                                       "stuck": {"max_retries": 2, "backoff_hours": 10}}}
    st = Store(settings)
    job(settings, "loop", note=None)
    assert sweep(settings)["requeued"] == ["loop"]
    st.set_status("loop", "needs_review", None)              # the retry got stuck the same way
    assert sweep(settings, NOW + timedelta(hours=5))["requeued"] == []          # backoff: 10 h after the 1st
    assert sweep(settings, NOW + timedelta(hours=11))["requeued"] == ["loop"]
    st.set_status("loop", "needs_review", None)
    later = NOW + timedelta(days=3)
    out = sweep(settings, later)
    assert out["requeued"] == [] and out["action_items"] == ["loop"]
    sweep(settings, later + timedelta(days=1))
    items = open_items(settings, "loop")
    assert len(items) == 1 and "2 times" in items[0]["What to do"]
    assert st.get_status("loop") == "needs_review"


# --- class 2: waits on the user -> never requeued, exactly one Action Item naming the decision ------------------------

@pytest.mark.parametrize("kw,expect", [
    (dict(essays=2), "approve"),
    (dict(qa=False, note="qa fail: relevance=5"), "QA"),
    (dict(note="apply stopped: required freeform salary min/max", session={"outcome": "needs_review"}), "salary"),
    (dict(note="blocker: JobScore AGREE interstitial (attestation)", session={"outcome": "needs_review"}), "attestation"),
    (dict(note="validation: visa unanswered", session={"outcome": "needs_review", "submit_clicked": True}), "clicked"),
])
def test_user_decision_gets_exactly_one_item_and_no_requeue(settings, kw, expect):
    job(settings, "u", **kw)
    sweep(settings)
    sweep(settings, NOW + timedelta(days=1))
    assert Store(settings).get_status("u") == "needs_review"
    items = open_items(settings, "u")
    assert len(items) == 1 and expect.lower() in (items[0]["What to do"] + items[0].get("Detail", "")).lower()


def test_existing_decision_item_is_not_doubled_but_a_referral_ask_does_not_count(settings):
    job(settings, "has", qa=False, note="qa fail")
    add_action(settings, "qa_failed_twice: apply anyway or skip", "qa_fail", job_id="has")
    job(settings, "ref", qa=False, note="qa fail")
    add_action(settings, "Screenshot the connections list", "referral", job_id="ref")
    sweep(settings)
    assert len(open_items(settings, "has")) == 1
    assert sorted(i["Type"] for i in open_items(settings, "ref")) == ["qa_fail", "referral"]


def test_queued_job_the_apply_filter_leaves_out_gets_an_item(settings):
    settings.targets = {**settings.targets, "scout": {**(settings.targets.get("scout") or {}), "max_post_age_days": 45}}
    job(settings, "old", status="queued", posted="2026-10-01")
    job(settings, "fresh", status="queued")
    sweep(settings)
    assert len(open_items(settings, "old")) == 1 and open_items(settings, "fresh") == []


def test_manual_override_is_left_alone(settings, monkeypatch):
    import careeros.runs.stuck as stuck
    monkeypatch.setattr(stuck, "tracker_override", lambda s, j: (None, "tracker Override manual"))
    job(settings, "man", note=None)
    out = sweep(settings)
    assert out["requeued"] == [] and open_items(settings, "man") == []


def test_never_a_second_submit_click(settings):
    """A job that ever clicked submit is never requeued, whatever its note says (an apply stall included)."""
    job(settings, "once", note="blocker: apply stalled: x", session={"outcome": "failed", "submit_clicked": True})
    assert sweep(settings)["requeued"] == []
    assert Store(settings).get_status("once") == "needs_review"


# --- class 3: the alarm ---------------------------------------------------------------------------------------------

def test_report_counts_jobs_stuck_past_d_days_with_nothing_scheduled(settings):
    from careeros.runs.stuck import report

    job(settings, "silent", qa=False, note="qa fail")          # waits on the user, nobody told
    job(settings, "told", qa=False, note="qa fail")
    add_action(settings, "apply anyway or skip", "qa_fail", job_id="told")
    job(settings, "ready", status="queued")
    job(settings, "retry", note=None)                           # mechanical: a retry is scheduled
    now = datetime.now(timezone.utc)                            # status history carries the wall clock
    r = report(settings, now=now + timedelta(days=5))
    assert r["prepared"] == 4 and r["stuck"] == ["silent"] and r["pct"] == 25
    assert report(settings, now=now)["stuck"] == []             # younger than D days


def test_doctor_warns_on_stuck_jobs(settings, monkeypatch):
    from careeros import doctor
    import careeros.runs.stuck as stuck

    monkeypatch.setattr(stuck, "report", lambda s, now=None: {"prepared": 4, "stuck": ["a"], "pct": 25, "days": 2})
    c = doctor.check_stuck(settings)
    assert c.level == doctor.WARN and c.detail.startswith("25%")


def test_scheduled_apply_sweeps_first_so_a_requeued_job_is_picked(settings):
    from careeros.runs.tick import scheduled_apply

    job(settings, "mech", note=None)
    made = []

    def create(st, ids, stop, name=None):
        made.append(ids)
        return {"id": "b1"}

    def drive(st, bid, cancel=None, echo=None):
        return {"id": bid, "status": "done", "selected": [{"job_id": "mech", "stages": ["apply"], "state": "needs_you"}]}

    scheduled_apply(settings, cap={"remaining": 3}, create=create, drive=drive)
    assert made == [["mech"]]


def test_a_failing_sweep_never_costs_the_apply_slot(settings, monkeypatch):
    import careeros.runs.stuck as stuck
    from careeros.runs.tick import scheduled_apply

    monkeypatch.setattr(stuck, "sweep", lambda *a, **k: 1 / 0)
    assert scheduled_apply(settings, cap={"remaining": 3}) == ("applied_0", "no job ready to apply")


@pytest.mark.parametrize("bad", [{"max_retries": 0}, {"backoff_hours": -1}, {"retries": 3}, {"alert_days": True}, 3])
def test_bad_stuck_config_is_a_config_error(bad):
    from careeros.config import ConfigError
    from careeros.runs.stuck import load_config

    with pytest.raises(ConfigError):
        load_config({"stuck": bad})


def test_settings_ui_defaults_match_the_code():
    from careeros.runs.stuck import DEFAULT
    from careeros.ui.settings_schema import get_section

    g = get_section("runs").group("stuck")
    assert {f.key.rsplit(".", 1)[1]: f.default for f in g.fields()} == DEFAULT


def test_a_job_someone_is_working_on_is_left_alone(settings):
    import os

    from careeros.runs import locks
    from careeros.runs.store import RunStore

    job(settings, "busy", note=None)
    p = RunStore(settings).job_lock_path("busy")
    p.parent.mkdir(parents=True, exist_ok=True)
    locks.acquire(p, owner="chat", ttl_seconds=600, pid=os.getpid())
    assert sweep(settings)["requeued"] == []
    assert Store(settings).get_status("busy") == "needs_review"


def test_an_unseen_open_item_is_not_doubled(settings, monkeypatch):
    """Excel holding the tracker: adds queue up and list_action_items does not see them; the fixed id dedupes."""
    job(settings, "lockd", qa=False, note="qa fail")
    monkeypatch.setattr(Tracker, "list_action_items", lambda self, open_only=True: [])
    sweep(settings)
    sweep(settings, NOW + timedelta(days=1))
    monkeypatch.undo()
    assert len(open_items(settings, "lockd")) == 1


def test_tier_with_review_required_is_never_requeued(settings):
    """prepare-job parks a tier whose targets.yaml review_required is non-empty in needs_review on purpose."""
    tiers = {**(settings.targets.get("tiers") or {})}
    tiers["C"] = {**(tiers.get("C") or {}), "review_required": ["resume", "cover_letter"]}
    settings.targets = {**settings.targets, "tiers": tiers}
    job(settings, "tierc", note="qa pass tier C")
    out = sweep(settings)
    assert out["requeued"] == [] and Store(settings).get_status("tierc") == "needs_review"
    items = open_items(settings, "tierc")
    assert len(items) == 1 and "resume" in items[0]["What to do"]


def test_stall_with_review_required_still_waits_for_the_review(settings):
    tiers = {**(settings.targets.get("tiers") or {})}
    tiers["C"] = {**(tiers.get("C") or {}), "review_required": ["form"]}
    settings.targets = {**settings.targets, "tiers": tiers}
    job(settings, "st2", note="blocker: apply stalled: x")
    assert sweep(settings)["requeued"] == []
