from __future__ import annotations

import json

import pytest

from careeros.cli import main
from careeros.config import Settings
from careeros.hard_filters import hard_filters, min_years_required, pay_exempts_location, reasons
from careeros.store import Store
from conftest import make_temp_root

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("text,years", [
    ("You have 6+ years of experience building ML systems.", 6),
    ("At least 5 years of professional software experience.", 5),
    ("5-7 years of experience with Python.", 5),
    ("Minimum of 4 years' experience in backend development.", 4),
    ("3+ years of experience with Go.", 3),
    ("2+ years of experience required.\nNice to have: 8+ years of experience in trading.", 2),
    ("Bonus: 7+ years of experience with Kafka.", None),
    ("1+ years of internship experience.", None),
    ("We were founded 10 years ago and serve 5 million users.", None),
    ("New grads welcome; no prior experience required.", None),
    ("Preferred qualifications\n5+ years of hands-on R&D or industry experience", None),
    ("NICE TO HAVES:\n - 10+ years of experience", None),
    ("Building on more than 30 years of investing experience, Acme seeks engineers.", None),
    ("We have over 20 years of experience in business.", None),
    ("Minimum requirements:\n5+ years experience\nPreferred:\n8+ years", 5),
    ("Preferred qualifications\n8+ years of experience\nWhat you need\n4+ years of experience", 4),
])
def test_min_years_required(text, years):
    assert min_years_required(text) == years


def _posting(**kw):
    p = {"job_id": "job000000001", "company": "Acme Robotics", "title": "Software Engineer",
         "location": "New York, NY", "description_text": "2+ years of experience with Python.",
         "salary_min": None, "salary_max": None, "raw": {}, "ats": "greenhouse",
         "url": "https://x.test/1"}
    p.update(kw)
    return p


def test_clean_posting_has_no_fails(settings: Settings):
    assert hard_filters(settings, _posting()) == []


@pytest.mark.parametrize("kw,fail", [
    ({"description_text": "You bring 6+ years of experience shipping production services."}, "yoe_gt_3"),
    ({"title": "Senior Software Engineer"}, "title_senior"),
    ({"salary_max": 50000}, "salary_below_min"),
])
def test_each_rule(settings: Settings, kw, fail):
    assert hard_filters(settings, _posting(**kw)) == [fail]


def test_max_years_is_configurable(settings: Settings):
    settings.targets["seniority"]["max_years_required"] = 6
    assert hard_filters(settings, _posting(description_text="6+ years of experience.")) == []
    assert hard_filters(settings, _posting(description_text="7+ years of experience.")) == ["yoe_gt_6"]


def test_company_and_location(settings: Settings):
    settings.companies.setdefault("blocklist", {})["companies"] = ["Acme Robotics"]
    settings.targets["location"]["blocked_countries"] = ["DE"]
    assert hard_filters(settings, _posting(location="Berlin, Germany")) == ["company_blocked", "location_blocked"]


def test_scout_filter_toggle_off_keeps_senior(settings: Settings):
    settings.targets["scout"] = {"filters": {"seniority": False}}
    assert hard_filters(settings, _posting(title="Senior Software Engineer")) == []


def _job(tmp_path, **kw):
    root = make_temp_root(tmp_path / "repo")
    d = root / "data" / "jobs" / "job000000001"
    d.mkdir(parents=True)
    (d / "posting.json").write_text(json.dumps(_posting(**kw)))
    return root, d


def test_cli_hard_fail_writes_skip_score(tmp_path, capsys):
    root, d = _job(tmp_path, description_text="Requires 8+ years of experience.")
    assert main(["--root", str(root), "job", "filters", "job000000001"]) == 3
    sc = json.loads((d / "score.json").read_text())
    assert sc["decision"] == "skip" and sc["fit"] == 0 and sc["tier"] is None
    assert sc["hard_filter_fails"] == ["yoe_gt_3"] and sc["skip_reason"] == "yoe_gt_3"
    assert "8" in sc["fit_reasons"][0]
    assert Store(Settings.load(root)).load_score("job000000001").hard_filter_fails == ["yoe_gt_3"]
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["hard_filter_fails"] == ["yoe_gt_3"]


def test_cli_pass_writes_nothing(tmp_path):
    root, d = _job(tmp_path)
    assert main(["--root", str(root), "job", "filters", "job000000001"]) == 0
    assert not (d / "score.json").exists()


