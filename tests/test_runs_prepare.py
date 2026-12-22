"""Prepare runs, retry-once-then-Action-Item and the daily-cap stop, with a fake invoker (no claude)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from careeros.models import Posting
from careeros.runs.config import budget_for, load_runs_config
from careeros.runs.failures import Failures
from careeros.runs.headless import HeadlessResult, parse_stream
from careeros.runs.runner import select_candidates
from careeros.runs.service import run_batch
from careeros.runs.store import RunStore
from careeros.store import Store
from careeros.tracker import Tracker

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 26, 12, 0, tzinfo=timezone.utc)


def add_job(store: Store, n: int, company="Acme", fit=80, decision="prepare", status="scored", hours_old=60,
            category="swe_backend", slug="") -> str:
    p = Posting(company=company, title=f"Backend Software Engineer {n}", ats="greenhouse", ats_job_id=f"id{n}",
                source_slug=slug,
                url=f"https://boards.greenhouse.io/x/jobs/{n}", description_text="apis " * 50,
                posted_at=(NOW - timedelta(hours=hours_old)).isoformat())
    store.save_posting(p)
    if decision:
        (store.job_dir(p.job_id) / "score.json").write_text(json.dumps(
            {"job_id": p.job_id, "decision": decision, "fit": fit, "category": category, "tier": "C"}))
    if status != "found":
        store.set_status(p.job_id, status, "test")
    return p.job_id


def events(result: dict | None) -> list[str]:
    text = "RESULT: " + json.dumps(result) if result is not None else "no result"
    return [json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "s",
                        "result": text})]


class Fake:
    def __init__(self, settings, modes=None, default="queued"):
        self.s, self.modes, self.default, self.calls = settings, modes or {}, default, []

    def __call__(self, cmd, cwd, env, timeout_s, stream_path):
        jid = Path(cmd[-1].splitlines()[0].split()[1]).name
        self.calls.append(jid)
        mode = self.modes.get(jid, self.default)
        Path(stream_path).write_text("{}")
        store = Store(self.s)
        if mode in ("queued", "needs_review", "skipped"):
            store.set_status(jid, mode, "fake prepare")
            return parse_stream(events({"skill": "prepare-job", "job_id": jid, "status": mode}))
        if mode == "lie":  # RESULT says queued, status.json was never updated
            return parse_stream(events({"skill": "prepare-job", "job_id": jid, "status": "queued"}))
        if mode == "lie_prepared":  # wrote a passing prepare.json but left status.json at scored
            (store.job_dir(jid) / "prepare.json").write_text(json.dumps({"qa_pass": True, "status": "queued"}))
            return parse_stream(events({"skill": "prepare-job", "job_id": jid, "status": "queued"}))
        if mode == "origin":  # the AI marks its own bullet user-written (DEC-018 amendment: never allowed)
            store.set_status(jid, "queued", "fake prepare")
            (store.job_dir(jid) / "resume.json").write_text(json.dumps({"schema_version": 1, "experience": [
                {"id": "experience-1", "source": "acme", "bullets": [
                    {"id": "experience-1.b1", "text": "Invented a claim", "origin": "user"}]}]}))
            return parse_stream(events({"skill": "prepare-job", "job_id": jid, "status": "queued", "qa_pass": True}))
        if mode == "origin_lie":  # marks origin, writes a passing prepare.json, but RESULT disagrees with status.json
            (store.job_dir(jid) / "prepare.json").write_text(json.dumps({"qa_pass": True, "status": "queued"}))
            (store.job_dir(jid) / "resume.json").write_text(json.dumps({"schema_version": 1, "experience": [
                {"id": "experience-1", "source": "acme", "bullets": [
                    {"id": "experience-1.b1", "text": "Invented a claim", "origin": "user"}]}]}))
            return parse_stream(events({"skill": "prepare-job", "job_id": jid, "status": "queued", "qa_pass": True}))
        if mode == "garbage":
            return parse_stream(events(None))
        if mode == "usage_limit":
            r = parse_stream([json.dumps({"type": "result", "is_error": True, "result": "hit your limit"})])
            r.exit_code = 1
            return r
        if mode == "score_ok":
            (store.job_dir(jid) / "score.json").write_text(json.dumps({"decision": "prepare", "fit": 80}))
            return parse_stream(events({"job_id": jid, "decision": "prepare"}))
        if mode == "score_garbage":
            return parse_stream(events(None))
        raise AssertionError(mode)


def batch(settings, kind, fake, max_jobs=5, **runs):
    settings.pipeline = {**settings.pipeline, "runs": {**(settings.pipeline.get("runs") or {}),
                                                       "preflight_doctor": False, **runs}}
    cfg = load_runs_config(settings)
    return run_batch(settings, kind, budget_for(cfg, kind, max_jobs=max_jobs), cfg=cfg, invoke=fake,
                     now=lambda: NOW)


@pytest.fixture
def store(settings):
    return Store(settings)


def test_prepare_selects_scored_prepare_jobs_by_fit(settings, store):
    low = add_job(store, 1, company="A", fit=70)
    high = add_job(store, 2, company="B", fit=95)
    add_job(store, 3, company="C", decision="skip")
    add_job(store, 4, company="D", status="queued")
    unscored = add_job(store, 5, company="E", decision=None, status="found")
    fake = Fake(settings)
    rec = batch(settings, "prepare", fake)
    assert fake.calls == [high, low] and rec["stop_reason"] == "completed"
    assert unscored not in fake.calls
    assert store.get_status(high) == "queued"


def test_found_job_with_prepare_score_is_a_candidate(settings, store):
    jid = add_job(store, 1, status="found")
    sel, _ = select_candidates(settings, "prepare", load_runs_config(settings), NOW)
    assert [c["job_id"] for c in sel] == [jid]


def test_prepared_job_with_qa_pass_is_not_redone(settings, store):
    jid = add_job(store, 1)
    (store.job_dir(jid) / "prepare.json").write_text(json.dumps({"qa_pass": True}))
    sel, _ = select_candidates(settings, "prepare", load_runs_config(settings), NOW)
    assert sel == []


def test_company_gate_blocked_job_is_passed_over_without_a_call(settings, store):
    a = add_job(store, 1, company="Acme", fit=90)
    b = add_job(store, 2, company="Acme", fit=85)
    c = add_job(store, 3, company="Acme", fit=80)  # cap 2 per company: the third waits
    fake = Fake(settings)
    rec = batch(settings, "prepare", fake)
    assert fake.calls == [a, b] and rec["counters"]["gated"] == 1
    assert store.get_status(c) == "scored"  # untouched, never bulk-skipped


def test_result_that_disagrees_with_status_json_is_invalid(settings, store):
    jid = add_job(store, 1)
    batch(settings, "prepare", Fake(settings, default="lie"))
    (att,) = RunStore(settings).load_attempts(RunStore(settings).list_runs()[0]["id"])
    assert att["outcome"] == "invalid_result" and "status.json" in att["detail"]
    assert jid


def test_ai_prepare_cannot_mark_bullets_user_written(settings, store):
    """DEC-018 amendment: the tailor path strips `origin` from the AI's résumé and fails the attempt, so the
    bullet reads as unsourced (hard QA fail) and never ships as user-written."""
    jid = add_job(store, 1)
    batch(settings, "prepare", Fake(settings, default="origin"))
    (att,) = RunStore(settings).load_attempts(RunStore(settings).list_runs()[0]["id"])
    assert att["outcome"] == "invalid_result" and "origin" in att["detail"] and "experience-1.b1" in att["detail"]
    rj = json.loads((store.job_dir(jid) / "resume.json").read_text())
    assert "origin" not in rj["experience"][0]["bullets"][0]


def test_failed_prepare_still_strips_ai_origin_so_apply_refuses(settings, store):
    """A prepare that fails for another reason (here a RESULT/status mismatch) must not leave an AI origin mark
    behind for the apply gate to accept."""
    from careeros.runs.runner import prepared_ok
    jid = add_job(store, 1)
    batch(settings, "prepare", Fake(settings, default="origin_lie"))
    (att,) = RunStore(settings).load_attempts(RunStore(settings).list_runs()[0]["id"])
    assert att["outcome"] == "invalid_result" and "status.json" in att["detail"]
    rj = json.loads((store.job_dir(jid) / "resume.json").read_text())
    assert "origin" not in rj["experience"][0]["bullets"][0]
    assert prepared_ok(settings, store, jid, "apply") is False


def _base_and_job(tmp_path, store, job_text):
    from types import SimpleNamespace

    from careeros import match
    jid = add_job(store, 1)
    jd, root = store.job_dir(jid), SimpleNamespace(root=tmp_path)  # the base résumé lives in tmp, not examples/
    rdir = tmp_path / "profile" / "resumes" / "r1"
    (rdir / "v1").mkdir(parents=True)
    (rdir / "meta.json").write_text("{}")
    base = match._vdir(root, "r1", 1)
    bullet = {"id": "experience-1.b1", "text": "Mentored new team members", "origin": "user"}
    (base / "resume.json").write_text(json.dumps({"experience": [{"id": "experience-1", "bullets": [bullet]}]}))
    (jd / "resume_choice.json").write_text(json.dumps({"action": "tweak", "rid": "r1", "version": 1}))
    (jd / "resume.json").write_text(json.dumps({"experience": [{"id": "experience-1", "bullets": [
        {**bullet, "text": job_text}]}]}))
    return match, jd, root


@pytest.mark.parametrize("action", ["reuse", "tweak"])
def test_strip_ai_origin_keeps_the_base_versions_user_mark(tmp_path, store, action):
    match, jd, root = _base_and_job(tmp_path, store, "Mentored new team members")
    (jd / "resume_choice.json").write_text(json.dumps({"action": action, "rid": "r1", "version": 1}))
    assert match.strip_ai_origin(root, jd) == []
    assert json.loads((jd / "resume.json").read_text())["experience"][0]["bullets"][0]["origin"] == "user"


def test_strip_ai_origin_drops_the_mark_when_the_ai_edited_the_text(tmp_path, store):
    match, jd, root = _base_and_job(tmp_path, store, "Mentored and managed the whole org")
    assert match.strip_ai_origin(root, jd) == ["experience-1.b1"]
    assert "origin" not in json.loads((jd / "resume.json").read_text())["experience"][0]["bullets"][0]


def test_strip_ai_origin_drops_the_mark_when_the_ai_moved_the_bullet_to_another_entry(tmp_path, store):
    match, jd, root = _base_and_job(tmp_path, store, "Mentored new team members")
    doc = json.loads((jd / "resume.json").read_text())
    doc["experience"][0]["id"] = "experience-2"  # same bullet id + text, different parent entry
    (jd / "resume.json").write_text(json.dumps(doc))
    assert match.strip_ai_origin(root, jd) == ["experience-1.b1"]
    assert "origin" not in json.loads((jd / "resume.json").read_text())["experience"][0]["bullets"][0]


def test_failed_job_is_retried_once_then_becomes_an_action_item(settings, store):
    jid = add_job(store, 1, status="found", decision=None)
    first = batch(settings, "score", Fake(settings, default="score_garbage"))
    assert first["counters"]["failed"] == 1
    f = Failures(RunStore(settings))
    assert f.get("score", jid)["count"] == 1
    sel, _ = select_candidates(settings, "score", load_runs_config(settings), NOW, retry_ids=f.retry_ids("score", 2))
    assert "retry" in sel[0]["why"]

    fake = Fake(settings, default="score_garbage")
    second = batch(settings, "score", fake)
    assert fake.calls == [jid] and second["counters"]["failed"] == 1
    items = Tracker(settings=settings).list_action_items()
    assert len(items) == 1 and items[0]["JobID"] == jid and "score" in items[0]["What to do"]

    fake3 = Fake(settings, default="score_garbage")
    third = batch(settings, "score", fake3)
    assert fake3.calls == [] and third["stop_reason"] == "completed"
    assert len(Tracker(settings=settings).list_action_items()) == 1  # deduped, not re-added
    assert store.get_status(jid) == "found"  # never bulk-skipped


def test_success_clears_the_failure(settings, store):
    jid = add_job(store, 1, status="found", decision=None)
    batch(settings, "score", Fake(settings, default="score_garbage"))
    batch(settings, "score", Fake(settings, default="score_ok"))
    assert Failures(RunStore(settings)).get("score", jid) is None


def test_system_stops_do_not_count_against_the_job(settings, store):
    jid = add_job(store, 1)
    rec = batch(settings, "prepare", Fake(settings, default="usage_limit"))
    assert rec["stop_reason"] == "usage_limit"
    assert Failures(RunStore(settings)).get("prepare", jid) is None


def test_retry_limit_is_configurable(settings, store):
    jid = add_job(store, 1, status="found", decision=None)
    for _ in range(2):
        batch(settings, "score", Fake(settings, default="score_garbage"), retry={"max_attempts": 3})
    assert Tracker(settings=settings).list_action_items() == []
    assert jid


def test_daily_cap_stops_prepare_when_the_backlog_fills_it(settings, store):
    settings.targets = {**settings.targets, "volume": {**settings.targets["volume"],
                                                        "max_applications_per_day": 1, "season_multiplier": {}}}
    add_job(store, 1, company="A", fit=90)
    add_job(store, 2, company="B", fit=80)
    fake = Fake(settings)
    rec = batch(settings, "prepare", fake)
    assert rec["stop_reason"] == "daily_cap" and len(fake.calls) == 1


def test_daily_cap_stop_can_be_turned_off(settings, store):
    settings.targets = {**settings.targets, "volume": {**settings.targets["volume"],
                                                        "max_applications_per_day": 1, "season_multiplier": {}}}
    add_job(store, 1, company="A", fit=90)
    add_job(store, 2, company="B", fit=80)
    rec = batch(settings, "prepare", Fake(settings), prepare={"stop_at_daily_cap": False})
    assert rec["stop_reason"] == "completed"



def test_failure_that_leaves_the_job_unselectable_is_an_action_item_at_once(settings, store):
    jid = add_job(store, 1)
    rec = batch(settings, "prepare", Fake(settings, default="lie_prepared"))
    assert rec["counters"]["failed"] == 1
    sel, _ = select_candidates(settings, "prepare", load_runs_config(settings), NOW)
    assert sel == []  # prepare.json says qa_pass: no run will ever pick it again
    items = Tracker(settings=settings).list_action_items()
    assert len(items) == 1 and items[0]["JobID"] == jid and "by hand" in items[0]["What to do"]
    assert "careeros" not in items[0]["What to do"] and "`careeros run show " in items[0]["Detail"]


def test_gate_non_deferral_skips_the_job_with_the_reason(settings, store):
    jid = add_job(store, 1, category="product_manager")  # excluded category -> not_similar
    fake = Fake(settings)
    rec = batch(settings, "prepare", fake)
    assert fake.calls == [] and rec["counters"]["gated"] == 1
    st = json.loads((store.job_dir(jid) / "status.json").read_text())
    assert st["status"] == "skipped" and st["history"][-1]["note"].startswith("company not_similar")


def test_gate_deferral_only_passes_over(settings, store):
    add_job(store, 1, company="Acme", fit=90)
    add_job(store, 2, company="Acme", fit=85)
    c = add_job(store, 3, company="Acme", fit=80)
    batch(settings, "prepare", Fake(settings))
    assert store.get_status(c) == "scored"


def test_prepare_warns_when_the_company_still_has_unscored_jobs(settings, store):
    add_job(store, 1, company="Acme")
    add_job(store, 2, company="Acme", decision=None, status="found")
    lines = []
    settings.pipeline = {**settings.pipeline, "runs": {"preflight_doctor": False}}
    cfg = load_runs_config(settings)
    rec = run_batch(settings, "prepare", budget_for(cfg, "prepare"), cfg=cfg, invoke=Fake(settings),
                    now=lambda: NOW, echo=lines.append)
    assert any("Acme" in w and "unscored" in w for w in rec["warnings"])
    assert any("unscored" in line for line in lines)
    assert "unscored" in RunStore(settings).read_log(rec["id"])


def test_run_apply_needs_a_job_id(settings):
    """No bulk apply: `run apply` without --job is refused before anything is ranked or called."""
    settings.pipeline = {**settings.pipeline, "runs": {**(settings.pipeline.get("runs") or {}),
                                                       "preflight_doctor": False}}
    cfg = load_runs_config(settings)
    with pytest.raises(ValueError, match="--job"):
        run_batch(settings, "apply", budget_for(cfg, "apply", max_jobs=1, max_minutes=30), cfg=cfg,
                  invoke=Fake(settings), now=lambda: NOW)
    assert not any((settings.paths["jobs_dir"].parent / "runs").glob("2*"))


@pytest.mark.parametrize("text", ["{not json", json.dumps({"schema_version": 2, "experience": []})])
def test_apply_gate_fails_closed_on_unreadable_resume(settings, store, text):
    """A malformed or unsupported-schema resume.json skips bullet_fidelity; apply must not treat that as a pass."""
    from careeros.runs.runner import prepared_ok
    jid = add_job(store, 1)
    (store.job_dir(jid) / "prepare.json").write_text(json.dumps({"qa_pass": True}))
    (store.job_dir(jid) / "resume.json").write_text(text)
    assert prepared_ok(settings, store, jid, "apply") is False


@pytest.mark.parametrize("flag", [True, False])
def test_dec_021_run_batch_passes_force_tailor_to_the_resume_pick(settings, store, monkeypatch, flag):
    # regression: run_batch once dropped force_tailor, so "Tailor instead" silently reused the résumé
    from careeros import match
    seen = []
    monkeypatch.setattr(match, "pick", lambda s, d, force_tailor=False: seen.append(force_tailor) or
                        {"action": "tailor", "reason": "test"})
    jid = add_job(store, 1)
    settings.pipeline = {**settings.pipeline, "runs": {**(settings.pipeline.get("runs") or {}),
                                                       "preflight_doctor": False}}
    cfg = load_runs_config(settings)
    run_batch(settings, "prepare", budget_for(cfg, "prepare", max_jobs=1), cfg=cfg, invoke=Fake(settings),
              now=lambda: NOW, job_ids=[jid], force=True, force_tailor=flag)
    assert seen == [flag]


@pytest.mark.parametrize("force", [True, False])
def test_run_prepare_passes_force_to_the_skill(settings, store, force):
    # regression: `run prepare --force --job X` let the job through but called the skill without --force, so its
    # re-run guard (prepare.json qa_pass: true) printed the old RESULT and nothing was rebuilt
    jid = add_job(store, 1)
    settings.pipeline = {**settings.pipeline, "runs": {**(settings.pipeline.get("runs") or {}),
                                                       "preflight_doctor": False}}
    cfg = load_runs_config(settings)
    seen = []
    fake = Fake(settings)
    def spy(cmd, *a, **kw):
        seen.append(cmd[-1].splitlines()[0])
        return fake(cmd, *a, **kw)
    run_batch(settings, "prepare", budget_for(cfg, "prepare", max_jobs=1), cfg=cfg, invoke=spy,
              now=lambda: NOW, job_ids=[jid], force=force)
    assert len(seen) == 1 and seen[0].endswith(" --force") is force


def test_freeing_held_jobs_failure_only_warns(settings, monkeypatch):
    """A locked tracker while freeing held jobs must not cost the night's prepare run."""
    import careeros.company_policy as company_policy

    def boom(*a, **k):
        raise OSError("tracker locked")

    monkeypatch.setattr(company_policy, "requeue", boom)
    store = Store(settings)
    jid = add_job(store, 1)
    fake = Fake(settings)
    rec = batch(settings, "prepare", fake)
    assert fake.calls == [jid]
    assert any("company slot open again" in w and "tracker locked" in w for w in rec["warnings"])


