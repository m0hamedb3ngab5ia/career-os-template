"""Agreement interstitials (JobScore AGREE page, 2026-12-14) and the apply stall guard: an apply run never hangs."""
from __future__ import annotations

import json
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest

from careeros.apply.interstitial import agreement_action
from careeros.runs.headless import classify, invoke, parse_stream

pytestmark = pytest.mark.unit

FIXTURE = Path(__file__).parent / "fixtures" / "agreement_interstitial.html"


class _Page(HTMLParser):
    """What the skill reads in Chrome: page text (get_page_text) and clickable labels (find)."""

    def __init__(self) -> None:
        super().__init__()
        self.text: list[str] = []
        self.buttons: list[str] = []
        self._in: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag in ("button", "a"):
            self._in = tag

    def handle_endtag(self, tag):
        if tag == self._in:
            self._in = None

    def handle_data(self, data):
        if data.strip():
            (self.buttons if self._in else self.text).append(data.strip())


def page(html: str) -> tuple[str, list[str]]:
    p = _Page()
    p.feed(html)
    return " ".join(p.text), p.buttons


def test_fixture_agree_page_is_passed_when_auto_submit_is_allowed():
    text, buttons = page(FIXTURE.read_text())
    assert agreement_action(text, buttons, auto_submit=True) == ("click", "AGREE")


def test_fixture_agree_page_stops_with_a_reason_in_assisted_mode():
    text, buttons = page(FIXTURE.read_text())
    action, reason = agreement_action(text, buttons, auto_submit=False)
    assert action == "stop" and "agreement page" in reason and "AGREE" in reason


@pytest.mark.parametrize("buttons", [["I Agree"], ["Accept", "Decline"], ["Continue"], ["I acknowledge"]])
def test_common_agree_labels(buttons):
    assert agreement_action("I attest this application is truthful and accept the privacy policy.", buttons,
                            auto_submit=True)[0] == "click"


def test_a_page_with_a_submit_button_is_never_an_interstitial():
    # the real form often repeats the attestation next to Submit: that click is submit's, never ours
    assert agreement_action("I attest that my answers are truthful.", ["Back", "Agree", "Submit application"],
                            auto_submit=True) is None


def test_continue_without_policy_text_is_not_an_interstitial():
    assert agreement_action("Upload your resume. First name. Last name.", ["Continue"], auto_submit=True) is None


def test_cli_reads_the_runner_verdict_from_the_environment(tmp_path, monkeypatch, capsys, settings):
    from careeros.cli import main

    text, buttons = page(FIXTURE.read_text())
    f = tmp_path / "page.txt"
    f.write_text(text)
    args = ["--root", str(settings.root), "apply", "interstitial", "--text-file", str(f)]
    for b in buttons:
        args += ["--button", b]
    monkeypatch.setenv("CAREEROS_AUTO_SUBMIT", "1")
    assert main(args) == 0 and json.loads(capsys.readouterr().out)["button"] == "AGREE"
    monkeypatch.setenv("CAREEROS_AUTO_SUBMIT", "0")
    assert main(args) == 3 and json.loads(capsys.readouterr().out)["action"] == "stop"
    monkeypatch.delenv("CAREEROS_AUTO_SUBMIT")  # chat: no runner verdict, the user decides
    assert main(args) == 3
    f.write_text("First name. Last name. Email.")
    assert main(["--root", str(settings.root), "apply", "interstitial", "--text-file", str(f),
                 "--button", "Submit"]) == 1


# ---------------------------------------------------------------------------------------------------- stall guard

def _tool(name: str, inp: dict) -> str:
    return json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "x", "name": f"mcp__claude-in-chrome__{name}", "input": inp}]}})


def test_the_same_browser_action_five_times_is_a_stall_with_the_last_url():
    lines = [_tool("navigate", {"url": "https://careers.jobscore.com/x/apply"})]
    lines += [_tool("computer", {"action": "left_click", "coordinate": [1545, 687]})] * 5
    r = parse_stream(lines)
    assert "same browser action 5 times" in r.stalled and r.last_url == "https://careers.jobscore.com/x/apply"
    outcome, detail = classify(r, None, "apply", "j1")
    assert outcome == "stalled" and "careers.jobscore.com" in detail


def test_different_actions_are_progress_not_a_stall():
    lines = [_tool("computer", {"action": "left_click", "coordinate": [10, i]}) for i in range(8)]
    assert parse_stream(lines).stalled == ""


def test_invoke_kills_a_silent_session_after_the_idle_limit(tmp_path):
    nav = _tool("navigate", {"url": "https://ats.example/apply"})
    cmd = [sys.executable, "-c", f"import time\nprint({nav!r}, flush=True)\ntime.sleep(20)"]
    r = invoke(cmd, str(tmp_path), {}, 30, tmp_path / "s.jsonl", idle_s=0.5)
    assert r.stalled.startswith("no progress") and r.last_url == "https://ats.example/apply" and r.duration_s < 10


def test_a_silent_session_that_never_used_the_browser_is_left_to_the_job_timeout(tmp_path):
    r = invoke([sys.executable, "-c", "import time; time.sleep(1.5)"], str(tmp_path), {}, 30, tmp_path / "s.jsonl",
               idle_s=0.3)
    assert r.stalled == "" and r.exit_code == 0  # score/prepare: long tool calls are not a stall


def test_invoke_kills_a_looping_session(tmp_path):
    loop = _tool("find", {"query": "AGREE"})
    script = f"import time\nfor _ in range(6): print({loop!r}, flush=True)\ntime.sleep(20)"
    r = invoke([sys.executable, "-c", script], str(tmp_path), {}, 30, tmp_path / "s.jsonl", idle_s=60)
    assert "same browser action" in r.stalled and r.duration_s < 10


def test_a_stalled_apply_moves_the_job_to_manual_with_a_blocker_and_the_run_goes_on(settings):
    from tests.test_runs_runner import NOW, Clock, _prepared, add_job, cfg_of
    from careeros.runs.config import budget_for
    from careeros.runs.runner import execute_run
    from careeros.store import Store
    from careeros.tracker import Tracker

    store = Store(settings)
    jid = add_job(store, 1)
    _prepared(store, jid)

    def stalled(cmd, cwd, env, timeout_s, stream_path):
        Path(stream_path).write_text("{}")
        r = parse_stream([_tool("navigate", {"url": "https://ats.example/apply"})])
        r.stalled = "no progress for 60 s"
        return r

    cfg = cfg_of(settings, preflight_doctor=False)
    rec = execute_run(settings, "apply", budget_for(cfg, "apply", max_jobs=1, max_minutes=30), cfg=cfg,
                      invoke=stalled, now=lambda: NOW, clock=Clock(), job_ids=[jid])
    assert rec["stop_reason"] == "completed" and rec["counters"]["failed"] == 1
    assert store.get_status(jid) == "needs_review"
    items = [i for i in Tracker(settings=settings).list_action_items(open_only=True) if i["JobID"] == jid]
    assert len(items) == 1 and "stalled" in str(items[0]["Detail"]) and "ats.example" in str(items[0]["Detail"])


def test_jobscore_is_a_known_ats_domain():
    from careeros.safety.scam import KNOWN_ATS_DOMAINS

    assert "jobscore.com" in KNOWN_ATS_DOMAINS
