"""`careeros action add` as a real subprocess: an assessment item without --due is refused (exit 2, nothing stored)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from conftest import PY, make_temp_root, subprocess_env

pytestmark = pytest.mark.integration


def _run(root: Path, home: Path, *args: str):
    return subprocess.run([PY, "-m", "careeros.cli", *args], env=subprocess_env(root, home), cwd=root,
                          capture_output=True, text=True, timeout=60)


def test_assessment_action_needs_due(tmp_path):
    root, home = make_temp_root(tmp_path / "repo"), tmp_path / "home"
    home.mkdir()
    r = _run(root, home, "action", "add", "Assessment from Acme for SWE", "--type", "review")
    assert r.returncode == 2 and "--due" in r.stderr
    assert "Acme" not in _run(root, home, "action", "list").stdout
    r = _run(root, home, "action", "add", "Assessment from Acme for SWE", "--type", "review", "--due", "2099-01-02")
    assert r.returncode == 0, r.stderr
    assert "Assessment from Acme" in _run(root, home, "action", "list").stdout


def test_action_list_filters_by_type_and_job(tmp_path):
    """The digest's paste prompts point Claude here instead of listing item ids (user 2026-12-14)."""
    root, home = make_temp_root(tmp_path / "repo"), tmp_path / "home"
    home.mkdir()
    for what, typ, job in (("Review A", "review", "job111"), ("Answer B", "question", "job111"), ("Review C", "review", "")):
        assert _run(root, home, "action", "add", what, "--type", typ, *(["--job", job] if job else [])).returncode == 0
    out = _run(root, home, "action", "list", "--type", "review").stdout
    assert "Review A" in out and "Review C" in out and "Answer B" not in out
    out = _run(root, home, "action", "list", "--job", "job111").stdout
    assert "Review A" in out and "Answer B" in out and "Review C" not in out