def test_a_user_rejected_skip_frees_the_company_slot(settings):
    """score.json still says company_cap after the user said no: the user's note wins, the job is never requeued."""
    from careeros.company_policy import DEFERRED_REASONS, load_records

    store = Store(settings)
    ids = [add_job(store, n) for n in (1, 2)]
    for jid, note in zip(ids, ("user: pay band too senior", "company_cap: 2 of 2"), strict=True):
        path = store.job_dir(jid) / "score.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "skip_reason": "company_cap"}))
        store.set_status(jid, "skipped", note)
    got = {r.job_id: r.skip_reason for r in load_records(settings)}
    assert got[ids[0]] not in DEFERRED_REASONS and got[ids[1]] == "company_cap"


def _say(store, jid, text):
    f = store.job_dir(jid) / "posting.json"
    f.write_text(json.dumps({**json.loads(f.read_text()), "description_text": text}))


def test_prepare_skips_scored_jobs_that_ask_for_too_many_years(settings, store):
    """Jobs scored before a filter fix are checked again, so an old miss is never prepared."""
    bad, ok = add_job(store, 1, company="Acme", fit=95), add_job(store, 2, company="Globex")
    _say(store, bad, "What you'll bring: 7+ years building backend systems")
    fake = Fake(settings)
    batch(settings, "prepare", fake)
    assert fake.calls == [ok] and store.get_status(bad) == "skipped"
    note = json.loads((store.job_dir(bad) / "status.json").read_text())["history"][-1]["note"]
    assert note.startswith("yoe_gt_")
    assert store._read(bad, "score.json")["fit"] == 95  # the score survives, so the skip can be undone


