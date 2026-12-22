"""Digest funnel (TODO gap 5): the whole path as percent-first stages, the biggest jam, per-source results and
runs that stopped early or hit a cap, over a recent window. Built from a replay of fixture data; fictional only."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from careeros import funnel, telemetry
from careeros.runs.store import RunStore

pytestmark = pytest.mark.unit
FIX = json.loads((Path(__file__).parent / "fixtures" / "funnel_week.json").read_text())
TODAY = date.fromisoformat(FIX["today"])
STEPS = ["found", "scored", "prepared", "applied", "replied"]


def _at(day: str, h: int = 12) -> str:
    return f"{day}T{h:02d}:00:00+00:00"


def _replay(s):
    jd = s.paths["jobs_dir"]
    n = 0
    for spec in FIX["jobs"]:
        for _ in range(spec["n"]):
            n += 1
            d = jd / f"job{n:03d}"
            d.mkdir(parents=True)
            src, stage, day = spec["source"], spec["stage"], spec["found"]
            hist = [{"status": "found", "at": _at(day), "note": "posting stored by scout"}]
            if stage == "skipped":
                hist.append({"status": "skipped", "at": _at(day, 13), "note": "low_fit: score-job (run x)"})
            elif stage != "found":
                hist += [{"status": "scored", "at": _at(day, 13)}, {"status": "queued", "at": _at(day, 14)}]
                if stage == "needs_review":
                    hist.append({"status": "needs_review", "at": _at(day, 15)})
                if stage in ("applied", "screening"):
                    hist.append({"status": "applied", "at": _at(day, 15)})
                if stage == "screening":
                    hist.append({"status": "screening", "at": _at(day, 16)})
            (d / "status.json").write_text(json.dumps({"status": hist[-1]["status"], "history": hist}))
            raw = {"source": "job_alert"} if src == "alerts" else {}
            (d / "posting.json").write_text(json.dumps({"job_id": d.name, "company": "Acme", "title": "Engineer",
                                                        "ats": "linkedin" if src == "alerts" else src, "raw": raw}))
    rs = RunStore(s)
    for i, r in enumerate(FIX["runs"]):
        rs.save_run({"id": f"{r['day'].replace('-', '')}-0300-{r['kind']}-{i}", "kind": r["kind"], "trigger": "schedule",
                     "status": "done", "stop_reason": r["stop_reason"], "detail": r["detail"],
                     "started_at": _at(r["day"], 3), "counters": {}})


@pytest.fixture
def week(settings):
    _replay(settings)
    return funnel.compute(settings, TODAY, days=7)


def test_funnel_is_percent_first_over_the_window_only(week):
    got = {st["name"]: (st["pct"], st["n"]) for st in week["stages"]}
    assert list(got) == STEPS
    assert got == {"found": (100, 34), "scored": (35, 12), "prepared": (24, 8), "applied": (15, 5), "replied": (3, 1)}


def test_biggest_jam_is_the_largest_backlog_with_its_oldest_age(week):
    jam = week["jam"]
    assert (jam["label"], jam["n"], jam["oldest_days"]) == ("unscored", 23, 20)   # 22 this week + 1 from 12-01
    assert "23" in jam["text"] and "20 days" in jam["text"] and "unscored" in jam["text"]


def test_per_source_results_flag_many_found_none_applied(week):
    by = {r["source"]: r for r in week["sources"]}
    assert (by["Ashby"]["found"], by["Ashby"]["scored"], by["Ashby"]["applied"], by["Ashby"]["replied"]) == (16, 8, 1, 0)
    assert by["Greenhouse"]["replied"] == 1 and by["Alerts"]["found"] == 3
    assert by["Handshake"]["flag"] and by["Handshake"]["applied"] == 0
    assert not by["Greenhouse"]["flag"]


def test_runs_that_stopped_early_or_hit_a_cap_show_why(week):
    kinds = {(r["kind"], r["day"]): r for r in week["runs"]}
    assert set(kinds) == {("score", "2026-12-20"), ("score", "2026-12-19"), ("prepare", "2026-12-21")}
    assert kinds[("score", "2026-12-20")]["cap"] and "40 left" in kinds[("score", "2026-12-20")]["why"]
    assert not kinds[("score", "2026-12-19")]["cap"] and "not logged in" in kinds[("score", "2026-12-19")]["why"]


def test_digest_puts_funnel_and_jam_before_the_problem_list_and_keeps_scout_block(settings):
    _replay(settings)
    _, body = telemetry.digest(settings, TODAY)
    assert body.index("Biggest jam") < body.index("Fix") if "Fix" in body else True
    assert "35% scored (12)" in body and "3% replied (1)" in body
    assert "Handshake: 6 found, 0 applied" in body
    assert "stopped early" in body and "hit its cap" in body
    assert body.index("Biggest jam") < body.index("Fill health")


def test_email_html_carries_the_new_blocks(settings):
    _replay(settings)
    _, text, html = telemetry.digest_email(settings, TODAY)
    for needle in ("Biggest jam", "35% scored (12)", "Results per source", "Runs that stopped early"):
        assert needle in text and needle in html


def test_old_bounces_do_not_make_a_recent_problem(settings):
    from careeros import retro
    d = settings.paths["jobs_dir"] / "job900"
    d.mkdir(parents=True)
    (d / "status.json").write_text(json.dumps({"status": "applied", "history": [{"status": "applied", "at": _at("2026-12-10")}]}))
    drafts = [{"sent": True, "sent_at": "2026-12-20", "contact": "A B"},
              {"bounced": [{"to": "a@x.test", "date": "2026-12-01"}] * 4, "contact": "C D"}]
    (d / "outreach.json").write_text(json.dumps({"drafts": drafts}))
    b = retro.compute(settings, TODAY)["bounces"]
    assert (b["addresses"], b["bounced"]) == (1, 0)   # the four 12-01 bounces are outside the 14-day window


def test_jobs_with_no_description_are_their_own_jam_not_unscored(settings):
    _replay(settings)
    n = 0
    for d in sorted(settings.paths["jobs_dir"].iterdir()):
        st = json.loads((d / "status.json").read_text())
        if st["status"] == "found" and n < 20:
            p = json.loads((d / "posting.json").read_text())
            p["raw"]["needs_description"] = True
            (d / "posting.json").write_text(json.dumps(p))
            n += 1
    jam = funnel.compute(settings, TODAY)["jam"]
    assert jam["n"] == 20 and "no description" in jam["label"]   # 20 of 23 cannot be scored: not a scoring problem


def test_dry_runs_are_not_listed(settings):
    _replay(settings)
    RunStore(settings).save_run({"id": "20261221-0400-score-dry", "kind": "score", "status": "done", "dry_run": True,
                                 "stop_reason": "auth_required", "detail": "x", "started_at": _at("2026-12-21", 4)})
    assert len(funnel.compute(settings, TODAY)["runs"]) == 3


def test_cohort_never_exceeds_found_when_an_old_job_applies_this_week(settings):
    _replay(settings)
    d = settings.paths["jobs_dir"] / "job901"
    d.mkdir()
    hist = [{"status": "found", "at": _at("2026-12-01")}, {"status": "scored", "at": _at("2026-12-02")},
            {"status": "applied", "at": _at("2026-12-21")}]
    (d / "status.json").write_text(json.dumps({"status": "applied", "history": hist}))
    (d / "posting.json").write_text(json.dumps({"job_id": d.name, "ats": "ashby", "company": "Acme", "title": "E"}))
    f = funnel.compute(settings, TODAY)
    assert [st["n"] for st in f["stages"]] == [34, 12, 8, 5, 1]   # the 12-01 job is not in this week's cohort
    assert all(st["pct"] <= 100 for st in f["stages"])


def test_prepared_status_waits_and_simplify_and_manual_imports_get_their_own_source(settings):
    _replay(settings)
    for i, (status, raw, ats) in enumerate([("prepared", {"via": "simplify"}, "greenhouse"),
                                            ("found", {"source": "manual_add"}, "lever")]):
        d = settings.paths["jobs_dir"] / f"job95{i}"
        d.mkdir()
        hist = [{"status": "found", "at": _at("2026-12-20")}] + ([{"status": "prepared", "at": _at("2026-12-20", 14)}] if status == "prepared" else [])
        (d / "status.json").write_text(json.dumps({"status": status, "history": hist}))
        (d / "posting.json").write_text(json.dumps({"job_id": d.name, "ats": ats, "company": "Acme", "title": "E", "raw": raw}))
    f = funnel.compute(settings, TODAY)
    assert {"Simplify", "Manual"} <= {r["source"] for r in f["sources"]}
    assert f["stages"][2]["n"] == 9   # the prepared job counts as prepared


def test_paused_and_cancelled_runs_are_listed_as_stopped_early(settings):
    _replay(settings)
    for i, why in enumerate(("paused", "cancelled")):
        RunStore(settings).save_run({"id": f"20261221-05{i}-apply-x", "kind": "apply", "status": "done",
                                     "stop_reason": why, "detail": "", "started_at": _at("2026-12-21", 5)})
    assert {r["stop"] for r in funnel.compute(settings, TODAY)["runs"]} >= {"paused", "cancelled"}
