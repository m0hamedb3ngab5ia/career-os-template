"""`careeros apply submit` end to end as a subprocess: a refusal path clicks nothing and exits 2."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from conftest import PY, ready_env

pytestmark = pytest.mark.integration


def test_qa_not_passed_refuses_with_exit_2(temp_root: Path):
    jd = temp_root / "data" / "jobs" / "acme-1"
    jd.mkdir(parents=True)
    (jd / "posting.json").write_text(json.dumps({"job_id": "acme-1", "company": "Acme", "title": "SWE",
                                                 "ats": "greenhouse", "url": "https://job-boards.example/acme/1"}))
    (jd / "qa.json").write_text(json.dumps({"pass": False, "deterministic": {"pass": True}}))
    r = subprocess.run([PY, "-m", "careeros.cli", "--root", str(temp_root), "apply", "submit", "acme-1",
                        "--approved", "yes submit Acme"], capture_output=True, text=True,
                       env=ready_env(temp_root, temp_root / "home"), timeout=60)
    assert r.returncode == 2 and "qa not passed" in r.stderr
    assert not (jd / "apply_session.json").exists()