def test_a_years_skip_the_user_undid_stays_undone(settings, store):
    jid = add_job(store, 1)
    _say(store, jid, "What you'll bring: 7+ years building backend systems")
    batch(settings, "prepare", Fake(settings))
    store.set_status(jid, "scored", "user wants this one")
    fake = Fake(settings)
    batch(settings, "prepare", fake)
    assert fake.calls == [jid]


def test_a_prepare_dry_run_skips_nothing(settings, store):
    jid = add_job(store, 1)
    _say(store, jid, "What you'll bring: 7+ years building backend systems")
    cfg = load_runs_config(settings)
    run_batch(settings, "prepare", budget_for(cfg, "prepare"), cfg=cfg, invoke=Fake(settings), now=lambda: NOW,
              dry_run=True)
    assert store.get_status(jid) == "scored"


class Board:
    """Fake board fetch: (ats, slug) -> the ats_job_ids still listed, or an exception to raise."""
    def __init__(self, boards):
        self.boards, self.calls = boards, []

    def __call__(self, ats, slug):
        self.calls.append((ats, slug))
        got = self.boards[(ats, slug)]
        if isinstance(got, Exception):
            raise got
        return got


def test_a_posting_gone_from_its_board_gives_its_slot_to_the_next_job(settings, store, monkeypatch):
    from careeros.runs import service
    gone, ok = add_job(store, 1, fit=95, slug="acme"), add_job(store, 2, slug="acme")
    board = Board({("greenhouse", "acme"): {"id2"}})
    monkeypatch.setattr(service, "board_job_ids", board)
    fake = Fake(settings)
    rec = batch(settings, "prepare", fake, max_jobs=1)
    assert fake.calls == [ok] and store.get_status(gone) == "skipped"
    note = json.loads((store.job_dir(gone) / "status.json").read_text())["history"][-1]["note"]
    assert note.startswith("closed:")
    assert rec["board_check"] == {"checked": 2, "gone": 1, "unknown": 0, "gone_pct": 50.0}


