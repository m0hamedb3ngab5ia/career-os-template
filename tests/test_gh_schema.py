"""Greenhouse question schema -> normalized fields -> fill_plan (no network: recorded fixture)."""
from __future__ import annotations

import pytest
import yaml
from conftest import EXAMPLE_REPO, load_fixture

from careeros.apply.gh_schema import build_plan, normalize, pick_option
from careeros.apply.questions import clear_cache

pytestmark = pytest.mark.unit

DATA = load_fixture("greenhouse/job_questions.json")
ANSWERS = EXAMPLE_REPO / "profile" / "standard_answers.yaml"
PROFILE = yaml.safe_load((EXAMPLE_REPO / "profile" / "master.yaml").read_text())


@pytest.fixture(autouse=True)
def _clear():
    clear_cache()


def _by_id(fields):
    return {f["field_id"]: f for f in fields}


def test_normalize_types_and_sources():
    f = _by_id(normalize(DATA))
    assert f["first_name"] == {"field_id": "first_name", "label": "First Name", "type": "text", "required": True,
                               "options": []}
    assert f["resume"]["type"] == "file" and "resume_text" not in f  # paste-text alternative dropped
    assert f["question_68581533"]["type"] == "textarea"
    assert f["question_68581532[]"]["type"] == "checkbox_group" and len(f["question_68581532[]"]["options"]) == 4
    assert f["question_68581540"]["type"] == "select" and f["question_68581540"]["options"]
    assert {"veteran_status", "race", "gender"} <= f.keys()  # compliance
    assert f["latitude"]["type"] == "hidden"  # location_questions
    assert "location" not in f  # job-boards renders it as the candidate-location autocomplete (plan extras)


def test_normalize_adds_hispanic_before_race():
    """The API folds Hispanic/Latino into race; job-boards asks it first and shows race only after "No"."""
    ids = [x["field_id"] for x in normalize(DATA)]
    assert ids.index("hispanic_ethnicity") == ids.index("race") - 1
    h = _by_id(normalize(DATA))["hispanic_ethnicity"]
    assert h["type"] == "select" and h["options"] == ["Yes", "No", "Decline To Self Identify"]


def test_normalize_keeps_api_order():
    ids = [x["field_id"] for x in normalize(DATA)]
    assert ids[:4] == ["first_name", "last_name", "email", "phone"]


@pytest.mark.parametrize("answer,expect", [("Yes", "Yes"), ("yes", "Yes"), ("No", "No"), ("Maybe", None)])
def test_pick_option_exact_then_prefix(answer, expect):
    assert pick_option(["Yes", "No"], answer) == expect


def test_pick_option_word_prefix_only():
    assert pick_option(["Decline To Self Identify", "Male"], "Decline") == "Decline To Self Identify"
    assert pick_option(["Not sure"], "No") is None


def _plan(**kw):
    return build_plan(normalize(DATA), profile=PROFILE, answers_path=ANSWERS, company="Ledgerline",
                      files={"resume": "/tmp/r.pdf", "cover_letter": None}, **kw)


def test_plan_identity_files_and_hidden():
    f = _by_id(_plan()["fields"])
    assert f["first_name"]["value"] == "Alex" and f["last_name"]["value"] == "Example"
    assert f["email"]["value"] == "alex@example.com" and f["email"]["source"] == "profile"
    assert f["resume"]["value"] == "/tmp/r.pdf" and not f["resume"]["needs_review"]
    assert f["cover_letter"]["value"] is None
    assert f["latitude"]["needs_review"] is False and f["latitude"]["value"] is None


def test_plan_selects_are_exact_option_labels_or_review():
    for x in _plan()["fields"]:
        if x["type"] in ("select", "multiselect") and x["value"] is not None and "options" in x:  # extras have none
            assert x["value"] in x["options"], x
        if x["type"] == "checkbox_group" and x["value"] is not None:
            assert set(x["value"]) <= set(x["options"]), x
        if x["value"] is None and x["type"] not in ("hidden", "file"):  # optional files stay blank
            assert x["needs_review"], x


