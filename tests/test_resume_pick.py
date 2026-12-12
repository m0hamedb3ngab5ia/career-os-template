"""TASK-011 / REQ-112, REQ-113, DEC-007: résumé pick (reuse / tweak / tailor) before prepare-job."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import make_temp_root

from careeros import match, resumes
from careeros.config import Settings
from careeros.qa import Checker

pytestmark = pytest.mark.unit

PDF = b"%PDF-1.4\nnot really a pdf\n"
SKILLS = ["Python", "Kafka", "PostgreSQL", "React", "TypeScript"]


def _job(root: Path, jid: str, required: list[str] | None = SKILLS) -> Path:
    d = root / "data" / "jobs" / jid
    d.mkdir(parents=True)
    (d / "posting.json").write_text(json.dumps({"job_id": jid, "company": "Acme", "title": "Backend Engineer"}))
    (d / "score.json").write_text(json.dumps({"required_skills": required or [], "category": "swe_backend"}))
    return d


def _resume(root: Path, name: str, text: str) -> str:
    rid = resumes.add(root, "cv.pdf", PDF, name=name)["rid"]
    resumes.add_text(root, rid, text, author="user", source="edit")
    return rid


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return make_temp_root(tmp_path / "repo")


def test_req_112_best_above_threshold_is_reused_and_linked(root):
    _resume(root, "Main", "Python backend engineer")
    rid = _resume(root, "Backend", "Python Kafka PostgreSQL React TypeScript backend engineer")
    d = _job(root, "j1")
    c = match.pick(Settings.load(root), d)
    assert c["action"] == "reuse" and c["rid"] == rid and c["score"] == 100 and c["author"] == "user"
    assert json.loads((d / "resume_choice.json").read_text()) == c
    assert "Kafka" in (d / "resume.txt").read_text()
    assert json.loads((d / "resume.json").read_text())["reused"]["rid"] == rid


def test_req_113_tweak_when_worth_it_then_saved_variant_is_reused(root):
    s = Settings.load(root)
    match.save_tailored(s, _tailored_job(root, "j0", text="Python backend engineer"))  # 30 vs threshold 70
    d1 = _job(root, "j1")
    c = match.pick(s, d1)
    assert c["action"] == "tweak" and c["score"] == 30 and c["estimate"] == 100
    assert sorted(c["add_bullet_ids"]) == ["acme.1", "acme.2"]  # master.yaml ids only, <= 3
    (d1 / "resume.txt").write_text("Python Kafka PostgreSQL React TypeScript backend engineer")
    (d1 / "resume.json").write_text(json.dumps({"bullets": [{"id": "acme.1", "text": "x"}]}))
    meta = match.save_tailored(s, d1)
    assert meta["type"] == "tailored" and meta["category"] == "swe_backend"
    assert meta["versions"][0]["author"] == "ai" and meta["versions"][0]["source"] == "job:j1"
    c2 = match.pick(s, _job(root, "j2"))
    assert c2["action"] == "reuse" and c2["rid"] == meta["rid"] and c2["author"] == "ai"


def test_tailor_when_no_bullet_helps_and_when_unscored(root):
    _resume(root, "Main", "Python backend engineer")
    s = Settings.load(root)
    c = match.pick(s, _job(root, "j1", ["Rust", "Haskell"]))
    assert c["action"] == "tailor" and "tweak" in c["reason"]
    u = match.pick(s, _job(root, "j2", None))
    assert u["action"] == "tailor" and u["scored"] is False


def test_save_tailored_only_for_tailor_or_tweak(root):
    _resume(root, "Backend", "Python Kafka PostgreSQL React TypeScript backend engineer")
    s = Settings.load(root)
    d = _job(root, "j1")
    match.pick(s, d)  # reuse
    assert match.save_tailored(s, d) is None


def test_dec_007_user_reuse_skips_bullet_trace_checks(root):
    _resume(root, "Backend", "Python Kafka PostgreSQL React TypeScript backend engineer, 7 years")
    d = _job(root, "j1")
    match.pick(Settings.load(root), d)
    ck = Checker(d, root)
    ck.check_bullet_fidelity()
    ck.check_numbers()
    by = {x["check"]: x for x in ck.checks}
    assert by["bullet_fidelity"].get("skipped")
    assert "number_audit:resume.txt" not in by
    assert "resume.json" not in ck._cited_ids()


FULL = "Python Kafka PostgreSQL React TypeScript backend engineer"


def _tailored_job(root: Path, jid: str, text: str = FULL, pdf: bool = True) -> Path:
    """A job prepared by tweak/tailor: resume.txt + resume.json with master ids (+ resume.pdf)."""
    d = _job(root, jid)
    (d / "resume_choice.json").write_text(json.dumps({"action": "tailor"}))
    (d / "resume.txt").write_text(text)
    (d / "resume.json").write_text(json.dumps({"bullets": [{"id": "acme.1", "text": "x"}]}))
    if pdf:
        (d / "resume.pdf").write_bytes(PDF)
    return d


def test_must1_reuse_without_pdf_removes_stale_job_pdf(root):
    _resume(root, "Backend", FULL)  # DOCX/text-only version: no original.pdf in its latest version
    d = _job(root, "j1")
    (d / "resume.pdf").write_bytes(b"%PDF stale tailored")
    (d / "resume.tex").write_text("stale")
    assert match.pick(Settings.load(root), d)["action"] == "reuse"
    assert not (d / "resume.pdf").exists() and not (d / "resume.tex").exists()


def test_must2_reuse_copies_the_versions_snapshot_not_the_source_jobs_current_files(root):
    s = Settings.load(root)
    d1 = _tailored_job(root, "j1")
    meta = match.save_tailored(s, d1)
    vdir = resumes._dir(root, meta["rid"]) / "v1"
    assert (vdir / "resume.json").exists() and (vdir / "resume.pdf").exists()
    (d1 / "resume.json").write_text(json.dumps({"bullets": [{"id": "OTHER", "text": "y"}]}))  # job A re-prepared
    (d1 / "resume.pdf").write_bytes(b"%PDF new")
    d2 = _job(root, "j2")
    assert match.pick(s, d2)["action"] == "reuse"
    assert "acme.1" in (d2 / "resume.json").read_text() and (d2 / "resume.pdf").read_bytes() == PDF


def test_must3_reuse_skip_only_while_resume_txt_is_the_reused_text(root):
    _resume(root, "Backend", FULL + ", 7 years")
    d = _job(root, "j1")
    c = match.pick(Settings.load(root), d)
    assert c["text_sha256"]
    assert Checker(d, root).user_reuse
    (d / "resume.txt").write_text("AI regenerated résumé, 12 years")
    assert not Checker(d, root).user_reuse


def test_should_tweak_cap_enforced_by_qa(root):
    s = Settings.load(root)
    base = _tailored_job(root, "j0", text="Python backend engineer")
    meta = match.save_tailored(s, base)
    d = _job(root, "j1")
    c = match.pick(s, d)
    assert c["action"] == "tweak" and c["rid"] == meta["rid"]
    allowed = c["add_bullet_ids"]
    (d / "resume.json").write_text(json.dumps({"bullets": [{"id": i, "text": "x"} for i in ["acme.1", *allowed]]}))
    ck = Checker(d, root)
    ck.check_tweak_cap()
    assert ck.checks[-1]["ok"], ck.checks[-1]
    (d / "resume.json").write_text(json.dumps({"bullets": [{"id": i, "text": "x"} for i in ["acme.1", "zzz.9"]]}))
    ck = Checker(d, root)
    ck.check_tweak_cap()
    assert not ck.checks[-1]["ok"] and ck.checks[-1]["level"] == "hard"


def test_should_no_tweak_from_user_authored_base(root):
    _resume(root, "Main", "Python backend engineer")  # user upload: no resume.json -> no tweak base
    c = match.pick(Settings.load(root), _job(root, "j1"))
    assert c["action"] == "tailor"


def test_should_re_prepare_replaces_jobs_tailored_version(root):
    s = Settings.load(root)
    d = _tailored_job(root, "j1")
    m1 = match.save_tailored(s, d)
    m2 = match.save_tailored(s, d)
    assert m1["rid"] == m2["rid"] and [v["n"] for v in m2["versions"]] == [1, 2]
    assert len([r for r in resumes.list_resumes(root) if r["type"] == "tailored"]) == 1


def _v1_tweak(root: Path, base: dict, tweak: dict, add: list[str]) -> Checker:
    """Base version v1 of résumé `r1` + a job tweaking it; returns the Checker after check_tweak_cap."""
    vdir = root / "profile" / "resumes" / "r1" / "v1"
    vdir.mkdir(parents=True)
    (vdir / "resume.json").write_text(json.dumps(base))
    d = _job(root, "j1")
    (d / "resume_choice.json").write_text(json.dumps({"action": "tweak", "rid": "r1", "version": 1,
                                                      "add_bullet_ids": add}))
    (d / "resume.json").write_text(json.dumps(tweak))
    ck = Checker(d, root)
    ck.check_tweak_cap()
    return ck


V1_BASE = {"schema_version": 1, "experience": [{"id": "experience-1", "source": "acme", "bullets": [
    {"id": "experience-1.b1", "source": "acme.1", "text": "x"},
    {"id": "experience-1.b2", "text": "hand-written"}]}]}


def test_should_tweak_cap_v1_base_and_v1_tweak_with_one_change_passes(root):
    tweak = json.loads(json.dumps(V1_BASE))
    tweak["experience"][0]["bullets"].append({"id": "experience-1.b3", "source": "acme.2", "text": "y"})
    ck = _v1_tweak(root, V1_BASE, tweak, ["acme.2"])
    assert ck.checks[-1]["ok"], ck.checks[-1]


def test_must_tweak_cap_counts_unsourced_added_bullets(root):
    tweak = json.loads(json.dumps(V1_BASE))
    tweak["experience"][0]["bullets"] += [{"id": f"new{i}", "text": f"made up {i}"} for i in range(4)]
    ck = _v1_tweak(root, V1_BASE, tweak, [])
    assert not ck.checks[-1]["ok"] and ck.checks[-1]["level"] == "hard", ck.checks[-1]
    assert "new3" in ck.checks[-1]["detail"] and "acme.1" not in ck.checks[-1]["detail"]


def test_must_tweak_cap_counts_added_bullets_sharing_one_source(root):
    tweak = json.loads(json.dumps(V1_BASE))
    tweak["experience"][0]["bullets"] += [{"id": f"experience-1.n{i}", "source": "acme.2", "text": "y"}
                                          for i in range(4)]
    ck = _v1_tweak(root, V1_BASE, tweak, ["acme.2"])
    assert not ck.checks[-1]["ok"] and ck.checks[-1]["level"] == "hard", ck.checks[-1]


def _pdf(pages: int) -> bytes:
    import io

    from pypdf import PdfWriter
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=612, height=792)
    b = io.BytesIO()
    w.write(b)
    return b.getvalue()


def _settings_with_qa(root: Path, **qa):
    s = Settings.load(root)
    s.qa = {**s.qa, **qa}
    return s


def test_dec_021_preflight_banned_phrase_forces_tailor(root):  # fluff #18: no reuse attempt that QA will fail
    _resume(root, "Backend", "Python Kafka PostgreSQL React TypeScript passionate backend engineer")
    d = _job(root, "j1")
    c = match.pick(_settings_with_qa(root, banned_phrases=["passionate"]), d)
    assert c["action"] == "tailor"
    assert "passionate" in c["reason"] and c["preflight"]["ok"] is False
    assert not (d / "resume.txt").exists()  # nothing linked


def test_dec_021_preflight_page_count_forces_tailor(root):
    rid = _resume(root, "Backend", "Python Kafka PostgreSQL React TypeScript backend engineer")
    d = _job(root, "j1")
    vd = match._vdir(Settings.load(root), rid, resumes.get(root, rid)["versions"][-1]["n"])
    (vd / "resume.pdf").write_bytes(_pdf(4))
    s = _settings_with_qa(root, resume={"max_pages": 1})
    c = match.pick(s, d)
    assert c["action"] == "tailor" and "4 page" in c["reason"]


def test_dec_021_preflight_pass_reuses_and_caches(root):
    rid = _resume(root, "Backend", "Python Kafka PostgreSQL React TypeScript backend engineer")
    d = _job(root, "j1")
    vd = match._vdir(Settings.load(root), rid, resumes.get(root, rid)["versions"][-1]["n"])
    (vd / "resume.pdf").write_bytes(_pdf(1))
    c = match.pick(_settings_with_qa(root, banned_phrases=["passionate"], resume={"max_pages": 1}), d)
    assert c["action"] == "reuse" and c["preflight"]["ok"] is True
    cached = json.loads((d / "preflight.json").read_text())
    assert cached["key"] == c["preflight"]["key"] and cached["ok"] is True


def test_dec_021_force_tailor_skips_scoring_even_when_reuse_fits(root):
    _resume(root, "Backend", "Python Kafka PostgreSQL React TypeScript backend engineer")
    d = _job(root, "j1")
    c = match.pick(Settings.load(root), d, force_tailor=True)
    assert c["action"] == "tailor" and c["reason"] == "user chose tailor"
    assert json.loads((d / "resume_choice.json").read_text()) == c and not (d / "resume.txt").exists()


# --- reuse refreshes master-sourced bullets (a corrected master.yaml fact never comes back from a snapshot) ---
ACME1 = ("Built a **FastAPI** service in **Python** that ingests **Kafka** order events into **PostgreSQL**, "
         "processing **2 million events per day**")
ACME2_SHORT = "Shipped a **React/TypeScript** dashboard for **40 analysts**"


def _stored_v1(root: Path, bullets: list[dict]) -> Path:
    """A tailored résumé saved from job j0 whose resume.json (schema v1) carries `bullets` under Acme."""
    d = _tailored_job(root, "j0")
    doc = {"schema_version": 1, "identity": {"name": "Alex Example"},
           "experience": [{"id": "experience-1", "source": "acme", "company": "Acme", "title": "Software Engineer",
                           "start": "2026-06", "end": "Present", "bullets": bullets}]}
    (d / "resume.json").write_text(json.dumps(doc))
    match.save_tailored(Settings.load(root), d)
    return d


def test_reuse_refreshes_stale_master_bullets_and_rerenders(root):
    import hashlib

    from careeros import qa

    _stored_v1(root, [  # stored before master.yaml was corrected: old numbers in text and in the short variant
        {"id": "experience-1.b1", "source": "acme.1", "text": ACME1.replace("2 million", "3 million")},
        {"id": "experience-1.b2", "source": "acme.2", "text": ACME2_SHORT.replace("40", "45")},
        {"id": "experience-1.b3", "source": "acme.3", "text": "Contributed to containerizing three services"}])
    d = _job(root, "j1")
    c = match.pick(Settings.load(root), d)
    assert c["action"] == "reuse", c
    texts = [b["text"] for b in json.loads((d / "resume.json").read_text())["experience"][0]["bullets"]]
    assert texts == [ACME1, ACME2_SHORT, "Contributed to containerizing three services"]  # trimmed match kept
    txt = (d / "resume.txt").read_text()
    assert "2 million" in txt and "3 million" not in txt and "45" not in txt
    assert c["text_sha256"] == hashlib.sha256((d / "resume.txt").read_bytes()).hexdigest()
    assert qa.bullet_provenance(d, root)["ok"]


@pytest.mark.parametrize("source", ["acme.4", "acme.99"])  # now a placeholder / gone from master.yaml
def test_reuse_rejected_when_bullet_source_is_placeholder_or_gone(root, source):
    _stored_v1(root, [{"id": "experience-1.b1", "source": "acme.1", "text": ACME1},
                      {"id": "experience-1.b2", "source": source, "text": "Was on call for a payments outage"}])
    d = _job(root, "j1")
    c = match.pick(Settings.load(root), d)
    assert c["action"] == "tailor" and source in c["reason"] and c["preflight"]["ok"] is False
    assert not (d / "resume.txt").exists()


def test_reuse_preflight_runs_bullet_fidelity(root):  # an unsourced AI bullet would fail QA: no reuse
    _stored_v1(root, [{"id": "experience-1.b1", "source": "acme.1", "text": ACME1},
                      {"id": "experience-1.b2", "text": "Invented a fact"}])
    d = _job(root, "j1")
    c = match.pick(Settings.load(root), d)
    assert c["action"] == "tailor" and "bullet_fidelity" in json.dumps(c["preflight"])
    assert not (d / "resume.txt").exists()


def test_reuse_preflight_page_counts_the_refreshed_pdf(root, monkeypatch):  # DEC-021: a refresh that adds a page
    real = match._render

    def render(d, pdf):
        text = real(d, pdf=False)
        if pdf:
            (d / "resume.pdf").write_bytes(_pdf(2))
        return text

    monkeypatch.setattr(match, "_render", render)
    _stored_v1(root, [{"id": "experience-1.b1", "source": "acme.1", "text": ACME1.replace("2 million", "3 million")}])
    d = _job(root, "j1")
    c = match.pick(_settings_with_qa(root, resume={"max_pages": 1}), d)
    assert c["action"] == "tailor" and "2 page" in c["reason"], c
    assert not (d / "resume.txt").exists()
