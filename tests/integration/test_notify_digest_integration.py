"""`careeros notify digest --dry-run --html FILE` as a real subprocess on a temp repo (REQ-155)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from conftest import PY, make_temp_root, subprocess_env

pytestmark = pytest.mark.integration


def _run(root: Path, home: Path, *args: str, stdin: str | None = None):
    return subprocess.run([PY, "-m", "careeros.cli", *args], env=subprocess_env(root, home), cwd=root,
                          input=stdin, capture_output=True, text=True, timeout=60)


def test_digest_dry_run_writes_html_with_applied_list(tmp_path):
    root, home = make_temp_root(tmp_path / "repo"), tmp_path / "home"
    home.mkdir()
    alert = json.dumps([{"title": "Backend Engineer", "company": "Acme", "url": "https://www.linkedin.com/jobs/view/42"}])
    r = _run(root, home, "job", "add", "--from-alert", "-", stdin=alert)
    assert r.returncode == 0, r.stderr
    jid = r.stdout.split()[1]
    r = _run(root, home, "tracker", "upsert", jid, "--field", "Status=applied", "--field", "DateApplied=today")
    assert r.returncode == 0, r.stderr
    (root / "data" / "jobs" / jid / "apply_session.json").write_text(
        json.dumps({"job_id": jid, "ats": "greenhouse", "submit_clicked": True}))
    out = tmp_path / "digest.html"
    r = _run(root, home, "notify", "digest", "--dry-run", "--html", str(out))
    assert r.returncode == 0, r.stderr
    assert "Applied for you" in r.stdout and "Backend Engineer" in r.stdout
    page = out.read_text(encoding="utf-8")
    assert page.startswith("<!doctype html>") and "Backend Engineer" in page and "<script" not in page


def test_digest_leads_with_moved_forward_and_subject(tmp_path):
    root, home = make_temp_root(tmp_path / "repo"), tmp_path / "home"
    home.mkdir()
    alert = json.dumps([{"title": "Software Engineer", "company": "Globex", "url": "https://example.com/globex/1"}])
    r = _run(root, home, "job", "add", "--from-alert", "-", stdin=alert)
    assert r.returncode == 0, r.stderr
    jid = r.stdout.split()[1]
    assert _run(root, home, "job", "status", jid, "applied").returncode == 0
    assert _run(root, home, "job", "status", jid, "screening", "--note", "assessment invite").returncode == 0
    r = _run(root, home, "notify", "digest", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "You moved forward (1)" in r.stdout and "Software Engineer, Globex" in r.stdout
    assert "Next round: Globex assessment" in r.stdout          # dry run prints the subject
