from __future__ import annotations

import json
import os
import shutil
import sys
import zlib
from pathlib import Path

import pytest

from careeros.config import Settings

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
# The shipped example candidate ("Alex Example"): examples/config + examples/profile. Tests use it
# directly and never read the personal, gitignored config/ and profile/ (CI has neither).
EXAMPLE_REPO = ROOT / "examples"

# Fictional boards served by the recorded HTTP fixtures (tests/fixtures/{greenhouse,lever,ashby}.json).
TEST_BOARDS = [
    {"company": "Acme", "ats": "greenhouse", "slug": "acme"},
    {"company": "Lever Co", "ats": "lever", "slug": "leverco"},
    {"company": "Ashby Co", "ats": "ashby", "slug": "ashbyco"},
    {"company": "Custom Co", "ats": "custom", "url": "https://careers.example.com"},
]


@pytest.fixture
def example_settings() -> Settings:
    return Settings.load(EXAMPLE_REPO)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = Settings.load(EXAMPLE_REPO)
    s.paths["jobs_dir"] = tmp_path / "data" / "jobs"
    s.paths["seen_file"] = tmp_path / "data" / "seen.json"
    s.paths["tracker_xlsx"] = tmp_path / "JobTracker.xlsx"
    return s


@pytest.fixture(autouse=True)
def _readiness_off(request, monkeypatch):
    """The apply gate (REQ-103) passes in-process unless a test is marked `readiness`: older apply tests use example
    roots. Subprocess tests reaching an apply path use personalize() + a fake `claude` on PATH instead."""
    if not request.node.get_closest_marker("readiness"):
        import careeros.readiness as r
        monkeypatch.setattr(r, "items", lambda root, *a, **k: [
            {"id": "all", "label": "", "must": True, "done": True, "fix_link": ""}])


@pytest.fixture(autouse=True)
def _submit_recheck_off(request, monkeypatch):
    """`mark_submit_clicked` re-runs QA, cap and company gate on a real job in a real root. Tests with a bare job dir
    skip that unless marked `submit_recheck`."""
    if not request.node.get_closest_marker("submit_recheck"):
        monkeypatch.setattr("careeros.apply.submit.recheck", lambda job_dir: None)


@pytest.fixture(autouse=True)
def _temp_home(tmp_path_factory, monkeypatch):
    """Tests never read the developer's $HOME (e.g. the default `~/.careeros/credentials.yaml`). Playwright still
    finds the installed browsers: its cache path follows $HOME unless PLAYWRIGHT_BROWSERS_PATH is set."""
    if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        cache = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache") / "ms-playwright"
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(cache))
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


def make_temp_root(dest: Path) -> Path:
    """A temp repo root: examples/{config,profile} copied to config/ + profile/, tracker and data paths
    kept inside the root, recorded-fixture boards, and templates/ when the checkout has them."""
    import yaml

    dest.mkdir(parents=True)
    shutil.copytree(EXAMPLE_REPO / "config", dest / "config")
    shutil.copytree(EXAMPLE_REPO / "profile", dest / "profile")
    companies = yaml.safe_load((dest / "config" / "companies.yaml").read_text())
    companies["boards"] = [dict(b) for b in TEST_BOARDS]
    (dest / "config" / "companies.yaml").write_text(yaml.safe_dump(companies, sort_keys=False))
    pipeline = yaml.safe_load((dest / "config" / "pipeline.yaml").read_text())
    pipeline["paths"]["tracker_xlsx"] = "JobTracker.xlsx"
    (dest / "config" / "pipeline.yaml").write_text(yaml.safe_dump(pipeline, sort_keys=False))
    if (ROOT / "templates").is_dir():
        shutil.copytree(ROOT / "templates", dest / "templates")
    return dest


@pytest.fixture
def temp_root(tmp_path: Path) -> Path:
    return make_temp_root(tmp_path / "repo")


def tectonic_cache() -> Path | None:
    """Tectonic bundle cache the developer opted into via TECTONIC_CACHE_DIR (tests never probe $HOME).
    Unset -> tectonic PDF tests skip; with CAREEROS_LATEX_OFFLINE=1 tectonic never downloads (no network)."""
    env = os.environ.get("TECTONIC_CACHE_DIR")
    cand = Path(env) if env else None
    return cand if cand and cand.is_dir() and any(cand.iterdir()) else None


