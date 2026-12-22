"""Referral asks for dream-list jobs: raised the same day, never blocking the application (user 2026-12-14). Only a
referral that came through (`careeros referral got`) holds the job, so no cold submit goes out next to it."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from careeros.models import Posting
from careeros.referral_first import config, hold_reason, mark_referred, search_url, tick
from careeros.runs.config import load_runs_config
from careeros.runs.runner import auto_submit_verdict, select_candidates
from careeros.store import Store
from careeros.tracker import Tracker

pytestmark = pytest.mark.unit

TODAY = date(2026, 12, 14)


@pytest.fixture
def env(settings):
    tr = Tracker(settings=settings)
    tr.init()
    settings.companies["dream_list"] = ["Quillstone"]
    settings.pipeline["referral_first"] = {"enabled": True}
    return settings, tr


def _job(s, tr, company="Quillstone", n=1, status="prepared"):
    p = Posting(company=company, title=f"Software Engineer, New Grad {n}", ats="greenhouse", ats_job_id=str(n),
                description_text="x", url=f"https://example.com/{n}")
    st = Store(s)
    st.save_posting(p)
    st.set_status(p.job_id, status)
    tr.upsert_jobs([{"job_id": p.job_id, "company": p.company, "title": p.title, "status": status}])
    return p


def _network(s, company="Quillstone Inc."):
    p = s.paths["jobs_dir"].parent / "network.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"connections": [
        {"name": "Ada Lovelace", "company": company, "position": "Staff Engineer", "url": "https://li/ada"}]}))


def _state(s, p):
    return json.loads((Store(s).job_dir(p.job_id) / "referral.json").read_text())


def _items(tr, type_):
    return [i for i in tr.list_action_items() if i["Type"] == type_]


def test_config_defaults_and_old_keys_are_ignored(settings):
    settings.pipeline.pop("referral_first", None)
    assert config(settings) == {"enabled": True}
    settings.pipeline["referral_first"] = {"wait_days": 7, "fallback": "manual"}
    assert config(settings) == {"enabled": True}


def test_search_url_is_first_degree_people_search():
    assert search_url("Jane & Co") == (
        "https://www.linkedin.com/search/results/people/?keywords=Jane%20%26%20Co&network=%5B%22F%22%5D")


@pytest.mark.parametrize("matched", [True, False])
def test_dream_job_gets_one_ask_with_the_search_link_and_no_hold(env, matched):
    s, tr = env
    if matched:
        _network(s)
    p = _job(s, tr)
    _job(s, tr, company="Nimbus", n=2)                     # not dream: no ask
    tick(s, TODAY)
    tick(s, TODAY)                                         # idempotent
    (it,) = _items(tr, "referral")
    assert search_url("Quillstone") in it["What to do"] and it["Link"] == search_url("Quillstone")
    assert p.job_id in it["What to do"] and ("Ada Lovelace" in it["What to do"]) is matched
    assert hold_reason(s, p.job_id) is None
    assert _state(s, p)["state"] == "asked"


def test_alumni_from_contacts_json_are_named(env):
    s, tr = env
    p = _job(s, tr)
    (Store(s).job_dir(p.job_id) / "contacts.json").write_text(json.dumps({"contacts": [
        {"name": "Bo Alum", "role": "team_lead", "possible_referral": True, "note": "same school"},
        {"name": "Rec Ruiter", "role": "recruiter", "possible_referral": False}]}))
    tick(s, TODAY)
    assert [c["name"] for c in _state(s, p)["path"]] == ["Bo Alum"]


def test_job_applied_before_the_tick_still_gets_the_ask_that_day(env):
    s, tr = env
    p = _job(s, tr)
    Store(s).set_status(p.job_id, "applied")
    today = date.today()
    tick(s, today)
    tick(s, today + timedelta(days=3))
    assert len(_items(tr, "referral")) == 1                # applying does not close the ask


def test_old_applications_get_no_ask(env):
    s, tr = env
    p = _job(s, tr)
    Store(s).set_status(p.job_id, "applied")
    tick(s, date.today() + timedelta(days=3))
    assert _items(tr, "referral") == []


@pytest.mark.parametrize("status", ["rejected", "interview", "skipped"])
def test_ask_closes_when_the_job_moves_on(env, status):
    s, tr = env
    p = _job(s, tr)
    tick(s, TODAY)
    Store(s).set_status(p.job_id, status)
    tick(s, TODAY)
    assert _items(tr, "referral") == []


def test_sent_ask_closes_the_item(env):
    s, tr = env
    p = _job(s, tr)
    tick(s, TODAY)
    (Store(s).job_dir(p.job_id) / "outreach.json").write_text(json.dumps(
        {"drafts": [{"contact": "Ada Lovelace", "sent": True, "sent_at": "2026-12-14"}]}))
    tick(s, TODAY)
    assert _items(tr, "referral") == []


def test_referred_holds_and_raises_submit_item(env):
    s, tr = env
    p = _job(s, tr)
    tick(s, TODAY)
    mark_referred(s, p.job_id, TODAY)
    tick(s, date(2027, 1, 30))
    assert hold_reason(s, p.job_id).startswith("referral came through")
    assert _items(tr, "referral") == []
    (it,) = _items(tr, "referral_ready")
    assert "submit" in it["What to do"].lower()
    Store(s).set_status(p.job_id, "applied")
    tick(s, date.today())
    assert _items(tr, "referral_ready") == []


def test_referred_after_applying_adds_no_submit_item(env):
    s, tr = env
    p = _job(s, tr)
    Store(s).set_status(p.job_id, "applied")
    assert "attach" in mark_referred(s, p.job_id, TODAY)
    assert _items(tr, "referral_ready") == []


def test_disabled_does_nothing(env):
    s, tr = env
    s.pipeline["referral_first"]["enabled"] = False
    p = _job(s, tr)
    tick(s, TODAY)
    assert _items(tr, "referral") == []
    assert hold_reason(s, p.job_id) is None


def test_apply_run_takes_a_dream_job_and_holds_only_a_referred_one(env, monkeypatch):
    import careeros.runs.runner as runner

    monkeypatch.setattr(runner, "prepared_ok", lambda *a, **k: True)
    s, tr = env
    p = _job(s, tr)
    tick(s, TODAY)

    def excluded():
        return select_candidates(s, "apply", load_runs_config(s), datetime.now(timezone.utc),
                                 job_ids=[p.job_id])[1]

    assert excluded() == []
    mark_referred(s, p.job_id, TODAY)
    assert excluded()[0]["reason"].startswith("referral came through")


def test_dream_job_follows_the_ordinary_auto_submit_rules(env):
    s, tr = env
    p = _job(s, tr)
    d = Store(s).job_dir(p.job_id)
    (d / "score.json").write_text(json.dumps({"tier": "A", "fit": 90}))
    (d / "safety.json").write_text(json.dumps({"verdict": "pass"}))
    s.pipeline["runs"] = {"auto_submit": {"enabled": True, "allow": ["tier_a"], "manual": []}}
    tick(s, TODAY)                                         # the open ask changes nothing
    ok, why = auto_submit_verdict(s, Store(s), load_runs_config(s), {"job_id": p.job_id, "company": "Quillstone"})
    assert ok, why
