"""Normalization: companies, URLs, locations, cycles, degrees, dates."""

from __future__ import annotations

import pytest

from dropwatch.config import load_companies
from dropwatch.models import Term, TermEvidence
from dropwatch.normalization import (
    canonicalize_url,
    classify_degrees,
    detect_term,
    extract_ats,
    extract_graduation_years,
    infer_country,
    is_age_text,
    is_indirect_url,
    normalize_company,
    normalize_title,
    parse_date,
    resolve_term,
    split_locations,
    strip_emoji,
)

from .conftest import CONFIG_DIR


@pytest.fixture(scope="module")
def companies():
    return load_companies(CONFIG_DIR / "companies.yaml")


# ----------------------------------------------------------------- company


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Amazon.com Services LLC", "Amazon"),
        ("AWS", "Amazon"),
        ("Amazon Web Services", "Amazon"),
        ("Google LLC", "Google"),
        ("Meta Platforms, Inc.", "Meta"),
        ("Cursor", "Anysphere"),
        ("Cognition AI", "Cognition"),
        ("Datadog Inc.", "Datadog"),
        ("OpenAI Inc.", "OpenAI"),
        ("LinkedIn Corporation", "LinkedIn"),
    ],
)
def test_company_aliases_resolve_to_one_canonical_name(companies, raw, expected):
    assert companies.canonical_name(raw) == expected
    assert companies.is_priority(raw)


def test_priority_matching_is_never_substring_based(companies):
    """"Databricks" in a blurb must not make another employer priority."""
    assert companies.is_priority("Databricks")
    assert not companies.is_priority("Databricks Consulting Partners")
    assert not companies.is_priority("Metaphor")
    assert not companies.is_priority("Applebee's")
    assert not companies.is_priority("Google Cloud Reseller Ltd")


def test_original_company_name_is_preserved_for_display(companies):
    assert companies.canonical_name("Some Unlisted Startup") == "Some Unlisted Startup"


def test_normalize_company_strips_legal_suffixes():
    assert normalize_company("Stripe, Inc.") == "stripe"
    assert normalize_company("Jane Street Capital LLC") == "jane street capital"
    assert normalize_company("**Ramp**") == "ramp"


def test_strip_emoji_keeps_the_text():
    assert strip_emoji("Nuro ✓ 🆕") == "Nuro"
    assert strip_emoji("Software Engineer Intern 🔒🎓") == "Software Engineer Intern"


def test_normalize_title_is_stable():
    assert normalize_title("Software Engineer, Intern (Summer 2027)") == (
        "software engineer intern summer 2027"
    )


# --------------------------------------------------------------- locations


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("New York, NY", ["New York, NY"]),
        ("San Francisco, CA<br>Seattle, WA", ["San Francisco, CA", "Seattle, WA"]),
        ("Seattle, WA +4", ["Seattle, WA"]),
        ("Remote", ["Remote"]),
        ("Mountain View, CA | Austin, TX", ["Mountain View, CA", "Austin, TX"]),
    ],
)
def test_split_locations(raw, expected):
    assert split_locations(raw)[: len(expected)] == expected


@pytest.mark.parametrize(
    "locations,country",
    [
        (["New York, NY"], "US"),
        (["Seattle, Washington, USA"], "US"),
        (["Toronto, ON, Canada"], "non-US"),
        (["Edinburgh, UK"], "non-US"),
        (["London"], "non-US"),
        (["Bengaluru, India"], "non-US"),
        (["Remote"], "remote-unknown"),
        (["San Francisco, CA", "London"], "US"),
        (["Indianapolis, IN"], "US"),
        (["Wilmington, DE"], "US"),
        (["Denver, CO"], "US"),
    ],
)
def test_infer_country(locations, country):
    assert infer_country(locations) == country


# -------------------------------------------------------------------- urls


def test_canonicalize_strips_tracking_but_keeps_requisition_params():
    assert canonicalize_url(
        "https://boards.greenhouse.io/acme/jobs/12345?utm_source=Simplify&gh_src=abc"
    ) == "https://boards.greenhouse.io/acme/jobs/12345"
    assert canonicalize_url("https://nuro.ai/careersitem?gh_jid=8470421&utm_medium=x") == (
        "https://nuro.ai/careersitem?gh_jid=8470421"
    )
    assert canonicalize_url("https://jobs.example.com/apply?jobId=77&ref=github") == (
        "https://jobs.example.com/apply?jobId=77"
    )


def test_canonicalize_is_case_preserving_in_the_path():
    """Short links differ only by case: collapsing them merges two jobs."""
    assert canonicalize_url("https://go.vansh.nyc/1Yo") != canonicalize_url(
        "https://go.vansh.nyc/1yo"
    )


