import shutil
import sys
from pathlib import Path

import pytest
import yaml

from careeros import cli

pytestmark = pytest.mark.integration
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def test_cli_preview_drafts_a_pasted_posting(tmp_path, monkeypatch, capsys):
    shutil.copytree(EXAMPLES / "config", tmp_path / "config")
    shutil.copytree(EXAMPLES / "profile", tmp_path / "profile")
    monkeypatch.setenv("VOICE_DIR", str(tmp_path / "voice"))
    master = yaml.safe_load((tmp_path / "profile" / "master.yaml").read_text(encoding="utf-8"))
    from careeros.freelance import bullets
    proof = next(iter(bullets(master)))
    cfg = {"feeds": [], "alerts": [], "llm_cmd": [sys.executable, "-c", "print('Hello there')"],
           "lanes": [{"name": "data", "keywords": ["data pipeline"], "proof": [proof]}]}
    (tmp_path / "config" / "freelance.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    posting = tmp_path / "posting.txt"
    posting.write_text("Fixed price $400 data pipeline fix.", encoding="utf-8")

    rc = cli.main(["--root", str(tmp_path), "freelance", "run", "--no-send", "--add", str(posting),
                   "--url", "https://example.com/1", "--title", "Fix our data pipeline"])

    out = capsys.readouterr().out
    assert rc == 0 and "1 drafts" in out and "not emailed" in out
    digest = next((tmp_path / "data" / "freelance").glob("digest-*.md")).read_text(encoding="utf-8")
    assert "quick-cash" in digest and "Hello there" in digest
