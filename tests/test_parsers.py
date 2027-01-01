"""Adapter tests against fixtures sliced from the real upstream formats."""

from __future__ import annotations

import pytest

from dropwatch.adapters import apply_enrichment, get_adapter
from dropwatch.config import FeedConfig, SourceConfig
from dropwatch.normalization import canonicalize_url

from .conftest import fixture


def source(adapter: str, **kwargs) -> SourceConfig:
    feeds = kwargs.pop("feeds", [FeedConfig(path="README.md", kind="markdown")])
    return SourceConfig(
        id=kwargs.pop("id", adapter),
        name=adapter,
        repo=kwargs.pop("repo", f"example/{adapter}"),
        adapter=adapter,
        feeds=feeds,
        **kwargs,
    )


def parse(adapter_name: str, text: str, feed: FeedConfig | None = None, **kwargs):
    src = source(adapter_name, **kwargs)
    feed = feed or src.feeds[0]
    return get_adapter(src).parse(feed, text)


# ---------------------------------------------------------------- simplify


def test_simplify_html_table_rows_and_continuation():
    result = parse("simplify", fixture("simplify_readme.md"), cycle_hint="Summer 2027")
    by_title = {r.title: r for r in result.records}
    assert "Software Engineering Intern, Summer 2027" in by_title

    first = by_title["Software Engineering Intern, Summer 2027"]
    assert first.company == "Google"
    assert first.locations == ["Mountain View, CA"]
    # Tracking parameters are stripped from the identity URL.
    assert canonicalize_url(first.apply_url) == (
        "https://google.com/about/careers/applications/jobs/results/"
        "123456789-software-engineering-intern"
    )

    # "↳" inherits the company of the row above it.
    cont = by_title["Software Engineering Intern, Infrastructure"]
    assert cont.company == "Google"
    assert cont.locations == ["Seattle, WA"]


def test_simplify_flags_closed_and_degree_rows():
    result = parse("simplify", fixture("simplify_readme.md"))
    rows = {r.title: r for r in result.records}
    closed = rows["Software Engineer Intern, Autopilot"]
    assert closed.closed is True
    # A closed row has no application link and must not borrow the company URL.
    assert "simplify.jobs/c/" not in closed.apply_url

    grad = rows["Research Intern - Machine Learning"]
    assert "advanced degree" in grad.degree_text.lower()


def test_simplify_enrichment_supplies_terms_and_degrees():
    src = source(
        "simplify",
        feeds=[
            FeedConfig(path="README.md", kind="markdown"),
            FeedConfig(path="listings.json", kind="json", role="enrichment"),
        ],
    )
    adapter = get_adapter(src)
    enrichment = adapter.enrich(src.feeds[1], fixture("simplify_listings.json"))
    assert enrichment

    result = adapter.parse(src.feeds[0], fixture("simplify_readme.md"))
    for record in result.records:
        apply_enrichment(record, enrichment)
    rows = {r.title: r for r in result.records}
    assert rows["Software Engineering Intern, Summer 2027"].extra["structured_terms"] == ["Summer 2027"]
    assert rows["Software Engineering Intern, Infrastructure"].extra["structured_terms"] == ["Fall 2027"]
    assert "phd" in rows["Research Intern - Machine Learning"].degree_text.lower()
    assert rows["Software Engineering Intern, Summer 2027"].source_record_id


# ------------------------------------------------------------------- vansh


def test_vansh_pipe_table_and_short_links():
    result = parse("vansh", fixture("vansh_readme.md"), id="vansh", cycle_hint="Summer 2027")
    rows = {r.title: r for r in result.records}
    snowflake = rows["Software Engineer Intern, Database Engineering"]
    assert snowflake.company == "Snowflake"
    assert snowflake.apply_url.startswith("https://go.vansh.nyc/2c")
    # "↳" continuation keeps the employer.
    assert rows["Software Engineer Intern, Data Platform"].company == "Snowflake"
    # 🛂 is recorded as a sponsorship note, not part of the title.
    assert "🛂" not in rows["Data Scientist Intern"].title


def test_vansh_enrichment_maps_season_to_a_cycle():
    src = source(
        "vansh",
        id="vansh",
        cycle_hint="Summer 2027",
        feeds=[
            FeedConfig(path="README.md", kind="markdown"),
            FeedConfig(path="listings.json", kind="json", role="enrichment"),
        ],
    )
    adapter = get_adapter(src)
    enrichment = adapter.enrich(src.feeds[1], fixture("vansh_listings.json"))
    result = adapter.parse(src.feeds[0], fixture("vansh_readme.md"))
    for record in result.records:
        apply_enrichment(record, enrichment)
    rows = {r.title: r for r in result.records}
    assert rows["Software Engineer Intern, Database Engineering"].extra[
        "structured_terms"
    ] == ["Fall 2027"]


# ------------------------------------------------------------- speedyapply


def test_speedyapply_reads_variable_columns():
    result = parse("speedyapply", fixture("speedyapply_readme.md"))
    rows = {r.company: r for r in result.records}
    assert set(rows) == {"NVIDIA", "Uber", "Hermeus"}
    assert rows["NVIDIA"].locations == ["Santa Clara, CA"]
    assert "myworkdayjobs.com" in rows["NVIDIA"].apply_url
    # The second table has no Salary column; the link must still be found.
    assert "jobs.lever.co/hermeus" in rows["Hermeus"].apply_url