@pytest.mark.parametrize(
    "url,ats,job_id",
    [
        ("https://boards.greenhouse.io/acme/jobs/12345", "greenhouse", "12345"),
        ("https://job-boards.greenhouse.io/databricks/jobs/7654321", "greenhouse", "7654321"),
        ("https://nuro.ai/careersitem?gh_jid=8470421", "greenhouse", "8470421"),
        (
            "https://jobs.lever.co/palantir/d5486403-c050-4920-b2e0-91b69b61ebb2",
            "lever",
            "d5486403-c050-4920-b2e0-91b69b61ebb2",
        ),
        (
            "https://jobs.ashbyhq.com/skydio/8994767e-fd53-4ca2-b0ef-fe0923c1e260",
            "ashby",
            "8994767e-fd53-4ca2-b0ef-fe0923c1e260",
        ),
        (
            "https://nvidia.wd5.myworkdayjobs.com/en-US/site/job/US-CA/Intern_JR2032048",
            "workday",
            "JR2032048",
        ),
        ("https://www.amazon.jobs/en/jobs/10640394/swe-intern", "amazon", "10640394"),
        (
            "https://jobs.careers.microsoft.com/global/en/job/1800001/research-intern",
            "microsoft",
            "1800001",
        ),
        ("https://www.tesla.com/careers/search/job/swe-intern-229988", "tesla", "229988"),
        (
            "https://jobs.smartrecruiters.com/Acme/743999912345-software-intern",
            "smartrecruiters",
            "743999912345",
        ),
    ],
)
def test_extract_ats_requisition_ids(url, ats, job_id):
    found_ats, found_id = extract_ats(canonicalize_url(url))
    assert (found_ats, found_id) == (ats, job_id)


def test_aggregator_links_are_flagged_as_indirect():
    assert is_indirect_url("https://go.vansh.nyc/2c")
    assert is_indirect_url("https://simplify.jobs/p/abc")
    assert not is_indirect_url("https://jobs.lever.co/acme/123")


# ------------------------------------------------------------------- terms


@pytest.mark.parametrize(
    "text,term",
    [
        ("Software Engineer Intern, Summer 2027", Term.SUMMER_2027),
        ("Software Engineer Intern - Fall 2027", Term.FALL_2027),
        ("Autumn 2027 Software Engineering Placement", Term.FALL_2027),
        ("Fall 2027 Co-op (September - December 2027)", Term.FALL_2027),
        ("Software Engineer Co-op, August - December 2027", Term.FALL_2027),
        ("Summer 2026 Internship", Term.OTHER),
        ("Fall 2026 Co-op", Term.OTHER),
        ("Spring 2027 Internship", Term.OTHER),
        ("Winter 2027 Internship", Term.OTHER),
        ("Summer 2028 Internship", Term.OTHER),
        ("Software Engineer Intern", Term.UNKNOWN),
    ],
)
def test_detect_term(text, term):
    assert detect_term(text)[0] == term


def test_a_multi_cycle_posting_resolves_to_the_target_cycle():
    """Spring/Summer 2027 is kept because it also covers Summer 2027."""
    assert detect_term("Spring or Summer 2027 Internship")[0] == Term.SUMMER_2027
    assert detect_term("Summer/Fall 2027 Co-op")[0] == Term.FALL_2027


def test_resolve_term_prefers_the_strongest_evidence():
    term, evidence, _detail = resolve_term(
        [
            ("Fall 2027", TermEvidence.EMPLOYER_DESCRIPTION),
            ("Summer 2027", TermEvidence.STRUCTURED_METADATA),
            ("Summer 2027 Internship", TermEvidence.TITLE),
        ]
    )
    assert (term, evidence) == (Term.FALL_2027, TermEvidence.EMPLOYER_DESCRIPTION)


def test_resolve_term_falls_back_through_weaker_evidence():
    term, evidence, _ = resolve_term(
        [
            ("", TermEvidence.EMPLOYER_DESCRIPTION),
            ("Software Engineer Intern", TermEvidence.TITLE),
            ("Summer 2027", TermEvidence.SOURCE_SECTION),
        ]
    )
    assert (term, evidence) == (Term.SUMMER_2027, TermEvidence.SOURCE_SECTION)


def test_unknown_term_stays_unknown():
    term, evidence, _ = resolve_term([("Software Engineer Intern", TermEvidence.TITLE)])
    assert term is Term.UNKNOWN
    assert not term.is_target


# ----------------------------------------------------------------- degrees


@pytest.mark.parametrize(
    "text,graduate_only",
    [
        ("PhD", True),
        ("PhD candidates only", True),
        ("Master's or PhD", True),
        ("BS/MS/PhD", False),
        ("Bachelor's degree in progress", False),
        ("", False),
        ("Undergraduate", False),
    ],
)
def test_classify_degrees(text, graduate_only):
    _description, is_graduate_only = classify_degrees(text)
    assert is_graduate_only is graduate_only


def test_graduation_years_are_extracted():
    assert extract_graduation_years("Graduating in 2029 or 2030") == [2029, 2030]
    assert extract_graduation_years("Class of 2027") == [2027]
    assert extract_graduation_years("no years here") == []


# ------------------------------------------------------------------- dates


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026-12-30", "2026-12-30"),
        ("1798000000", "2026-12-23"),
        ("Dec 30, 2026", "2026-12-30"),
        ("2027-01-01T04:50:04.444Z", "2027-01-01"),
        ("", ""),
        ("nonsense", ""),
    ],
)
def test_parse_date(raw, expected):
    assert parse_date(raw) == expected


def test_age_text_is_recognized_and_never_used_as_a_date():
    assert is_age_text("0d")
    assert is_age_text("12d")
    assert is_age_text("3mo")
    assert not is_age_text("Dec 30")
    assert parse_date("5d") == ""
