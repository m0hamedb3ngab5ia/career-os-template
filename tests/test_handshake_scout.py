import json

import pytest

from careeros.scout import handshake as hs
from careeros.scout.base import FetchError
from careeros.scout.handshake import HandshakeAdapter

pytestmark = pytest.mark.unit

BOARD = {"company": "Handshake", "ats": "handshake", "slug": "handshake"}


def _edge(jid, title, employer="Acme Corp", job_type="JOB", emp="FULL_TIME", salary=None, remote=False, hybrid=False):
    return {"node": {"job": {
        "id": jid, "title": title, "createdAt": "2026-11-10T09:00:00-05:00",
        "expirationDate": "2026-12-01T23:59:59-05:00",
        "jobType": {"behaviorIdentifier": job_type}, "employmentType": {"behaviorIdentifier": emp},
        "remote": remote, "hybrid": hybrid, "onSite": not (remote or hybrid),
        "locations": [{"name": "New York, NY", "country": "United States"}, {"name": "Remote", "country": None}],
        "salaryRange": salary, "employer": {"id": "9", "name": employer},
        "description": "<p>Build <b>APIs</b>.</p>",
    }}}


def test_parse_maps_employer_salary_and_skips_non_fulltime_jobs():
    data = {"data": {"jobSearch": {"edges": [
        _edge("1", "Software Engineer", salary={"min": 12500000, "max": 15000000, "currency": "USD",
                                                 "paySchedule": {"behaviorIdentifier": "ANNUAL_SALARY"}}, hybrid=True),
        _edge("2", "SWE Intern", job_type="INTERNSHIP"),
        _edge("3", "Part-time Engineer", emp="PART_TIME"),
        _edge("4", "Backend Engineer", salary={"min": 4000, "max": 5000, "currency": "USD",
                                                "paySchedule": {"behaviorIdentifier": "HOURLY_WAGE"}}),
    ]}}}
    ps = HandshakeAdapter().parse(data, BOARD)
    assert [p.title for p in ps] == ["Software Engineer", "Backend Engineer"]
    p = ps[0]
    assert p.company == "Acme Corp" and p.ats == "handshake" and p.ats_job_id == "1"
    assert p.url == "https://app.joinhandshake.com/job-search/1"
    assert (p.salary_min, p.salary_max, p.salary_currency) == (125000, 150000, "USD")
    assert p.location == "New York, NY; Remote" and p.raw["workplaceType"] == "hybrid"
    assert p.posted_at.startswith("2026-11-10") and "Build APIs." in p.description_text
    assert p.closes_at == "2026-12-01"  # Handshake expirationDate = its "Apply by" date
    assert ps[1].salary_min is None  # hourly pay is not a base salary


def test_parse_dedupes_jobs_seen_on_several_pages():
    data = {"data": {"jobSearch": {"edges": [_edge("1", "Software Engineer"), _edge("1", "Software Engineer")]}}}
    assert len(HandshakeAdapter().parse(data, BOARD)) == 1


class FakePage:
    """Scripted stand-in for a Playwright page: `url` after goto, one evaluate() result per call."""

    def __init__(self, results, url="https://app.joinhandshake.com/explore"):
        self.results, self.url, self.bodies = list(results), url, []

    def goto(self, url, **_):
        pass

    def evaluate(self, _js, body):
        self.bodies.append(body)
        return self.results.pop(0)


def _ok(n):
    return {"status": 200, "text": json.dumps({"data": {"jobSearch": {"edges": [_edge(str(i), "SWE") for i in range(n)]}}})}


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr(hs, "PAUSE_S", 0)


def test_search_pages_until_a_short_page():
    page = FakePage([_ok(25), _ok(3)])
    edges = hs.search(page, ["software engineer"], pages=5)
    assert len(edges) == 28
    assert [b["variables"]["after"] for b in page.bodies] == ["MA==", "MjU="]
    assert page.bodies[0]["variables"]["input"]["filter"]["query"] == "software engineer"


@pytest.mark.parametrize("page", [FakePage([], url="https://app.joinhandshake.com/access"),
                                  FakePage([{"status": 403, "text": ""}])])