def test_plan_eeo_only_from_eeo_block():
    f = _by_id(_plan()["fields"])
    assert f["veteran_status"]["value"] == "I don't wish to answer" and f["veteran_status"]["source"] == "eeo"


def test_preferred_name_is_not_a_referral():  # "Preferred" contains "referred"
    f = _by_id(_plan()["fields"])
    assert f["question_68581528"]["value"] is None and f["question_68581528"]["needs_review"]


def test_plan_essay_left_for_review():
    f = _by_id(_plan()["fields"])
    assert f["question_68581533"]["value"] is None and f["question_68581533"]["needs_review"]


def test_plan_greenhouse_extras_only_where_profile_has_data():
    f = _by_id(_plan()["fields"])
    assert f["candidate-location"] == {"field_id": "candidate-location", "label": "Location (City)",
                                       "type": "select_async", "value": "Springfield", "source": "profile",
                                       "needs_review": False}
    assert f["school--0"]["value"] == "Springfield State University"
    assert f["start-year--0"]["value"] == "2022"
    assert f["country"]["value"] == "United States"  # example phone is 10 US digits
    prof = {**PROFILE, "identity": {**PROFILE["identity"], "country": "United States"}}
    f2 = _by_id(build_plan(normalize(DATA), profile=prof, answers_path=ANSWERS, company="x", files={})["fields"])
    assert f2["country"]["value"] == "United States"


def _paused(tmp_path, label):
    ans = tmp_path / "sa.yaml"
    ans.write_text("answers:\n  - key: current_employer\n    match: ['current employer']\n    answer: Foo\n")
    fields = [{"field_id": "q1", "label": label, "type": "text", "required": True, "options": []}]
    return build_plan(fields, profile=PROFILE, answers_path=ans, files={})["fields"][0]


@pytest.mark.parametrize("label,kind", [
    ("Are you legally authorized to work in the United States?", "legal"),
    ("What are your salary expectations?", "salary"),
    ("Please enter your Social Security Number", "sensitive"),
])
def test_plan_never_guesses_legal_salary_sensitive(tmp_path, label, kind):
    row = _paused(tmp_path, label)
    assert row["value"] is None and row["needs_review"] and row["source"] == f"pause:{kind}"


def test_pick_option_ambiguous_prefix_is_none():
    assert pick_option(["Yes, but I need sponsorship later", "Yes, I am a citizen"], "Yes") is None
    assert pick_option(["Yes", "Yes, but later"], "Yes") == "Yes"  # exact still wins


def test_plan_degree_derivation_and_unparseable_review():
    f = _by_id(_plan()["fields"])  # example profile: "Bachelor of Science, Computer Science", no discipline
    assert f["degree--0"]["value"] == "Bachelor's Degree" and f["discipline--0"]["value"] == "Computer Science"
    edu0 = {**PROFILE["education"][0], "degree": "BS Computer Science"}  # no level word, no comma: never guess
    f0 = _by_id(build_plan([], profile={**PROFILE, "education": [edu0]}, answers_path=ANSWERS, files={})["fields"])
    assert f0["degree--0"]["needs_review"] and f0["discipline--0"]["needs_review"]
    edu = {**PROFILE["education"][0], "degree": "BS", "discipline": "Computer Science"}
    f2 = _by_id(build_plan([], profile={**PROFILE, "education": [edu]}, answers_path=ANSWERS, files={})["fields"])
    assert f2["degree--0"]["value"] == "BS" and not f2["degree--0"]["needs_review"]
    assert f2["discipline--0"]["value"] == "Computer Science" and not f2["discipline--0"]["needs_review"]