def test_an_unreachable_board_never_blocks_preparing(settings, store, monkeypatch):
    from careeros.runs import service
    from careeros.scout.base import FetchError
    jid = add_job(store, 1, slug="acme")
    monkeypatch.setattr(service, "board_job_ids", Board({("greenhouse", "acme"): FetchError("timeout")}))
    fake = Fake(settings)
    rec = batch(settings, "prepare", fake)
    assert fake.calls == [jid]
    assert rec["board_check"]["unknown"] == 1 and rec["board_check"]["gone"] == 0
    assert any("board check" in w for w in rec["warnings"])


def test_one_board_call_serves_every_job_on_that_board(settings, store, monkeypatch):
    from careeros.runs import service
    ids = [add_job(store, n, slug="acme") for n in (1, 2)]
    board = Board({("greenhouse", "acme"): {"id1", "id2"}})
    monkeypatch.setattr(service, "board_job_ids", board)
    fake = Fake(settings)
    batch(settings, "prepare", fake)
    assert sorted(fake.calls) == sorted(ids) and board.calls == [("greenhouse", "acme")]


def test_an_empty_board_or_unknown_source_is_not_proof_of_closing(settings, store, monkeypatch):
    """Skip only when certain: an empty listing (API glitch) or a posting without a board slug carries on."""
    from careeros.runs import service
    a, b = add_job(store, 1, slug="acme"), add_job(store, 2)
    monkeypatch.setattr(service, "board_job_ids", Board({("greenhouse", "acme"): set()}))
    fake = Fake(settings)
    batch(settings, "prepare", fake)
    assert sorted(fake.calls) == sorted([a, b])


