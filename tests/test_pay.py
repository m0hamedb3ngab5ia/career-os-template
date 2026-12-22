"""Rank by pay (user 2026-12-14): priority = fit x pay factor, after the ethics / hard filters."""
import json
from datetime import datetime, timezone

import pytest

from careeros import pay
from careeros.runs.ranking import Candidate, fit_first_within_company, rank
from careeros.store import Store

NOW = datetime(2026, 12, 14, tzinfo=timezone.utc)
W = {"freshness_weight": 0, "fresh_hours": 48, "stale_days": 14, "dream_bonus": 0, "deadline_bonus": 0,
     "deadline_days": 7, "fit_weight": 1.0, "retry_bonus": 0, "age_bucket_days": 0}


@pytest.fixture
def s(settings):
    settings.targets = {**settings.targets,
                        "candidate": {**settings.targets["candidate"], "salary_dropdown_floor_usd": 100000},
                        "pay": {"weight": 1.0, "min_factor": 0.8, "max_factor": 2.0, "default_usd": 110000,
                                "bucket_days": 14}}
    return settings


def posting(lo=None, hi=None, company="Acme", title="Software Engineer, New Grad", cur="USD", **kw):
    return {"company": company, "title": title, "salary_min": lo, "salary_max": hi, "salary_currency": cur, **kw}


def put(s, jid, p, fit=80, status="queued", posted="2026-12-10"):
    st = Store(s)
    st._write(jid, "posting.json", {"job_id": jid, "url": f"https://x.example/{jid}", "location": "New York, NY",
                                    "ats": "greenhouse", "first_published": posted, **p})
    st._write(jid, "score.json", {"fit": fit})
    st.set_status(jid, status)


def test_posted_midpoint_against_the_floor_is_the_factor(s):
    assert pay.factor(s, posting(140000, 160000)) == pytest.approx(1.5)
    assert pay.label(s, posting(140000, 160000)) == "$140K-$160K"


def test_factor_is_clamped_and_weight_tunes_it(s):
    assert pay.factor(s, posting(900000, 900000)) == 2.0
    assert pay.factor(s, posting(50000, 60000)) == 0.8
    s.targets["pay"]["weight"] = 0
    assert pay.factor(s, posting(150000, 150000)) == 1.0


def test_new_grad_factor_lifts_early_career_postings_past_better_paid_ones(s):
    grad, other = posting(150000, 150000), posting(200000, 200000, title="Software Engineer")
    assert pay.factor(s, grad) < pay.factor(s, other)  # default 1.0: pay alone decides
    s.targets["pay"]["new_grad_factor"] = 1.5
    assert pay.factor(s, grad) == pytest.approx(2.25)  # applied after the clamp
    assert pay.factor(s, grad) > pay.factor(s, other) == 2.0


def test_no_salary_uses_company_early_career_postings_marked_est(s):
    put(s, "other", posting(180000, 200000))
    assert pay.factor(s, posting()) == pytest.approx(1.9)
    assert pay.label(s, posting()) == "est ~$190K"


def test_nothing_known_is_the_config_default_and_shows_no_number(s):
    assert pay.factor(s, posting(company="Nobody")) == pytest.approx(1.1)
    assert pay.label(s, posting(company="Nobody")) == "est"


def test_hourly_and_non_usd_numbers_are_not_read_as_salary(s):
    assert pay.label(s, posting(55, 65, company="Nobody")) == "est"
    assert pay.label(s, posting(150000, 160000, company="Nobody", cur="GBP")) == "est"


def test_off_without_a_pay_section(settings):
    settings.targets = {k: v for k, v in settings.targets.items() if k != "pay"}
    assert not pay.enabled(settings)
    assert pay.factor(settings, posting(300000, 300000)) == 1.0


def test_rank_orders_by_fit_times_pay():
    c = [Candidate("low", "A", "t", "queued", None, fit=90, pay=1.0),
         Candidate("rich", "B", "t", "queued", None, fit=70, pay=1.8)]
    for stage in ("prepare", "apply"):
        assert [r["job_id"] for r in rank(c, W, NOW, stage)] == ["rich", "low"]
    assert "pay x1.8" in rank(c, W, NOW, "prepare")[0]["why"]


def test_company_slots_go_to_the_best_priority_not_the_best_fit():
    rows = [{"job_id": "fit", "company": "A", "fit": 90, "priority": 90, "rank": 1},
            {"job_id": "pay", "company": "A", "fit": 70, "priority": 126, "rank": 2}]
    assert [r["job_id"] for r in fit_first_within_company(rows)] == ["pay", "fit"]


