"""`careeros action prune`: closes (never deletes) open Action Items that no longer apply, with a note why."""
from __future__ import annotations

import json
from datetime import date

import pytest

from careeros.action_prune import prune_actions
from careeros.models import Posting
from careeros.store import Store
from careeros.tracker import Tracker

pytestmark = pytest.mark.unit

TODAY = date(2026, 12, 12)


@pytest.fixture
def env(settings):
    tr = Tracker(settings=settings)
    tr.init()
    return settings, tr


def _job(settings, n, status):
    p = Posting(company="Nimbus", title=f"Engineer {n}", ats="greenhouse", ats_job_id=str(n),
                description_text="x", url=f"https://example.com/{n}")
    st = Store(settings)
    st.save_posting(p)
    st.set_status(p.job_id, status, "test")
    return p.job_id


def _open(tr):
    return {i["ID"] for i in tr.list_action_items(open_only=True)}


def _add(tr, id, type, job="", what="do it", **kw):
    tr.add_action_item(what=what, type=type, job_id=job, id=id, **kw)


def test_stage_over_closes_review_qa_question_bottleneck_other(env):
    s, tr = env
    done, live = _job(s, 1, "applied"), _job(s, 2, "found")
    for t in ("review", "qa_fail", "question", "other"):
        _add(tr, f"{t}-d", t, done)
        _add(tr, f"{t}-l", t, live)
    res = prune_actions(s, today=TODAY)
    assert res["closed"] == 4 and res["by_rule"] == {"stage_over": 4}
    assert _open(tr) == {f"{t}-l" for t in ("review", "qa_fail", "question", "other")}
    detail = [i for i in tr.list_action_items(open_only=False) if i["ID"] == "review-d"][0]
    assert "prune" in (detail["Detail"] or "").lower() and detail["Done"] == "Y"


def test_follow_up_closed_when_rejected_or_replied_not_when_applied(env):
    s, tr = env
    rej, rep, app = _job(s, 1, "rejected"), _job(s, 2, "screening"), _job(s, 3, "applied")
    for j in (rej, rep, app):
        _add(tr, f"fu-{j}", "follow_up", j)
    _add(tr, "ref-rej", "referral", rej)
    _add(tr, "li-rej", "send_linkedin", rej)
    _add(tr, "ref-app", "referral", app)
    prune_actions(s, today=TODAY)
    assert _open(tr) == {f"fu-{app}", "ref-app"}


def test_duplicates_keep_newest(env):
    s, tr = env
    j = _job(s, 1, "found")
    _add(tr, "old", "review", j, what="same")
    _add(tr, "new", "review", j, what="same")
    _add(tr, "nojob-a", "bottleneck", what="same")
    _add(tr, "nojob-b", "bottleneck", what="same")
    res = prune_actions(s, today=TODAY)
    assert res["by_rule"] == {"duplicate": 2}
    assert _open(tr) == {"new", "nojob-b"}


def test_never_closes_protected(env):
    s, tr = env
    j = _job(s, 1, "applied")
    _add(tr, "sal", "salary", j)
    _add(tr, "assess", "review", j, what="Assessment due", due="2026-12-20")
    _add(tr, "assess2", "other", j, what="Take the online assessment")
    iv, of = _job(s, 2, "interview"), _job(s, 3, "offer")
    _add(tr, "iv", "review", iv)
    _add(tr, "of", "question", of)
    _add(tr, "nojob", "question")
    _add(tr, "bn", "bottleneck")
    assert prune_actions(s, today=TODAY)["closed"] == 0


def test_injection_closed_only_when_job_over(env):
    s, tr = env
    skipped, found = _job(s, 1, "skipped"), _job(s, 2, "found")
    _add(tr, "inj-s", "injection_suspected", skipped, priority="H")
    _add(tr, "inj-f", "injection_suspected", found, priority="H")
    res = prune_actions(s, today=TODAY)
    assert res["by_rule"] == {"stage_over": 1} and _open(tr) == {"inj-f"}


def test_dry_run_changes_nothing(env):
    s, tr = env
    _add(tr, "a", "review", _job(s, 1, "applied"))
    res = prune_actions(s, today=TODAY, dry_run=True)
    assert res["closed"] == 1 and res["dry_run"] and _open(tr) == {"a"}
    json.dumps(res)


class _Noop(dict):
    def __missing__(self, k):
        return lambda trigger: ("ok", "noop")


def test_tick_prunes_daily_and_never_stops(env):
    from datetime import datetime, timezone

    from careeros.runs.store import RunStore
    from careeros.runs.tick import load_state, tick

    s, tr = env
    s.pipeline = {**s.pipeline, "schedule": {"timezone": "UTC", "quiet_hours": {"start": "09:00", "end": "18:00"}}}
    _add(tr, "a", "review", _job(s, 1, "applied"))
    now = datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc)
    out = tick(s, now=now, actions=_Noop())
    assert out["action_prune"]["closed"] == 1 and _open(tr) == set()
    _add(tr, "b", "review", _job(s, 2, "applied"))
    out = tick(s, now=now.replace(hour=21), actions=_Noop())
    assert "action_prune" not in out and _open(tr) == {"b"}   # once per day
    assert load_state(RunStore(s))["last_action_prune"] == "2026-12-12"