def test_a_closed_skip_the_user_undid_stays_undone(settings, store, monkeypatch):
    from careeros.runs import service
    jid = add_job(store, 1, slug="acme")
    monkeypatch.setattr(service, "board_job_ids", Board({("greenhouse", "acme"): {"other"}}))
    batch(settings, "prepare", Fake(settings))
    assert store.get_status(jid) == "skipped"
    store.set_status(jid, "scored", "user: still open, I checked")
    fake = Fake(settings)
    batch(settings, "prepare", fake)
    assert fake.calls == [jid]


def test_board_job_ids_reads_the_adapter(monkeypatch):
    from careeros.runs import service
    from careeros.scout.greenhouse import GreenhouseAdapter
    monkeypatch.setattr(GreenhouseAdapter, "fetch", lambda self, board: [
        Posting(company="", title="t", ats="greenhouse", ats_job_id="7", url="u")])
    assert service.board_job_ids("greenhouse", "acme") == {"7"}
    assert service.board_job_ids("workday", "acme") is None


def test_board_telemetry_survives_a_run_that_raises(settings, store, monkeypatch):
    from careeros.runs import service
    gone, nxt = add_job(store, 1, fit=95, slug="acme"), add_job(store, 2, slug="acme")
    monkeypatch.setattr(service, "board_job_ids", Board({("greenhouse", "acme"): {"id2"}}))

    def boom(*a, **k):
        raise RuntimeError("invoke crashed")
    with pytest.raises(RuntimeError):
        batch(settings, "prepare", boom)
    run = RunStore(settings).list_runs("prepare")[0]
    assert run["board_check"] == {"checked": 2, "gone": 1, "unknown": 0, "gone_pct": 50.0}


def test_an_eu_board_is_never_judged_from_the_us_api(settings, store, monkeypatch):
    from careeros.runs import service
    jid = add_job(store, 1, slug="acme")
    f = store.job_dir(jid) / "posting.json"
    f.write_text(json.dumps({**json.loads(f.read_text()), "url": "https://job-boards.eu.greenhouse.io/acme/jobs/1"}))
    board = Board({("greenhouse", "acme"): {"other"}})
    monkeypatch.setattr(service, "board_job_ids", board)
    fake = Fake(settings)
    batch(settings, "prepare", fake)
    assert fake.calls == [jid] and board.calls == []