@pytest.mark.unit
def test_carry_over_keeps_user_edits_and_skips_by_field_id():
    from careeros.apply.gh_schema import carry_over

    old = {"fields": [
        {"field_id": "a", "type": "text", "value": "mine", "source": "user", "needs_review": False},
        {"field_id": "b", "type": "text", "value": None, "source": "unanswered", "skipped": True, "needs_review": False},
        {"field_id": "gone", "type": "text", "value": "x", "source": "user", "needs_review": False},
        {"field_id": "c", "type": "text", "value": "old", "source": "standard:k", "needs_review": False}]}
    new = {"fields": [
        {"field_id": "a", "type": "text", "value": None, "source": "unanswered", "needs_review": True},
        {"field_id": "b", "type": "text", "value": None, "source": "unanswered", "needs_review": True},
        {"field_id": "c", "type": "text", "value": "new", "source": "standard:k", "needs_review": False}]}
    by = {f["field_id"]: f for f in carry_over(old, new)["fields"]}
    assert by["a"]["value"] == "mine" and by["a"]["source"] == "user" and not by["a"]["needs_review"]
    assert by["b"]["skipped"] is True and by["b"]["value"] is None
    assert by["c"]["value"] == "new" and "gone" not in by


DRAFT_FIELDS = [{"field_id": "q_why", "label": "Why do you want to work here?", "type": "textarea", "options": [],
                 "required": True},
                {"field_id": "q_sal", "label": "What are your salary expectations?", "type": "text", "options": [],
                 "required": True},
                {"field_id": "q_visa", "label": "Will you require visa sponsorship?", "type": "text", "options": [],
                 "required": True},
                {"field_id": "q_tea", "label": "Favourite tea", "type": "select", "options": ["Green", "Black"],
                 "required": False}]
DRAFTS = [{"question": "Why do you want to work here? ", "answer": "Because of the mission.", "type": "essay"},
          {"question": "What are your salary expectations?", "answer": "Lots", "type": "essay"},
          {"question": "Will you require visa sponsorship?", "answer": "No", "type": "essay"},
          {"question": "Favourite tea", "answer": "Green", "type": "essay"}]


@pytest.mark.unit
def test_build_plan_ai_draft_only_for_freetext_never_legal_salary():
    """REQ-105/DEC-010: answers.json drafts fill freetext fields with no saved answer, unreviewed; never
    legal/salary/EEO, never selects."""
    by = _by_id(build_plan(DRAFT_FIELDS, profile={}, answers_path=ANSWERS, files={}, drafts=DRAFTS)["fields"])
    assert by["q_why"]["value"] == "Because of the mission." and by["q_why"]["source"] == "ai_draft"
    assert by["q_why"]["reviewed"] is False and by["q_why"]["needs_review"] is True
    for fid in ("q_sal", "q_visa"):  # salary/legal: saved answer or pause, never the draft
        assert by[fid]["source"] != "ai_draft" and "reviewed" not in by[fid]
    assert by["q_tea"]["value"] is None and by["q_tea"]["source"] == "unanswered"
    assert _by_id(build_plan(DRAFT_FIELDS, profile={}, answers_path=ANSWERS, files={})["fields"])["q_why"]["value"] is None


@pytest.mark.unit
@pytest.mark.parametrize("bad", [{"answer": {"x": 1}}, {"answer": ["a"]}, {"answer": "Fine", "class": "sensitive"},
                                 {"answer": "Fine", "class": "salary_freeform"}, {"answer": "Fine", "class": "unknown"}])
def test_build_plan_ignores_non_text_or_sensitive_class_drafts(bad):
    drafts = [{"question": "Why do you want to work here?", **bad}]
    f = _by_id(build_plan(DRAFT_FIELDS, profile={}, answers_path=ANSWERS, files={}, drafts=drafts)["fields"])["q_why"]
    assert f["value"] is None and f["source"] != "ai_draft"

@pytest.mark.unit
def test_carry_over_keeps_draft_review_only_for_same_text():
    from careeros.apply.gh_schema import carry_over

    def plan(text, **kw):
        return {"fields": [{"field_id": "q", "type": "textarea", "value": text, "source": "ai_draft",
                            "reviewed": False, "needs_review": True, **kw}]}
    old = plan("A", reviewed=True, needs_review=False)
    assert carry_over(old, plan("A"))["fields"][0]["reviewed"] is True
    assert carry_over(old, plan("A"))["fields"][0]["needs_review"] is False
    assert carry_over(old, plan("B"))["fields"][0]["reviewed"] is False  # draft rewritten: review again
    assert carry_over(plan("A"), plan("A"))["fields"][0]["reviewed"] is False