def ready_env(root: Path, home: Path) -> dict[str, str]:
    """subprocess_env for a root that passes the apply gate (REQ-103): personalize() it and put a stub `claude`
    on PATH. For subprocess tests reaching an apply path (the in-process gate is patched off in conftest)."""
    personalize(root)
    b = home / "fake-bin"
    b.mkdir(parents=True, exist_ok=True)
    (b / "claude").write_text("#!/bin/sh\nexit 0\n")
    (b / "claude").chmod(0o755)
    env = subprocess_env(root, home)
    env["PATH"] = f"{b}{os.pathsep}{env.get('PATH', '')}"
    return env


def subprocess_env(root: Path, home: Path) -> dict[str, str]:
    """Env for `python -m careeros...` subprocesses: temp repo root, temp HOME, src on path, LaTeX offline."""
    env = dict(os.environ)
    env["CAREEROS_ROOT"] = str(root)
    env["HOME"] = str(home)
    env["CAREEROS_LATEX_OFFLINE"] = "1"
    cache = tectonic_cache()
    if cache:
        env["TECTONIC_CACHE_DIR"] = str(cache)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    return env


PY = sys.executable


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def load_script(relpath: str, name: str | None = None):
    """Import a standalone script (e.g. templates/resume/render.py) as a module."""
    import importlib.util

    path = ROOT / relpath
    mod_name = name or "_script_" + relpath.replace("/", "_").removesuffix(".py")
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _mon(v) -> str:
    s = str(v)
    if s == "present":
        return "Present"
    y, _, m = s.partition("-")
    return f"{_MONTHS[int(m) - 1]} {y}" if m else y


def build_resume_json(profile: dict, bullet_ids: list[str], job_id: str = "job000000001",
                      category: str = "swe_backend") -> dict:
    """resume.json (templates/resume/resume_schema.md) built only from `profile` bullets by id."""
    want = set(bullet_ids)

    def pick(entry):
        return [{"id": b["id"], "text": b["text"]} for b in entry.get("bullets") or [] if b["id"] in want]

    exp = [{"id": e["id"], "company": e["company"], "title": e.get("title_display") or e["title"],
            "location": e.get("location", ""), "start": _mon(e["start"]), "end": _mon(e["end"]), "bullets": pick(e)}
           for e in profile["experience"] if pick(e)]
    proj = [{"id": p["id"], "name": p["name"], "date": _mon(p["date"]), "stack": p.get("stack", [])[:3],
             "link": p.get("link"), "links": p.get("links") or [], "bullets": pick(p)}
            for p in profile.get("projects") or [] if pick(p)]
    edu = [{"id": e["id"], "school": e["school"], "degree": e["degree"], "gpa": e.get("gpa"),
            "start": _mon(e["start"]), "end": _mon(e["end"]), "coursework": e.get("coursework", [])}
           for e in profile["education"]]
    ident = {k: profile["identity"].get(k) for k in ("name", "email", "phone", "location", "linkedin", "github", "website")}
    return {
        "identity": ident,
        "summary": None,
        "sections": [{"type": t, "order": i} for i, t in enumerate(["experience", "projects", "education", "skills"], 1)],
        "experience": exp, "projects": proj, "education": edu,
        "skills": {k: list(v) for k, v in profile["skills"].items()},
        "meta": {"job_id": job_id, "category": category, "resume_version": f"{category}-v1", "template": "default"},
    }


# --- a "filled-in" candidate (not the untouched example) -------------------------------------------
# `careeros doctor` and the QA `example_identity` gate fail on the untouched Alex Example data. These
# helpers turn a copied example root into a coherent second fictional candidate, "Sam Candidate".

FILLED_IDENTITY = {
    "name": "Sam Candidate",
    "email": "sam@candidate.dev",
    "phone": "555-020-0142",
    "linkedin": "https://linkedin.com/in/sam-candidate",
    "github": "https://github.com/sam-candidate",
}
# example entry id -> filled-in entry id (bullet ids follow: acme.1 -> northwind.1)
FILLED_IDS = {"acme": "northwind", "initech_intern": "contoso_intern", "widgetizer": "tasklight",
              "state_u": "lakeside_u", "acm": "robotics_club"}


