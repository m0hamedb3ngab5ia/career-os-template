"""E2E-017-04 / REQ-137: `careeros run score --job X` scores exactly X; prepare and apply take one job."""
from __future__ import annotations

import pytest

from careeros.config import Settings
from careeros.store import Store

from test_runs_integration import add_jobs, cli, env_for, fake_bin, home, root  # noqa: F401

pytestmark = pytest.mark.integration


def test_run_score_takes_several_jobs_E2E_017_04(root, home, fake_bin, tmp_path):
    ids = add_jobs(root, 2)
    env = env_for(root, home, fake_bin)
    r = cli(root, env, "run", "score", "--job", ids[0], "--job", ids[1])
    assert r.returncode == 0, r.stderr
    assert not [j for j in ids if Store(Settings.load(root)).get_status(j) == "found"]


@pytest.mark.parametrize("kind", ["prepare", "apply"])
def test_run_prepare_apply_reject_repeated_job_E2E_017_04(root, home, fake_bin, kind):
    ids = add_jobs(root, 2)
    r = cli(root, env_for(root, home, fake_bin), "run", kind, "--job", ids[0], "--job", ids[1])
    assert r.returncode == 2
    assert "takes one job id" in r.stderr
