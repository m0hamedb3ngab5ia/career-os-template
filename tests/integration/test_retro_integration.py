"""`careeros telemetry retro [--write]` as a real subprocess on a temp repo: reads attempts.jsonl, writes report + snapshot."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from conftest import PY, make_temp_root, subprocess_env

pytestmark = pytest.mark.integration


def _run(root: Path, home: Path, *args: str):
    return subprocess.run([PY, "-m", "careeros.cli", *args], env=subprocess_env(root, home), cwd=root,
                          capture_output=True, text=True, timeout=60)


def test_retro_reads_attempts_and_writes_report_and_snapshot(tmp_path):
    root, home = make_temp_root(tmp_path / "repo"), tmp_path / "home"
    home.mkdir()
    alert = json.dumps([{"title": "Backend Engineer", "company": "Acme", "url": "https://example.com/jobs/1"}])
    r = subprocess.run([PY, "-m", "careeros.cli", "job", "add", "--from-alert", "-"], env=subprocess_env(root, home),
                       cwd=root, input=alert, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    jid = r.stdout.split()[1]
    jd = next(root.glob(f"data/jobs/{jid}"))
    (jd / "attempts.jsonl").write_text(json.dumps({"at": "2099-01-01T10:00:00+00:00", "outcome": "blocked",
                                                   "reason": "bot_detection", "submit_clicked": True}) + "\n")
    r = _run(root, home, "telemetry", "retro")
    assert r.returncode == 0, r.stderr
    assert "Apply attempts" in r.stdout and "bot_detection 1" in r.stdout and f"({jid})" in r.stdout
    r = _run(root, home, "telemetry", "retro", "--write")
    assert r.returncode == 0, r.stderr
    tel = root / "data" / "telemetry"
    assert len(list(tel.glob("retro-*.txt"))) == 1
    snap = [json.loads(x) for x in (tel / "retro.jsonl").read_text().splitlines()]
    assert len(snap) == 1 and snap[0]["submit_problems"]["clicked_not_submitted"] == [jid]
