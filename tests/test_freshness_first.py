"""Freshness first (user 2026-11-28): newer postings go first, fit breaks ties within the same post-age bucket;
old postings are not disqualified (scout cut-offs stay the only filter). Target boards get their own frequent scout
and a day-one alert before scoring; Today and the digest flag postings under `urgent_post_days` as urgent."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from careeros import notify
from careeros.models import Posting
from careeros.runs.config import DEFAULT_RANKING
from careeros.runs.ranking import Candidate, age_bucket, is_urgent, rank
from careeros.runs.scoring import DEFAULT_SCORING, order_queue
from careeros.store import Store
from careeros.tracker import Tracker

pytestmark = pytest.mark.unit

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def cand(jid, days_old, fit=None, dream=False):
    return Candidate(job_id=jid, company=jid, title="Engineer", status="scored",
                     posted_at=NOW - timedelta(days=days_old), fit=fit, dream=dream)


def test_newer_posting_beats_better_fit_and_dream_bonus():
    out = rank([cand("old_great", 9, fit=99, dream=True), cand("new_ok", 1.5, fit=40)], DEFAULT_RANKING, NOW,
               stage="prepare")
    assert [r["job_id"] for r in out] == ["new_ok", "old_great"]


def test_fit_breaks_ties_within_the_same_day():
    out = rank([cand("a", 2.1, fit=60), cand("b", 2.6, fit=90)], DEFAULT_RANKING, NOW, stage="prepare")
    assert [r["job_id"] for r in out] == ["b", "a"]


def test_undated_goes_after_dated_but_is_kept():
    undated = Candidate(job_id="u", company="u", title="E", status="scored", posted_at=None, fit=99)
    out = rank([undated, cand("old", 40, fit=10)], DEFAULT_RANKING, NOW, stage="prepare")
    assert [r["job_id"] for r in out] == ["old", "u"]


def test_bucket_zero_restores_plain_weighted_sum():
    w = {**DEFAULT_RANKING, "age_bucket_days": 0}
    out = rank([cand("old_great", 9, fit=99, dream=True), cand("new_ok", 1.5, fit=40)], w, NOW, stage="prepare")
    assert out[0]["job_id"] == "old_great"


def test_age_bucket_and_urgent_helpers():
    assert age_bucket(NOW - timedelta(hours=30), NOW, 1) == 1
    assert age_bucket(None, NOW, 1) == float("inf")
    assert age_bucket(NOW - timedelta(days=5), NOW, 0) == 0
    assert is_urgent(date(2026, 11, 26), date(2026, 11, 28), 3) is True     # 2 days old
    assert is_urgent(date(2026, 11, 25), date(2026, 11, 28), 3) is False    # 3 days old: not under 3
    assert is_urgent(None, date(2026, 11, 28), 3) is False


def test_score_queue_orders_by_post_day_before_quick_match():
    ranked = [{"job_id": j, "rank": i} for i, j in enumerate(["old_hi", "new_lo"], 1)]
    meta = {"old_hi": (95, NOW - timedelta(days=6)), "new_lo": (30, NOW - timedelta(hours=5))}
    queue, _ = order_queue(ranked, meta, NOW, DEFAULT_SCORING, bucket_days=1)
    assert [r["job_id"] for r in queue] == ["new_lo", "old_hi"]


# --- digest ---------------------------------------------------------------------------------------------------------

@pytest.fixture
def env(settings):
    tr = Tracker(settings=settings)
    tr.init()
    settings.pipeline["notify"] = {"enabled": True, "email": "me@example.com", "send_at": "08:00"}
    return settings, tr


def _job(s, tr, n, fit, posted):
    p = Posting(company=f"Co{n}", title=f"Role {n}", ats="greenhouse", ats_job_id=f"f{n}", description_text="x",
                url=f"https://example.com/f{n}", posted_at=posted)
    Store(s).save_posting(p)
    tr.upsert_jobs([{"job_id": p.job_id, "company": p.company, "title": p.title, "status": "queued", "fit": fit,
                     "date_found": "2026-11-27"}])
    return p


def test_digest_apply_section_newest_first_and_flags_urgent(env):
    s, tr = env
    _job(s, tr, 1, 95, "2026-11-10")
    _job(s, tr, 2, 60, "2026-11-27")
    body = notify.build_digest(s, date(2026, 11, 28))
    assert body.index("Role 2") < body.index("Role 1")
    row2, row1 = body.split("Role 2")[1].split("Role 1")[0], body.split("Role 1")[1].split("\n- ")[0]
    assert "[urgent]" in row2 and "Posted 27 Nov" in row2 and "[urgent]" not in row1


# --- day-one alert at target companies (before scoring) -------------------------------------------------------------

def test_day_one_alert_for_new_target_posting_once(settings):
    from careeros.watch import alert_day_one

    Tracker(settings=settings).init()
    settings.companies["dream_list"] = ["Initech"]
    st = Store(settings)
    fresh = Posting(company="Initech", title="Engineer", ats="greenhouse", ats_job_id="d1", description_text="x",
                    url="https://example.com/d1", posted_at=(NOW - timedelta(hours=6)).isoformat())
    old = Posting(company="Initech", title="Engineer II", ats="greenhouse", ats_job_id="d2", description_text="x",
                  posted_at=(NOW - timedelta(days=4)).isoformat())
    other = Posting(company="Hooli", title="Engineer", ats="greenhouse", ats_job_id="d3", description_text="x",
                    posted_at=(NOW - timedelta(hours=2)).isoformat())
    for p in (fresh, old, other):
        st.save_posting(p)
    sent = []
    send = lambda s, key, subj, body: sent.append((key, subj, body)) or "sent"  # noqa: E731
    ids = [fresh.job_id, old.job_id, other.job_id]
    assert alert_day_one(settings, ids, now=NOW, send=send) == [fresh.job_id]
    assert alert_day_one(settings, ids, now=NOW, send=send) == []   # once per job
    assert [k for k, *_ in sent] == [f"job:{fresh.job_id}"] and "https://example.com/d1" in sent[0][2]
    items = [i for i in Tracker(settings=settings).list_action_items() if i["JobID"] == fresh.job_id]
    assert len(items) == 1 and items[0]["Priority"] == "H"


def test_scout_targets_schedule_kind_scouts_only_watched_boards(settings):
    from careeros.runs.schedule import DEFAULT_JOBS, JOB_KINDS
    from careeros.watch import watched_companies

    assert "scout_targets" in JOB_KINDS and DEFAULT_JOBS["scout_targets"] == {"every_hours": 1}
    settings.companies["dream_list"] = ["Initech"]
    settings.companies["boards"] = [{"company": "Initech", "ats": "greenhouse", "slug": "i"},
                                    {"company": "Globex", "ats": "greenhouse", "slug": "g", "watch": True},
                                    {"company": "Hooli", "ats": "greenhouse", "slug": "h"}]
    assert sorted(watched_companies(settings)) == ["Globex", "Initech"]


# --- Today top picks -------------------------------------------------------------------------------------------------

def _pick(jid, fit, posted):
    return {"job_id": jid, "fit": fit, "posted_at": posted}


def test_top_picks_newest_first_urgent_and_started_pick_never_dropped(monkeypatch):
    from careeros.ui.services import jobs, today

    rec = [_pick(f"r{i}", 90 - i, "2026-11-27") for i in range(6)] + [_pick("old", 99, "2026-11-01")]
    kept = [_pick("started", 50, "2026-10-01")]
    monkeypatch.setattr(jobs, "list_jobs", lambda ix, tab, **kw: {"items": [dict(r) for r in
                                                                            (kept if tab == "saved" else rec)]})
    out = today.top_picks(None, NOW, closed=[], keep=["started"])
    ids = [r["job_id"] for r in out]
    assert len(ids) == today.TOP_PICKS and "started" in ids and "old" not in ids
    assert ids[:4] == ["r0", "r1", "r2", "r3"] and out[0]["urgent"] is True
    assert next(r for r in out if r["job_id"] == "started")["urgent"] is False


def test_day_one_alert_error_never_fails_the_scout(settings, monkeypatch):
    from types import SimpleNamespace

    from careeros.runs import tick

    monkeypatch.setattr("careeros.scout.run_scout", lambda *a, **k: SimpleNamespace(
        totals={"fetched": 1, "new": 1, "stored": 1}, boards=[SimpleNamespace(stored_ids=["x"])]))
    monkeypatch.setattr("careeros.scout.sync_to_tracker", lambda *a, **k: None)
    monkeypatch.setattr("careeros.watch.alert_day_one", lambda *a, **k: 1 / 0)
    status, detail = tick._run_one(tick.default_actions(settings)["scout"], "schedule")
    assert status == "ok" and "day_one_error" in detail


def test_digest_newer_shown_job_beats_older_unseen_one(env):
    s, tr = env
    _job(s, tr, 1, 90, "2026-11-27")
    notify._save(s, apply_shown=[Store(s).list_jobs()[0]["job_id"]])   # Role 1 was in an earlier email
    _job(s, tr, 2, 95, "2026-11-05")                                   # unseen, but three weeks older
    body = notify.build_digest(s, date(2026, 11, 28))
    assert body.index("Role 1") < body.index("Role 2")


def test_top_picks_pool_is_not_capped_at_fifty_best_fit(monkeypatch):
    from careeros.ui.services import jobs, today

    seen = {}

    def fake(ix, tab, **kw):
        seen[tab] = kw["limit"]
        return {"items": []}
    monkeypatch.setattr(jobs, "list_jobs", fake)
    today.top_picks(None, NOW, closed=[])
    assert seen["recommended"] == jobs.MAX_LIMIT


def test_undated_posting_ranks_last_in_runs_not_by_fetch_time(settings):
    from careeros.runs.config import load_runs_config
    from careeros.runs.runner import select_candidates

    st = Store(settings)
    ids = []
    for n, posted in ((1, None), (2, (NOW - timedelta(days=10)).isoformat())):
        p = Posting(company=f"Co{n}", title=f"Backend Software Engineer {n}", ats="greenhouse", ats_job_id=f"u{n}",
                    url=f"https://boards.greenhouse.io/x/jobs/{n}", posted_at=posted, fetched_at=NOW.isoformat(),
                    description_text="build apis " * 50)
        st.save_posting(p)
        st.set_selected([p.job_id], True)
        ids.append(p.job_id)
    undated, dated = ids
    ranked, _ = select_candidates(settings, "score", load_runs_config(settings), NOW)
    assert [r["job_id"] for r in ranked] == [dated, undated]