def _yaml_rw(path: Path, fn) -> None:
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    fn(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def personalize_identity(root: Path) -> Path:
    """Replace only the example identity (name, email, phone, links) in root/profile/master.yaml.
    Entry and bullet ids stay the example's, so example artifacts (COVER_LETTER, bullet lists) still trace."""
    _yaml_rw(root / "profile" / "master.yaml", lambda d: d["identity"].update(FILLED_IDENTITY))
    return root


def add_master_resume(root: Path) -> Path:
    """A master résumé in profile/resumes (DEC-008 layout): readiness must-have `master_resume` (REQ-102)."""
    d = root / "profile" / "resumes" / "master-0000"
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps(
        {"name": "Master", "type": "master", "rid": "master-0000", "versions": [{"n": 1, "at": "2026-01-01T00:00:00Z"}]}),
        encoding="utf-8")
    (root / "profile" / "master.synced.json").write_text('{"rid": "master-0000", "version": 1}', encoding="utf-8")
    return root


def approve_look(root: Path) -> Path:
    """Approve the master résumé look (readiness must-have `resume_look_approved`)."""
    from careeros import master_sync

    master_sync.approve_look(root)
    return root


def personalize(root: Path) -> Path:
    """A fully filled-in root: new identity, renamed entry/bullet ids (categories follow), edited standard
    answers, one voice sample. YAML is re-dumped, so no `# INSERT` markers survive."""
    personalize_identity(root)

    def _ids(d):
        for sec in ("experience", "projects", "education", "leadership"):
            for e in d.get(sec) or []:
                new = FILLED_IDS.get(e["id"], e["id"])
                for b in e.get("bullets") or []:
                    b["id"] = new + b["id"][len(e["id"]):]
                e["id"] = new
        for q in d.get("metric_questions") or []:
            old, _, n = q["bullet_id"].partition(".")
            q["bullet_id"] = f"{FILLED_IDS.get(old, old)}.{n}"

    _yaml_rw(root / "profile" / "master.yaml", _ids)
    add_master_resume(root)
    approve_look(root)

    def _cats(d):
        for c in d.values():
            if isinstance(c, dict) and c.get("bullet_priority"):
                c["bullet_priority"] = [FILLED_IDS.get(i, i) for i in c["bullet_priority"]]

    _yaml_rw(root / "config" / "categories.yaml", _cats)

    def _answers(d):
        by_key = {a["key"]: a for a in d["answers"]}
        by_key["phone"]["answer"] = FILLED_IDENTITY["phone"]
        by_key["linkedin"]["answer"] = FILLED_IDENTITY["linkedin"]
        by_key["github"]["answer"] = FILLED_IDENTITY["github"]
        by_key["school"]["answer"] = "Lakeside University"

    _yaml_rw(root / "profile" / "standard_answers.yaml", _answers)
    for name in ("targets", "companies"):
        p = root / "config" / f"{name}.yaml"
        _yaml_rw(p, lambda d: None)  # drop comments (and their `# INSERT` markers): "reviewed"
    _yaml_rw(root / "profile" / "confidential_terms.yaml", lambda d: None)
    samples = root / "profile" / "voice" / "samples"
    samples.mkdir(parents=True, exist_ok=True)
    (samples / "letter1.md").write_text("I built the thing because the old one kept breaking.\n")
    return root


def pytest_collection_modifyitems(config, items):
    # CI splits the suite across parallel jobs: CAREEROS_TEST_SHARD=k of CAREEROS_TEST_SHARDS=n keeps the tests
    # whose node-ID hash is k mod n, so the shards are disjoint and together run everything.
    total = int(os.environ.get("CAREEROS_TEST_SHARDS", "1"))
    if total < 2:
        return
    shard = int(os.environ["CAREEROS_TEST_SHARD"])
    keep, drop = [], []
    for item in items:
        (keep if zlib.crc32(item.nodeid.encode()) % total == shard else drop).append(item)
    config.hook.pytest_deselected(items=drop)
    items[:] = keep


def log_user_bullet(root: Path, job_dir: Path, text: str) -> str:
    """DEC-020: a base résumé whose draft change log shows a user wrote `text`; the job's resume_choice.json names
    it, so an `origin: "user"` bullet with that text counts in QA. Returns the rid."""
    from careeros import resumes

    src = job_dir / ".base_resume.json"
    src.write_text(json.dumps({"schema_version": 1, "experience": [{"id": "e", "bullets": []}]}), encoding="utf-8")
    rid = resumes.add_tailored(root, "text", category="x", source="test", files={"resume.json": src})["rid"]
    src.unlink()
    resumes.put_draft(root, rid, {"schema_version": 1, "experience": [{"id": "e", "bullets": [
        {"id": "u", "text": text, "origin": "user"}]}]}, rev=0, author="user")
    (job_dir / "resume_choice.json").write_text(json.dumps({"rid": rid}), encoding="utf-8")
    return rid
