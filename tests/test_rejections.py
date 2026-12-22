"""Rejection notes: one rejection.json per rejected job + a report that says what, if anything, to learn."""
from __future__ import annotations

import json

import pytest

from careeros import rejections
from careeros.models import Posting
from careeros.store import Store

pytestmark = pytest.mark.unit


def _job(store, jid, company, history):
    store.save_posting(Posting(job_id=jid, company=company, title="SWE", ats="greenhouse", url=f"https://x/{jid}"))
    jd = store.job_dir(jid)
    (jd / "status.json").write_text(json.dumps({"status": history[-1][0],
                                                "history": [{"status": s, "at": at} for s, at in history]}))
    (jd / "score.json").write_text(json.dumps({"tier": "C", "fit": 70}))
    return jd


def test_record_computes_days_and_stage_and_keeps_the_class(settings):
    store = Store(settings)
    jd = _job(store, "a1", "Acme", [("applied", "2026-12-01T10:00:00+00:00"), ("screening", "2026-12-03T10:00:00+00:00"),
                                    ("rejected", "2026-12-08T10:00:00+00:00")])
    rec = rejections.record(store, "a1", cls="fit_gap", evidence="looking for 3+ years", lesson="skip 3+ yrs")
    assert rec["days_to_reject"] == 7 and rec["stage"] == "screening" and rec["cls"] == "fit_gap"
    assert json.loads((jd / "rejection.json").read_text())["lesson"] == "skip 3+ yrs"


def test_record_refuses_an_unknown_class(settings):
    store = Store(settings)
    _job(store, "a1", "Acme", [("applied", "2026-12-01T10:00:00+00:00"), ("rejected", "2026-12-01T20:00:00+00:00")])
    with pytest.raises(ValueError):
        rejections.record(store, "a1", cls="vibes", evidence="")


def test_report_flags_fast_rejections_repeat_companies_and_unreviewed(settings):
    store = Store(settings)
    _job(store, "a1", "Acme", [("applied", "2026-12-01T10:00:00+00:00"), ("rejected", "2026-12-01T20:00:00+00:00")])
    _job(store, "a2", "Acme", [("applied", "2026-12-02T10:00:00+00:00"), ("rejected", "2026-12-12T10:00:00+00:00")])
    _job(store, "b1", "Beta", [("applied", "2026-12-02T10:00:00+00:00"), ("rejected", "2026-12-20T10:00:00+00:00")])
    rejections.record(store, "a2", cls="no_signal", evidence="templated")
    rep = rejections.report(store)
    assert rep["total"] == 3 and rep["unreviewed"] == ["a1", "b1"]
    assert rep["fast"] == ["a1"]  # <= 2 days: a knockout answer or résumé screen, worth a look
    assert rep["repeat_companies"] == {"Acme": 2}
    assert rep["by_class"]["no_signal"] == 1


def test_record_refuses_blank_evidence(settings):
    store = Store(settings)
    _job(store, "a1", "Acme", [("applied", "2026-12-01T10:00:00+00:00"), ("rejected", "2026-12-01T20:00:00+00:00")])
    with pytest.raises(ValueError):
        rejections.record(store, "a1", cls="no_signal", evidence="  ")
