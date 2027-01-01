"""Deduplication: never alert twice, never collapse two real openings."""

from __future__ import annotations

from dropwatch.deduplication import (
    Deduplicator,
    compatible,
    dedupe_keys,
    merge_jobs,
)
from dropwatch.models import JobStatus, Term, TermEvidence

from .conftest import make_job


def test_requisition_id_is_the_primary_key():
    a = make_job(
        company="Databricks",
        ats="greenhouse",
        employer_job_id="7654321",
        canonical_apply_url="https://job-boards.greenhouse.io/databricks/jobs/7654321",
    )
    b = make_job(
        company="Databricks",
        title="SWE Intern",  # the repos disagree about the title
        ats="greenhouse",
        employer_job_id="7654321",
        canonical_apply_url="https://boards.greenhouse.io/databricks/jobs/7654321?utm_source=x",
    )
    assert set(dedupe_keys(a)) & set(dedupe_keys(b))


def test_distinct_requisition_ids_are_never_collapsed(storage):
    """They share a fuzzy key, but the requisition ids keep them apart."""
    a = make_job(ats="greenhouse", employer_job_id="111")
    b = make_job(ats="greenhouse", employer_job_id="222")
    assert not compatible(a, b)

    dedupe = Deduplicator(storage)
    dedupe.persist(dedupe.resolve(a))
    outcome = dedupe.resolve(b)
    assert outcome.is_new


def test_an_aggregator_copy_merges_into_the_direct_posting(storage):
    """The same opening, once with the employer link and once via a shortener."""
    direct = make_job(
        company="Snowflake",
        ats="workday",
        employer_job_id="JR123",
        canonical_apply_url="https://snowflake.wd1.myworkdayjobs.com/jobs/JR123",
    )
    dedupe = Deduplicator(storage)
    dedupe.persist(dedupe.resolve(direct))

    via_aggregator = make_job(
        company="Snowflake", canonical_apply_url="https://go.vansh.nyc/2c"
    )
    outcome = Deduplicator(storage).resolve(via_aggregator)
    assert not outcome.is_new
    assert outcome.job.employer_job_id == "JR123"


def test_short_links_differing_only_by_case_stay_separate():
    a = make_job(company="VT Industries", canonical_apply_url="https://go.vansh.nyc/1Yo")
    b = make_job(company="Amazon", canonical_apply_url="https://go.vansh.nyc/1yo")
    assert not set(dedupe_keys(a)) & set(dedupe_keys(b))


def test_same_company_title_term_and_location_dedupe_conservatively():
    a = make_job(locations=["New York, NY"], canonical_apply_url="")
    b = make_job(locations=["New York, NY"], canonical_apply_url="")
    assert set(dedupe_keys(a)) & set(dedupe_keys(b))


def test_different_locations_are_different_openings():
    a = make_job(locations=["New York, NY"], canonical_apply_url="")
    b = make_job(locations=["Seattle, WA"], canonical_apply_url="")
    assert not set(dedupe_keys(a)) & set(dedupe_keys(b))


def test_merge_keeps_every_source_and_prefers_the_direct_link():
    existing = make_job(
        canonical_apply_url="https://go.vansh.nyc/2c",
        apply_url="https://go.vansh.nyc/2c",
        source_repositories=["vanshb03/Summer2027-Internships"],
        source_urls=["https://go.vansh.nyc/2c"],
    )
    incoming = make_job(
        canonical_apply_url="https://boards.greenhouse.io/stripe/jobs/5",
        apply_url="https://boards.greenhouse.io/stripe/jobs/5",
        ats="greenhouse",
        employer_job_id="5",
        source_repositories=["SimplifyJobs/Summer2027-Internships"],
        source_urls=["https://boards.greenhouse.io/stripe/jobs/5"],
        locations=["New York, NY", "Seattle, WA"],
    )
    outcome = merge_jobs(existing, incoming)
    merged, changed = outcome.job, outcome.changed
    assert changed
    assert merged.canonical_apply_url == "https://boards.greenhouse.io/stripe/jobs/5"
    assert merged.employer_job_id == "5"
    assert len(merged.source_repositories) == 2
    assert merged.locations == ["New York, NY", "Seattle, WA"]
    # The aggregator link is kept as a source, not lost.
    assert "https://go.vansh.nyc/2c" in merged.source_urls


def test_merge_upgrades_the_term_only_on_stronger_evidence():
    existing = make_job(term=Term.SUMMER_2027, term_evidence=TermEvidence.TITLE)
    stronger = make_job(
        term=Term.FALL_2027, term_evidence=TermEvidence.STRUCTURED_METADATA
    )
    merged = merge_jobs(existing, stronger).job
    assert merged.term is Term.FALL_2027

    weaker = make_job(term=Term.UNKNOWN, term_evidence=TermEvidence.SOURCE_CYCLE)
    merged2 = merge_jobs(merged, weaker).job
    assert merged2.term is Term.FALL_2027


def test_a_reopened_listing_updates_status_without_a_new_alert():
    closed = make_job(
        status=JobStatus.CLOSED,
        ats="lever",
        employer_job_id="abc",
        alert_sent_at="2027-01-01T00:00:00+00:00",
    )
    reopened = make_job(status=JobStatus.ACTIVE, ats="lever", employer_job_id="abc")
    outcome = merge_jobs(closed, reopened)
    merged = outcome.job
    assert merged.status is JobStatus.ACTIVE
    assert outcome.changed
    # The alert timestamp survives, so the notifier will not fire again.
    assert merged.alert_sent_at == "2027-01-01T00:00:00+00:00"


def test_deduplicator_matches_within_a_run_and_across_runs(settings, storage):
    dedupe = Deduplicator(storage)
    first = make_job(ats="greenhouse", employer_job_id="999")
    outcome = dedupe.resolve(first)
    assert outcome.is_new
    dedupe.persist(outcome)

    # Same requisition from a second repository in the same run.
    again = dedupe.resolve(
        make_job(
            ats="greenhouse",
            employer_job_id="999",
            source_repositories=["other/repo"],
        )
    )
    assert not again.is_new
    assert again.job.job_id == outcome.job.job_id

    # And in a later run, through storage.
    later = Deduplicator(storage)
    third = later.resolve(make_job(ats="greenhouse", employer_job_id="999"))
    assert not third.is_new


def test_url_alias_links_a_short_link_to_the_resolved_posting(settings, storage):
    storage.set_alias(
        "https://go.vansh.nyc/2c", "https://boards.greenhouse.io/snowflake/jobs/42"
    )
    dedupe = Deduplicator(storage)
    direct = make_job(
        company="Snowflake",
        canonical_apply_url="https://boards.greenhouse.io/snowflake/jobs/42",
        ats="greenhouse",
        employer_job_id="42",
    )
    dedupe.persist(dedupe.resolve(direct))

    short = make_job(company="Snowflake", canonical_apply_url="https://go.vansh.nyc/2c")
    outcome = Deduplicator(storage).resolve(short)
    assert not outcome.is_new
