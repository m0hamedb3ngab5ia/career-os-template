"""`careeros apply approve-draft <job_id> <question>`: the candidate's chat approval marks one AI draft reviewed."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from conftest import PY, subprocess_env

pytestmark = pytest.mark.integration

PLAN = {"job_id": "acme-1", "ats": "ashby", "fields": [
    {"field_id": "a", "label": "What have you built recently?", "type": "textarea", "value": "BookPrep...",
     "source": "ai_draft", "needs_review": True, "reviewed": False},
    {"field_id": "b", "label": "Why Acme?", "type": "textarea", "value": "Because...",
     "source": "ai_draft", "needs_review": True, "reviewed": False},
    {"field_id": "c", "label": "Email", "type": "text", "value": "x@example.com", "source": "profile",
     "needs_review": False},
]}


def _run(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([PY, "-m", "careeros.cli", "--root", str(root), "apply", "approve-draft", *args],
                          capture_output=True, text=True, env=subprocess_env(root, root / "home"), timeout=60)


def _plan(root: Path) -> dict:
    return json.loads((root / "data" / "jobs" / "acme-1" / "fill_plan.json").read_text())


@pytest.fixture
def root(temp_root: Path) -> Path:
    jd = temp_root / "data" / "jobs" / "acme-1"
    jd.mkdir(parents=True)
    (jd / "fill_plan.json").write_text(json.dumps(PLAN))
    return temp_root


def test_approves_only_the_matching_draft(root: Path):
    r = _run(root, "acme-1", "built recently")
    assert r.returncode == 0, r.stderr
    a, b, _ = _plan(root)["fields"]
    assert a["reviewed"] is True and a["needs_review"] is False and a["approved_by"] == "candidate"
    assert a["approved_at"] and a["value"] == "BookPrep..."
    assert b["reviewed"] is False and b["needs_review"] is True
    from careeros.apply.gh_fill import plan_problems
    assert plan_problems(_plan(root)) == ["unreviewed AI draft: Why Acme?"]


def test_no_match_or_ambiguous_changes_nothing(root: Path):
    assert _run(root, "acme-1", "salary").returncode == 1
    assert _run(root, "acme-1", "?").returncode == 1  # matches both drafts: refuse, never approve a guess
    assert _plan(root) == PLAN


def test_all_flag_approves_every_draft(root: Path):
    assert _run(root, "acme-1", "--all").returncode == 0
    assert [f.get("reviewed") for f in _plan(root)["fields"]] == [True, True, None]


def _cli(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([PY, "-m", "careeros.cli", "--root", str(root), *args],
                          capture_output=True, text=True, env=subprocess_env(root, root / "home"), timeout=60)


def test_last_approval_closes_the_review_action_item(root: Path):
    assert _cli(root, "action", "add", "fill plan: review 2 drafts: acme-1", "--type", "review",
                "--job", "acme-1").returncode == 0
    assert _run(root, "acme-1", "built recently").returncode == 0
    assert "fill plan: review" in _cli(root, "action", "list").stdout  # one draft still unreviewed: stays open
    assert _run(root, "acme-1", "Why Acme").returncode == 0
    assert "fill plan: review" not in _cli(root, "action", "list").stdout


def test_rebuild_keeps_the_approval_record():
    from careeros.apply.gh_schema import carry_over
    old = {"fields": [{**PLAN["fields"][0], "reviewed": True, "needs_review": False, "approved_by": "candidate",
                       "approved_at": "2026-11-28T22:00:00-05:00"}]}
    new = {"fields": [dict(PLAN["fields"][0])]}
    f = carry_over(old, new)["fields"][0]
    assert f["reviewed"] is True and f["approved_by"] == "candidate" and f["approved_at"].startswith("2026-11-28")