def test_company_gate_picks_by_priority(s):
    from careeros.company_policy import load_records, order_jobs, Policy

    put(s, "fit", posting(100000, 100000), fit=90)
    put(s, "pay", posting(180000, 180000), fit=70)
    recs = load_records(s)
    assert {r.job_id: r.priority for r in recs} == {"fit": 90.0, "pay": 126.0}
    jobs = [{"job_id": "fit", "fit": 90}, {"job_id": "pay", "fit": 70}]
    assert [j["job_id"] for j in order_jobs(jobs, records=recs, policy=Policy.from_settings(s))] == ["pay", "fit"]


def test_scheduled_apply_takes_the_highest_priority_first_within_the_pay_bucket(s):
    from careeros.runs.tick import scheduled_apply

    put(s, "new", posting(100000, 100000, title="A"), fit=80, posted="2026-12-12")
    put(s, "rich", posting(190000, 190000, title="B"), fit=75, posted="2026-12-05")
    put(s, "ancient", posting(200000, 200000, title="C"), fit=99, posted="2026-09-01")
    made = []
    scheduled_apply(s, cap={"remaining": 3}, now=NOW,
                    create=lambda _s, ids, stop, name=None: made.append(ids) or {"id": "b"},
                    drive=lambda *a, **k: {"id": "b", "status": "done"})
    assert made == [["rich", "new", "ancient"]]


def test_jobs_list_shows_pay_and_orders_by_priority(s, monkeypatch, capsys):
    import argparse

    from careeros import cli

    put(s, "fit", posting(100000, 100000), fit=90)
    put(s, "pay", posting(180000, 200000), fit=70)
    monkeypatch.setattr(cli, "_settings", lambda args: s)
    cli.cmd_jobs_list(argparse.Namespace(status=None, order=None, json=False))
    out = capsys.readouterr().out
    assert "$180K-$200K" in out and out.index("pay ") < out.index("fit ", out.index("\n"))


def test_digest_job_row_has_a_pay_chip(s):
    from careeros.models import Posting
    from careeros.notify import _job_row

    p = Posting.model_validate({"job_id": "j", "url": "https://x.example/j", "location": "NY", "ats": "greenhouse",
                                **posting(150000, 170000)})
    assert "$150K-$170K" in _job_row(p, "fit 80", s=s).chips


def test_today_top_picks_order_by_priority(monkeypatch):
    from careeros.ui.services import jobs, today

    rows = [{"job_id": "fit", "fit": 90, "posted_at": "2026-12-12"},
            {"job_id": "pay", "fit": 70, "posted_at": "2026-12-05"}]
    monkeypatch.setattr(jobs, "list_jobs", lambda ix, **kw: {"items": [dict(r) for r in rows]})
    out = today.top_picks(None, NOW, closed=[], bucket_days=14, priority=lambda r: {"fit": 90, "pay": 126}[r["job_id"]])
    assert [r["job_id"] for r in out] == ["pay", "fit"]


def test_ui_jobs_table_fit_sort_is_priority(s):
    from careeros.ui.index import Index
    from careeros.ui.services import jobs

    put(s, "fit", posting(100000, 100000), fit=90)
    put(s, "pay", posting(180000, 180000), fit=70)
    ix = Index(s)
    ix.sync()
    assert [r["job_id"] for r in jobs.list_jobs(ix, sort="-fit")["items"]] == ["pay", "fit"]
    s.targets.pop("pay")
    assert [r["job_id"] for r in jobs.list_jobs(ix, sort="-fit")["items"]] == ["fit", "pay"]
    ix.close()


def test_ui_ranking_keeps_the_new_grad_lift_when_only_the_description_says_so(s):
    """The index drops the description, so it stores the early-career flag (else UI and runs rank differently)."""
    from careeros.ui.index import Index
    from careeros.ui.services import jobs

    s.targets["pay"]["new_grad_factor"] = 1.5
    put(s, "grad", posting(150000, 150000, title="Software Engineer", description_text="0-1 years of experience."))
    put(s, "other", posting(180000, 180000, title="Software Engineer", description_text="Build things."))
    ix = Index(s)
    ix.sync()
    assert [r["job_id"] for r in jobs.list_jobs(ix, sort="-fit")["items"]] == ["grad", "other"]
    ix.close()