def _extras_for(**edu_kw):
    edu = {**PROFILE["education"][0], **edu_kw}
    return _by_id(build_plan([], profile={**PROFILE, "education": [edu]}, answers_path=ANSWERS, files={})["fields"])


@pytest.mark.parametrize("degree,label", [
    ("Bachelor of Engineering, Software Engineering", "Bachelor's Degree"),
    ("Master of Science, Physics", "Master's Degree"),
    ("Associate of Arts", "Associate's Degree"),
    ("PhD, Physics", "Doctor of Philosophy (Ph.D.)"),
    ("Doctor of Philosophy, Physics", "Doctor of Philosophy (Ph.D.)"),
])
def test_extras_degree_level_maps_to_dropdown_label(degree, label):
    assert _extras_for(degree=degree)["degree--0"]["value"] == label


def test_extras_discipline_from_degree_comma_and_list_fallback():
    f = _extras_for(degree="Bachelor of Engineering, Software Engineering")
    assert f["discipline--0"]["value"] == "Software Engineering" and not f["discipline--0"]["needs_review"]
    f = _extras_for(discipline=["Software Engineering", "Computer Science"])
    assert f["discipline--0"]["value"] == ["Software Engineering", "Computer Science"]
    assert _extras_for(discipline="Math")["discipline--0"]["value"] == "Math"


def test_extras_month_and_end_year():
    f = _extras_for(start="2022-08", end="2026-05")
    assert (f["start-month--0"]["value"], f["end-month--0"]["value"]) == ("August", "May")
    assert f["start-year--0"]["value"] == "2022" and f["end-year--0"]["value"] == "2026"
    assert f["start-month--0"]["type"] == "select"
    g = _extras_for(start="2022", end=None)
    assert "start-month--0" not in g and "end-month--0" not in g and "end-year--0" not in g


@pytest.mark.parametrize("phone,value,review", [
    ("+1 415 555 0100", "United States", False), ("555-010-0199", "United States", False),
    ("+44 7700 900123", None, True), ("12345", None, True)])
def test_extras_phone_country(phone, value, review):
    prof = {**PROFILE, "identity": {**PROFILE["identity"], "phone": phone}}
    f = _by_id(build_plan([], profile=prof, answers_path=ANSWERS, files={})["fields"])
    assert f["country"]["value"] == value and f["country"]["needs_review"] is review


OFFERS = ["Job board", "Acme's Career Site", "Employee referral", "LinkedIn"]


def test_pick_option_word_subset_unique():
    assert pick_option(["Job board", "Acme's Career Site"], "Career Site") == "Acme's Career Site"
    assert pick_option(["I have not previously been employed at Acme", "I am a former Acme employee"],
                       "not previously employed") == "I have not previously been employed at Acme"
    assert pick_option(["Career Site A", "Career Site B"], "Career Site") is None  # ambiguous: review


def test_pick_option_never_crosses_words():
    assert pick_option(["Female", "Prefer not to say"], "Male") is None
    assert pick_option(["Not declared", "Female"], "No") is None


def test_pick_option_prefer_keywords_in_order():
    no = ["I have previously been employed at Acme", "I have not previously been employed at Acme"]
    assert pick_option(no, "No", prefer=["have not", "never", "no"]) == no[1]
    assert pick_option(OFFERS, "Company careers page", prefer=["careers page", "career site", "website"]) == OFFERS[1]
    assert pick_option(OFFERS, "Company careers page", prefer=["nothing"]) is None
    assert pick_option(["No", "Yes"], "Yes", prefer=["no"]) == "Yes"  # exact answer still wins over prefer


def test_plan_standard_answer_prefer_from_yaml(tmp_path):
    ans = tmp_path / "sa.yaml"
    ans.write_text("answers:\n  - key: referral\n    match: ['how did you hear']\n    answer: Company careers page\n"
                   "    prefer: ['career site', 'website']\n")
    fields = [{"field_id": "q1", "label": "How did you hear about us?", "type": "select", "required": True,
               "options": OFFERS}]
    row = build_plan(fields, profile=PROFILE, answers_path=ans, files={})["fields"][0]
    assert row["value"] == "Acme's Career Site"