@pytest.mark.parametrize("text,years", [
    ("WHAT YOU'LL BRING:\n - 7+ years building and scaling backend systems", 7),
    ("Three to five years of experience building production software", 3),
    ("At least five years of experience in a data engineering role", 5),
    ("Five (5) years of experience with Java", 5),
    ("Who we look for: 5+\xa0years building\xa0production systems", 5),
    ("5+ years in production support, site reliability or DevOps", 5),
    ("You: Have 6+ years in data or analytics engineering", 6),
    ("- 7+ years as a software engineer", 7),
    ("4+ years of fullstack engineering skills with deep expertise", 4),
    ("A BS or MS with 4+ years, or a PhD with 2+ years, of experience in data science", 4),
    ("Software development experience: 4+ years with a Bachelor's degree or 2+ years with a Master's", 4),
    ("5 or more years working with distributed systems", 5),
    ("Minimum of 4 years building APIs", 4),
    ("3-5 years in a backend role", 3),
    ("Nice to have:\n8+ years with Kafka\nWhat you'll bring:\n4+ years with Python", 4),
])
def test_years_are_found_in_other_common_wordings(text, years):
    assert min_years_required(text) == years


@pytest.mark.parametrize("text", [
    "between zero and four years of experience in software development",
    "Between zero and 4 years of experience",
    "zero to three years of experience",
    "Up to 5 years of experience",
    "Less than five years of experience",
    "Time off increases one week every five years",
    "We have been serving researchers for 7 years, but we act like a start up",
    "one of Inc.'s Best Workplaces 3 years in a row",
    "Our founders spent 10+ years building search at Acme",
    "Your options vest over 4 years with a one-year cliff",
    "Preferred qualifications\n8+ years of experience in datacenter infrastructure management",
    "Minimum of 5 years of frontend engineering experience preferred",
    "A company with 10+ years in business",
    "Revenue has grown for 5+ years",
    "the stability and expertise of Acme's 30+ years in trading",
])
def test_other_mentions_of_years_are_not_a_requirement(text):
    assert not min_years_required(text)  # None or 0: never a skip


@pytest.mark.parametrize("text", [
    "Acme has 20 years of experience in fintech.",
    "For 10 years we have built experiences people love.",
    "Our team brings 15 years of experience to every launch.",
])
def test_company_history_is_not_a_years_requirement(text):
    # a false skip drops a real job silently; when unsure, leave it to the skill
    assert min_years_required(text) is None


def test_required_years_survive_a_preferred_clause_on_the_same_line():
    assert min_years_required("5+ years of experience required, 7 years of experience preferred.") == 5


@pytest.mark.parametrize("kw,cap,exempt", [
    ({"salary_min": 150000}, 150000, True),
    ({"salary_min": 149999, "salary_max": 200000}, 150000, False),
    ({"salary_max": 200000}, 150000, False),  # only a maximum posted: minimum unknown
    ({"salary_min": 160000, "salary_currency": "GBP"}, 150000, False),
    ({"salary_min": 160000}, None, False),
])
def test_pay_exempts_location(settings, kw, cap, exempt):
    settings.targets.setdefault("thresholds", {})["any_location_min_base_usd"] = cap
    assert pay_exempts_location(settings, _posting(**kw)) is exempt


@pytest.mark.parametrize("desc,exempt", [
    ("Base Salary: $200,000", True),
    ("Pay range: $150k per year", True),
    ("The range is $124,000\u2014$162,000 USD", False),
    ("The range is $124,000 \u2013 $162,000", False),
    ("The range is $124,000 to $162,000", False),
    ("Range $124,000-$162,000.\nRange (NYC) $180,000-$210,000", False),  # lowest minimum wins
    ("Range $160,000-$190,000 CAD", False),
    ("Salary \u00a3160,000", False),
    ("Equity: $500,000 in RSUs.\nBase salary: $120,000", False),
    ("Equity grant of $500,000. Base salary $120,000", False),
    ("Sign-on bonus $200,000", False),
    ("Contract at $200,000 per hour", False),
    ("Base $170,000 USD, or $200,000 CAD in Toronto", False),  # mixed currency: unsure
    ("Up to $200,000", False),  # a maximum only
    ("Raised $200 million in funding", False),
    ("Base $40,000", False),  # under the 50k floor
    ("Compensation: $200,000 - $250,000", True),
    ("Salary Range\n\n$175,000—$225,000 USD", True),  # pay label on its own line above the amount
    ("Annual Salary:\n\n$320,000—$405,000 USD", True),
    ("Our team runs a big program.\n\n$200,000 budget per quarter", False),  # line above is not a pay label
    ("You will manage a $200,000 annual budget", False),  # no pay wording: not a salary
    ("Salary up to USD $200,000", False),  # a maximum, with a token between "up to" and the amount
    ("Salary: we raised $400,000,000 in our Series C", False),  # over $1M: not a salary
])
def test_pay_exempts_location_reads_description_when_no_structured_pay(settings, desc, exempt):
    settings.targets.setdefault("thresholds", {})["any_location_min_base_usd"] = 150000
    assert pay_exempts_location(settings, _posting(description_text=desc)) is exempt