def test_search_signed_out_raises(page):
    with pytest.raises(FetchError, match="not signed in"):
        hs.search(page, ["software engineer"], pages=1)


def test_search_graphql_errors_raise():
    page = FakePage([{"status": 200, "text": json.dumps({"errors": [{"message": "bad sort"}]})}])
    with pytest.raises(FetchError, match="^handshake graphql"):
        hs.search(page, ["software engineer"], pages=1)


def test_fetch_searches_in_a_background_tab_and_closes_it(monkeypatch):
    """Scout runs headless from `careeros tick`: its tab must never take the user's focus (no new_page)."""
    from unittest.mock import MagicMock

    import playwright.sync_api

    from careeros.apply import browser

    pw = MagicMock()
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: MagicMock(__enter__=lambda s: pw))
    page = MagicMock()
    bg = MagicMock(return_value=page)
    monkeypatch.setattr(browser, "background_page", bg)
    searched = []
    monkeypatch.setattr(hs, "search", lambda pg, q, n: searched.append(pg) or [])
    assert HandshakeAdapter().fetch({**BOARD, "cdp": "http://127.0.0.1:1"}) == []
    b = pw.chromium.connect_over_cdp.return_value
    assert bg.call_args.args == (b, b.contexts[0]) and searched == [page] and page.close.called
    assert not b.contexts[0].new_page.called


def _fake_playwright(monkeypatch):
    from unittest.mock import MagicMock

    import playwright.sync_api

    from careeros.apply import browser

    pw = MagicMock()
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: MagicMock(__enter__=lambda s: pw))
    monkeypatch.setattr(browser, "background_page", MagicMock())
    monkeypatch.setattr(hs, "search", lambda pg, q, n: [])
    started = []
    monkeypatch.setattr(browser, "ensure", lambda cdp, profile, exe, **_: started.append((cdp, str(profile))))
    return started


def test_fetch_starts_the_dedicated_apply_browser_when_it_is_down(monkeypatch, tmp_path):
    """Only the Greenhouse fill used to start it, so scouts failed with ECONNREFUSED 127.0.0.1:9223 (gap 11)."""
    from types import SimpleNamespace

    from careeros.apply import browser

    started = _fake_playwright(monkeypatch)
    settings = SimpleNamespace(paths={"browser_profile": str(tmp_path / "prof")})
    monkeypatch.setattr("careeros.config.get_settings", lambda: settings)
    assert HandshakeAdapter().fetch(BOARD) == []
    assert started == [(browser.DEFAULT_CDP, str(tmp_path / "prof"))]


def test_fetch_never_starts_a_browser_for_the_users_own_chrome(monkeypatch):
    """paths.apply_cdp (or a board cdp) is the user's own Chrome: connect only, as the Greenhouse fill does."""
    from types import SimpleNamespace

    started = _fake_playwright(monkeypatch)
    monkeypatch.setattr("careeros.config.get_settings",
                        lambda: SimpleNamespace(paths={"apply_cdp": "http://127.0.0.1:9333"}))
    HandshakeAdapter().fetch(BOARD)
    HandshakeAdapter().fetch({**BOARD, "cdp": "http://127.0.0.1:1"})
    assert started == []


def test_fetch_never_starts_a_browser_for_an_explicit_default_cdp(monkeypatch):
    """A configured CDP is connect-only even when it equals the default port (as `apply fill --cdp` is)."""
    from types import SimpleNamespace

    from careeros.apply import browser

    started = _fake_playwright(monkeypatch)
    monkeypatch.setattr("careeros.config.get_settings", lambda: SimpleNamespace(paths={}))
    HandshakeAdapter().fetch({**BOARD, "cdp": browser.DEFAULT_CDP})
    assert started == []


def test_profile_dir_defaults_to_the_dedicated_profile():
    from pathlib import Path
    from types import SimpleNamespace

    from careeros.apply import browser

    assert browser.profile_dir(SimpleNamespace(paths={})) == Path.home() / ".careeros" / "chrome-apply"
    assert browser.profile_dir(SimpleNamespace(paths={"browser_profile": "/x/p"})) == Path("/x/p")
