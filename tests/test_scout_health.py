"""Scout source health (TODO gap 11): per-board results per run, failing sources in the telemetry digest."""
from __future__ import annotations

import json
from datetime import date

import pytest

from careeros import scout_health, telemetry
from careeros.scout import BoardResult, ScoutSummary

pytestmark = pytest.mark.unit

REFUSED = "Error: connect ECONNREFUSED 127.0.0.1:9223"


def _run(handshake_fails: bool, custom: bool = False) -> ScoutSummary:
    hs = BoardResult(company="Handshake", ats="handshake", slug="hs")
    if handshake_fails:
        hs.status, hs.error = "error", REFUSED
    else:
        hs.fetched, hs.new = 12, 2
    boards = [BoardResult(company="Acme", ats="greenhouse", slug="acme", fetched=30, new=1), hs]
    if custom:
        boards.append(BoardResult(company="Globex", ats="custom", slug="https://globex.example/jobs",
                                  status="skipped", error="custom scraper not implemented"))
    return ScoutSummary(boards=boards)


def _replay(s, fails: list[bool], custom: bool = False) -> None:
    for i, f in enumerate(fails):
        scout_health.record(s, _run(f, custom), at=f"2026-12-{10 + i:02d}T06:00:00+00:00")


def test_ten_runs_handshake_fails_four_flags_it_at_40_percent_only(settings):
    _replay(settings, [True, False, True, False, True, False, True, False, False, False])
    lines = scout_health.failing_lines(settings)
    assert len(lines) == 1
    assert lines[0].startswith("Handshake (handshake): 40% of the last 10 runs failed (4 of 10)")
    assert "ECONNREFUSED" in lines[0] and "in a row" not in lines[0]
    assert not any("Acme" in x for x in lines)


def test_k_failures_in_a_row_are_flagged(settings):
    settings.pipeline.setdefault("telemetry", {})["scout_streak"] = 3
    _replay(settings, [False] * 7 + [True] * 3)
    (line,) = scout_health.failing_lines(settings)
    assert "30%" in line and "(3 of 10)" in line and "failed the last 3 runs in a row" in line
    _replay(settings, [False])   # recovered: still failed recently, no longer a streak
    (line,) = scout_health.failing_lines(settings)
    assert "in a row" not in line


def test_custom_skip_is_never_checked_once_not_a_failure(settings):
    _replay(settings, [False] * 5, custom=True)
    assert scout_health.failing_lines(settings) == []
    assert scout_health.never_checked(settings) == ["Globex (custom)"]


def test_history_file_is_plain_jsonl_capped_and_holds_no_job_data(settings):
    _replay(settings, [True] * (scout_health.MAX_RUNS + 5))
    rows = [json.loads(x) for x in scout_health.path(settings).read_text().splitlines()]
    assert len(rows) == scout_health.MAX_RUNS
    hs = rows[-1]["boards"][1]
    assert hs == {"company": "Handshake", "ats": "handshake", "status": "error", "error": REFUSED,
                  "fetched": 0, "new": 0}
    assert scout_health.path(settings).parent == settings.paths["seen_file"].parent


def test_digest_shows_failing_scout_sources_as_problems(settings):
    _replay(settings, [True, False, True, False, True, False, True, False, False, False], custom=True)
    subject, body = telemetry.digest(settings, date(2026, 12, 21))
    assert "Handshake (handshake): 40% of the last 10 runs failed (4 of 10)" in body
    assert "never checked: Globex (custom)" in body
    _s, text, html = telemetry.digest_email(settings, date(2026, 12, 21))
    assert "Handshake" in text and "Handshake" in html


def test_corrupt_lines_are_skipped(settings):
    scout_health.path(settings).parent.mkdir(parents=True, exist_ok=True)
    scout_health.path(settings).write_text('not json\n7\n["x"]\n')
    _replay(settings, [True])
    assert scout_health.failing_lines(settings)[0].startswith("Handshake (handshake): 100%")


def test_partial_scout_runs_keep_custom_boards_listed(settings):
    _replay(settings, [False], custom=True)
    partial = ScoutSummary(boards=[BoardResult(company="Acme", ats="greenhouse", slug="acme", fetched=3)])
    scout_health.record(settings, partial, at="2026-12-20T07:00:00+00:00")   # `scout --only Acme` (tick targets)
    assert scout_health.never_checked(settings) == ["Globex (custom)"]