# ----------------------------------------------------------- faang tracker


def test_faang_tracker_takes_company_from_heading():
    result = parse("faang_tracker", fixture("faang_tracker_readme.md"))
    companies = {r.company for r in result.records}
    assert companies == {"Adobe", "Amazon"}
    rows = {r.title: r for r in result.records}
    assert rows["2027 Intern - Research Scientist"].degree_text.strip() == "PhD"
    assert rows["Software Development Engineer Intern, Fall 2027"].company == "Amazon"
    # The index table at the top is not a listing table.
    assert "Open internships" not in {r.title for r in result.records}


# ------------------------------------------------------------------- zshah


def test_zshah_section_supplies_the_cycle():
    result = parse("zshah", fixture("zshah_readme.md"))
    rows = {r.company: r for r in result.records}
    assert "Summer 2027" in rows["Nuro"].term_text
    assert "Fall 2026" in rows["Tesla"].term_text
    # "cycle not stated" must not be read as a cycle.
    assert rows["Woven"].term_text == rows["Woven"].title
    assert rows["Woven"].extra["cycle_not_stated"] is True
    assert "gh_jid=8470421" in rows["Nuro"].apply_url


def test_zshah_ignores_the_recently_closed_changelog():
    """Roles the source dropped are not openings and must never alert.

    The changelog table is shaped like a listing table (Company | Role |
    Cycle | Closed | Why) and sits inside a <details> block, so both the
    summary text and the header names have to be enough to recognise it.
    """
    result = parse("zshah", fixture("zshah_readme.md"))
    companies = {r.company for r in result.records}
    assert "Verkada" not in companies
    assert "GoFundMe" not in companies
    titles = {r.title for r in result.records}
    assert not any("Backend Software Engineering Intern" in t for t in titles)
    # Rows with no apply link are exactly what the changelog produced, so the
    # surviving rows should all carry one.
    assert all(r.apply_url for r in result.records)


# ---------------------------------------------------------------- applyguy


def test_applyguy_prefers_listing_url_over_aggregator_url():
    feed = FeedConfig(path="data/internships.json", kind="json")
    result = parse(
        "applyguy", fixture("applyguy_internships.json"), feed=feed,
        feeds=[FeedConfig(path="data/internships.json", kind="json")],
    )
    rows = {r.company: r for r in result.records}
    assert rows["Nuro"].apply_url == "https://nuro.ai/careersitem?gh_jid=8470421"
    assert rows["Nuro"].extra["structured_terms"] == ["Summer 2027"]
    # "Not specified" is not a cycle.
    assert rows["gianteagle"].extra["structured_terms"] == []


# -------------------------------------------------------- simple adapters


def test_headcount_uses_the_employer_link_not_the_aggregator():
    result = parse("headcount", fixture("headcount_readme.md"), id="headcount")
    rows = {r.company: r for r in result.records}
    assert rows["Skydio"].apply_url.startswith("https://jobs.ashbyhq.com/skydio/")
    assert "headcountlabs.com" not in rows["Skydio"].apply_url
    assert rows["Woven by Toyota"].locations == ["Ann Arbor, MI"]


def test_surya_reads_the_terms_column():
    feed = FeedConfig(path="listings/software-engineering.md", kind="markdown")
    result = parse(
        "surya", fixture("surya_listing.md"), feed=feed, id="surya",
        feeds=[feed],
    )
    rows = {r.company: r for r in result.records}
    assert "Summer 2027" in rows["Stripe"].term_text
    assert "Fall 2027" in rows["Ramp"].term_text
    assert "2027" not in rows["UBS"].term_text.replace("2026", "")


def test_startups_region_file_sets_the_location_and_keeps_apply_link():
    feed = FeedConfig(path="regions/sf-bay-area.md", kind="markdown", region="SF Bay Area")
    result = parse(
        "startups", fixture("startups_region.md"), feed=feed, id="startups", feeds=[feed]
    )
    rows = {r.company: r for r in result.records}
    assert rows["Sierra"].apply_url.startswith("https://jobs.ashbyhq.com/Sierra/")
    assert rows["Mistral"].locations == ["Paris"]


@pytest.mark.parametrize(
    "name,adapter,kwargs",
    [
        ("simplify_readme.md", "simplify", {}),
        ("vansh_readme.md", "vansh", {}),
        ("speedyapply_readme.md", "speedyapply", {}),
        ("faang_tracker_readme.md", "faang_tracker", {}),
        ("zshah_readme.md", "zshah", {}),
        ("headcount_readme.md", "headcount", {}),
    ],
)
def test_parsers_are_deterministic(name, adapter, kwargs):
    first = parse(adapter, fixture(name), **kwargs)
    second = parse(adapter, fixture(name), **kwargs)
    assert [r.fingerprint() for r in first.records] == [
        r.fingerprint() for r in second.records
    ]


def test_missing_table_is_an_empty_parse_not_a_crash():
    result = parse("simplify", "# Heading only\n\nNo tables here.\n")
    assert result.records == []