def test_structured_salary_beats_description(settings):
    settings.targets.setdefault("thresholds", {})["any_location_min_base_usd"] = 150000
    p = _posting(salary_min=100000, description_text="Base Salary: $200,000")
    assert pay_exempts_location(settings, p) is False


def test_cli_reports_pay_exempts_location(tmp_path, capsys):
    root, d = _job(tmp_path, salary_min=150000)
    t = root / "config" / "targets.yaml"
    import yaml
    cfg = yaml.safe_load(t.read_text())
    cfg["thresholds"]["any_location_min_base_usd"] = 150000
    t.write_text(yaml.safe_dump(cfg))
    assert main(["--root", str(root), "job", "filters", "job000000001"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["pay_exempts_location"] is True


def test_non_usd_salary_is_not_compared_with_the_usd_floor(settings):
    settings.targets.setdefault("candidate", {})["min_base_usd"] = 90000
    assert "salary_below_min" not in hard_filters(settings, _posting(salary_max=60000, salary_currency="GBP"))
    assert "salary_below_min" in hard_filters(settings, _posting(salary_max=60000, salary_currency="USD"))


# ---- location_nonpreferred: decisive only when thresholds.min_fit_nonpreferred_location > 100 ----

def _never(settings, preferred=("New York NY", "Boston MA"), regions=("Northeast US",), **extra):
    settings.targets["thresholds"]["min_fit_nonpreferred_location"] = 101
    loc = settings.targets["location"]
    loc.update(preferred=list(preferred), preferred_regions=list(regions), remote_ok=True, **extra)
    return settings


@pytest.mark.parametrize("location,skipped", [
    ("Austin, TX", True),
    ("Austin, Texas", True),
    ("San Francisco, CA; Austin, TX", True),
    ("Boston, MA", False),                      # preferred city
    ("Cambridge, MA", False),                   # same state as a preferred city: leave to the skill
    ("Albany, NY", False),
    ("Pittsburgh, PA", False),                  # Northeast US region
    ("Austin, TX | Newark, NJ", False),         # one location is in a preferred region
    ("Remote - US", False),                     # remote_ok
    ("Austin, TX (Remote)", False),
    ("London, UK", False),                      # not a US state: unparseable, skill decides
    ("", False),
    ("Austin, TX; Somewhere", False),           # one part unparseable
    ("Jersey City, NJ", False),                 # Northeast by state, never by the word
    ("New York, New York", False),              # full state name
    ("Northeast", False), ("East Coast", False), ("Multiple locations", False), ("US", False),
    ("Boston", False), ("Manhattan", False), ("Hoboken", False),   # city without a state
    ("Austin, TX (Hybrid)", False), ("Hybrid", False),
    ("San Francisco, CA • New York, NY • United States", False),   # union touches preferred NY
    ("New York, NY (HQ), San Francisco, CA", False),
    ("San Francisco, CA | New York City, NY", False),
    ("San Francisco, CA / New York, NY", False), ("San Francisco, CA & Austin, TX", True),
    ("Austin, TX • United States", True),
    ("Austin, TX, Boston", False),              # extra city: segment not fully parsed
    ("Austin, TX, Remote or Boston", False), ("Austin, TX, somewhere in Texas", False),
    ("Boston, MA, United States", False), ("Austin, TX, USA", True), ("Austin, TX (HQ)", True),
    ("Dallas, TX; Austin, TX", True),           # every location outside
    ("Seattle, WA", True), ("Seattle, Washington", False),   # WA by code; "Washington" may be D.C.: skill decides
])
def test_location_nonpreferred(settings: Settings, location, skipped):
    _never(settings)
    fails = hard_filters(settings, _posting(location=location))
    assert (fails == ["location_nonpreferred"]) is skipped and (skipped or fails == [])


def test_location_check_off_when_threshold_not_above_100(settings: Settings):
    _never(settings)
    settings.targets["thresholds"]["min_fit_nonpreferred_location"] = 100
    assert hard_filters(settings, _posting(location="Austin, TX")) == []


def test_pay_exempts_the_location_skip(settings: Settings):
    _never(settings)
    settings.targets["thresholds"]["any_location_min_base_usd"] = 150000
    assert hard_filters(settings, _posting(location="Austin, TX", salary_min=160000)) == []
    assert hard_filters(settings, _posting(location="Austin, TX", salary_min=100000)) == ["location_nonpreferred"]


def test_remote_not_ok_does_not_exempt(settings: Settings):
    _never(settings)
    settings.targets["location"]["remote_ok"] = False
    assert hard_filters(settings, _posting(location="Austin, TX", remote=True)) == ["location_nonpreferred"]


def test_unmapped_region_is_undecidable(settings: Settings):
    _never(settings, regions=("US",))           # whole US preferred
    assert hard_filters(settings, _posting(location="Austin, TX")) == []
    _never(settings, regions=("Narnia",))
    assert hard_filters(settings, _posting(location="Austin, TX")) == []


def test_cli_location_skip_writes_score(tmp_path):
    root, d = _job(tmp_path, location="Austin, TX")
    s = Settings.load(root)
    s.targets["thresholds"]["min_fit_nonpreferred_location"] = 101
    s.targets["location"].update(preferred=["Boston MA"], preferred_regions=[], remote_ok=True)
    import yaml
    (root / "config" / "targets.yaml").write_text(yaml.safe_dump(s.targets))
    assert main(["--root", str(root), "job", "filters", "job000000001"]) == 3
    sc = json.loads((d / "score.json").read_text())
    assert sc["skip_reason"] == "location_nonpreferred" and sc["fit_reasons"][0].startswith("prefilter:")


def test_unparseable_pay_does_not_skip_or_exempt(settings: Settings):
    _never(settings)
    settings.targets["thresholds"]["any_location_min_base_usd"] = 150000
    p = _posting(location="Boston", salary_min=None)
    assert not pay_exempts_location(settings, p) and hard_filters(settings, p) == []


def test_skip_note_names_prefilter_and_states(tmp_path):
    from careeros.hard_filters import reasons
    s = Settings.load(make_temp_root(tmp_path / "r"))
    _never(s)
    why = reasons(s, _posting(location="Austin, TX; Denver, CO"), ["location_nonpreferred"])[0]
    assert why.startswith("prefilter: location_nonpreferred (CO, TX)")


def test_prefilter_never_skips_what_claude_prepared(tmp_path):
    from careeros.hard_filters import compare_with_scores
    root, d = _job(tmp_path, location="Austin, TX")
    s = Settings.load(root)
    _never(s)
    (d / "score.json").write_text(json.dumps({"decision": "skip"}))
    assert compare_with_scores(s) == []
    (d / "score.json").write_text(json.dumps({"decision": "prepare"}))
    assert compare_with_scores(s) == ["job000000001"]   # a prefilter bug, surfaced


def test_preferred_state_entry_without_a_code(settings: Settings):
    _never(settings, preferred=("New Jersey (any city)",), regions=())
    assert hard_filters(settings, _posting(location="Hoboken, NJ")) == []
    assert hard_filters(settings, _posting(location="Austin, TX")) == ["location_nonpreferred"]


@pytest.mark.parametrize("location", [", NY", "NY", " , , NJ | , CA"])
def test_preferred_offices_never_crashes_on_bare_state_codes(settings: Settings, location):
    from careeros.hard_filters import preferred_offices
    _never(settings)
    preferred_offices(settings, location)


# ---- pay_senior (REQ-166): pay as a seniority signal when the posting states no years ----

_SENIOR = "Build the inference stack. You will own systems end to end."


@pytest.mark.parametrize("kw,bands,fail", [
    # OpenAI senior: no years stated, $347K min, company early-career band $180K -> flagged
    ({"company": "OpenAI", "title": "Software Engineer, Inference", "description_text": _SENIOR,
      "salary_min": 347000, "salary_max": 445000}, {"openai": 180000}, True),
    # OpenAI Emerging Talent: early-career title, "0-1 years" -> never flagged by pay
    ({"company": "OpenAI", "title": "Software Engineer, Applied Emerging Talent (2027)",
      "description_text": "0-1 years of industry experience.", "salary_min": 180000}, {"openai": 180000}, False),
    # Jane Street-style new grad, high pay, no company band -> exempt
    ({"company": "Jane Street", "title": "Software Engineer, New Grad", "description_text": _SENIOR,
      "salary_min": 250000}, {}, False),
    # no band, non-early title above the ceiling -> flagged
    ({"company": "Acme AI", "title": "Software Engineer", "description_text": _SENIOR, "salary_min": 250000}, {}, True),
    # no band, under the ceiling -> fine
    ({"company": "Acme AI", "title": "Software Engineer", "description_text": _SENIOR, "salary_min": 200000}, {}, False),
    # within ratio of the company band, under the ceiling -> fine
    ({"company": "OpenAI", "title": "Software Engineer", "description_text": _SENIOR, "salary_min": 219000},
     {"openai": 180000}, False),
    # the ceiling is hard: a high company band does not lift it (user 2026-12-22)
    ({"company": "OpenAI", "title": "Software Engineer", "description_text": _SENIOR, "salary_min": 230000},
     {"openai": 180000}, True),
    # exactly at the ceiling -> flagged
    ({"company": "Acme AI", "title": "Software Engineer", "description_text": _SENIOR, "salary_min": 220000}, {}, True),
    # stated years do not lift the ceiling either
    ({"company": "OpenAI", "title": "Software Engineer", "description_text": "1+ years of experience with Python.",
      "salary_min": 347000}, {"openai": 180000}, True),
    # stated years still beat the company ratio below the ceiling
    ({"company": "OpenAI", "title": "Software Engineer", "description_text": "1+ years of experience with Python.",
      "salary_min": 215000}, {"openai": 120000}, False),
    # no salary -> unaffected
    ({"company": "Acme AI", "title": "Software Engineer", "description_text": _SENIOR}, {}, False),
    # non-USD -> skipped
    ({"company": "Acme AI", "title": "Software Engineer", "description_text": _SENIOR, "salary_min": 300000,
      "salary_currency": "GBP"}, {}, False),
])
def test_pay_senior(settings, kw, bands, fail):
    assert ("pay_senior" in hard_filters(settings, _posting(**kw), bands=bands)) is fail


def test_pay_senior_off_and_configurable(settings):
    p = _posting(title="Software Engineer", description_text=_SENIOR, salary_min=250000)
    settings.targets["seniority"]["pay"] = {"max_salary_min": 300000}
    assert hard_filters(settings, p, bands={}) == []
    settings.targets["seniority"]["pay"] = {"enabled": False}
    assert hard_filters(settings, _posting(description_text=_SENIOR, salary_min=900000), bands={}) == []


def test_pay_senior_reads_company_band_from_stored_jobs(settings):
    store = Store(settings)
    store.jobs_dir.mkdir(parents=True, exist_ok=True)
    for jid, title, lo in [("job0000000a1", "Software Engineer, New Grad", 150000),
                           ("job0000000a2", "Software Engineer, Infra", 400000)]:
        (store.jobs_dir / jid).mkdir()
        (store.jobs_dir / jid / "posting.json").write_text(json.dumps(
            _posting(job_id=jid, company="Acme Robotics", title=title, salary_min=lo)))
    # band 150K x 1.4 = 210K: a 215K no-years role is flagged although the global ceiling is 220K
    p = _posting(title="Software Engineer", description_text=_SENIOR, salary_min=215000)
    assert hard_filters(settings, p) == ["pay_senior"]
    why = reasons(settings, p, ["pay_senior"])[0]
    assert "$215K" in why and "$150K" in why and "1.4" in why


def test_pay_senior_band_uses_description_markers_and_normalised_names(settings):
    store = Store(settings)
    store.jobs_dir.mkdir(parents=True, exist_ok=True)
    jd = store.jobs_dir / "job0000000b1"
    jd.mkdir()
    # early-career only by description ("0-1 years"), company stored with a suffix
    jd.joinpath("posting.json").write_text(json.dumps(_posting(
        job_id="job0000000b1", company="Acme Robotics, Inc.", title="Software Engineer",
        description_text="0-1 years of experience.", salary_min=150000)))
    p = _posting(company="Acme Robotics", title="Software Engineer", description_text=_SENIOR, salary_min=215000)
    assert hard_filters(settings, p) == ["pay_senior"]
