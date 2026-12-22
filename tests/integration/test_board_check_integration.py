"""Gap 10 end to end: run_batch prepare -> board_job_ids -> the real Greenhouse/Ashby/Lever adapter parsing a
recorded board (tests/fixtures/<ats>.json, no network) -> a listed job is prepared, a job missing from the
board is skipped `closed:`."""
from __future__ import annotations

import importlib
import json

import pytest
from conftest import FIXTURES
from test_runs_prepare import Fake, batch

from careeros.models import Posting
from careeros.runs.store import RunStore
from careeros.scout import ADAPTERS
from careeros.store import Store

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("ats", ["greenhouse", "ashby", "lever"])
def test_board_check_reads_the_real_adapter(settings, monkeypatch, ats):
    data = json.loads((FIXTURES / f"{ats}.json").read_text())
    calls = []

    def recorded(url, params=None, retries=1):
        calls.append(url)
        return data
    monkeypatch.setattr(importlib.import_module(f"careeros.scout.{ats}"), "get_json", recorded)
    store = Store(settings)
    listed = ADAPTERS[ats]().parse(data, {"slug": "acme", "company": "Acme"})[0]
    gone = Posting(company="Acme", title="Backend Engineer", ats=ats, ats_job_id="gone-0000", source_slug="acme",
                   url=f"https://example.com/{ats}/gone", description_text="apis " * 50)
    for p, fit in ((gone, 95), (listed, 80)):
        p.description_text = "apis " * 50  # no years-of-experience wording, so only the board check decides
        store.save_posting(p)
        (store.job_dir(p.job_id) / "score.json").write_text(json.dumps(
            {"job_id": p.job_id, "decision": "prepare", "fit": fit, "category": "swe_backend", "tier": "C"}))
        store.set_status(p.job_id, "scored", "test")
    fake = Fake(settings)
    batch(settings, "prepare", fake)
    assert fake.calls == [listed.job_id] and store.get_status(gone.job_id) == "skipped"
    assert len(calls) == 1
    assert RunStore(settings).list_runs("prepare")[0]["board_check"]["gone"] == 1