def test_pick_option_subset_never_adds_a_negation():
    assert pick_option(["I do not require sponsorship", "Other"], "I require sponsorship") is None
    assert pick_option(["I don't need a visa", "Other"], "need a visa") is None
    assert pick_option(["I never worked here", "Other"], "worked here") is None
    assert pick_option(["I will require sponsorship", "I do not require sponsorship"],
                       "I require sponsorship") == "I will require sponsorship"


@pytest.mark.parametrize("degree", ["Doctor of Medicine", "Doctor of Education, Leadership", "Doctorate in Law"])
def test_extras_other_doctorates_are_not_phd(degree):
    assert _extras_for(degree=degree)["degree--0"]["value"] == degree  # typed as is, never claimed as a Ph.D.


def test_plan_prefer_comes_from_the_entry_that_matched(tmp_path):
    ans = tmp_path / "sa.yaml"
    ans.write_text("answers:\n  - key: referral\n    match: ['how did you hear']\n    answer: Company careers page\n"
                   "company_answers:\n  Acme:\n    - key: referral\n      match: ['where did you find']\n"
                   "      answer: LinkedIn\n      prefer: ['job board']\n")
    fields = [{"field_id": "q1", "label": "How did you hear about us?", "type": "select", "required": True,
               "options": OFFERS}]
    row = build_plan(fields, profile=PROFILE, answers_path=ans, company="Acme", files={})["fields"][0]
    assert row["value"] is None  # general entry answered; the company entry's prefer must not leak in


def test_transcript_upload_uses_the_saved_transcript(tmp_path):
    ans = tmp_path / "sa.yaml"
    ans.write_text("answers: []\n")
    fields = [{"field_id": "question_9", "label": "Please upload your most recent transcript.", "type": "file",
               "required": True, "options": []}]
    f = build_plan(fields, profile=PROFILE, answers_path=ans, files={"transcript": "/tmp/t.pdf"})["fields"][0]
    assert f["value"] == "/tmp/t.pdf" and f["source"] == "file"


def _emp(**exp_kw):
    exp = {**PROFILE["experience"][0], **exp_kw}
    return _by_id(build_plan([], profile={**PROFILE, "experience": [exp]}, answers_path=ANSWERS, files={})["fields"])


def test_extras_employment_current_role_ticks_box_and_skips_end_date():
    f = _emp(company="Acme", title="Developer", title_form="Software Engineer", start="2026-07", end="present")
    assert f["company-name-0"]["value"] == "Acme" and f["title-0"]["value"] == "Software Engineer"
    assert f["start-date-month-0"]["value"] == "July" and f["start-date-year-0"]["value"] == "2026"
    assert f["current-role-0_1"]["type"] == "checkbox" and f["current-role-0_1"]["value"] is True
    assert "end-date-month-0" not in f and "end-date-year-0" not in f


def test_extras_employment_past_role_has_end_date_and_no_box():
    f = _emp(company="Acme", title="Developer", start="2024-01", end="2025-03")
    assert f["title-0"]["value"] == "Developer"
    assert f["end-date-month-0"]["value"] == "March" and f["end-date-year-0"]["value"] == "2025"
    assert "current-role-0_1" not in f


def test_custom_eeo_question_answered_from_eeo_block(tmp_path):
    """HRT asks gender/veteran/race as custom questions, not the compliance block: same eeo answers apply."""
    from careeros.apply import gh_schema
    p = tmp_path / "sa.yaml"
    p.write_text("answers: []\neeo:\n  gender: Male\n  veteran: I am not a protected veteran\n", encoding="utf-8")
    fields = [{"field_id": "question_1", "label": "What is your gender?", "type": "select", "required": True,
               "options": ["Female", "Male", "Decline to self identify"]},
              {"field_id": "question_2", "label": "Are you a veteran?", "type": "select", "required": True,
               "options": ["I am a protected veteran", "I am not a protected veteran"]}]
    rows = gh_schema.build_plan(fields, profile={"identity": {}}, answers_path=p, files={}, ident={},
                                extras=False)["fields"]
    assert [(r["value"], r["source"]) for r in rows] == [("Male", "eeo"), ("I am not a protected veteran", "eeo")]
