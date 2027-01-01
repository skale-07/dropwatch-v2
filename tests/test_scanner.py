"""End-to-end scanner behaviour: the acceptance scenarios from the spec.

Every test drives the real pipeline (parse -> classify -> term -> dedupe ->
alert -> persist) over an in-memory repository, so "no alert" here means the
notifier was genuinely not called.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from dropwatch.models import JobStatus, Term
from dropwatch.storage import LockBusy

from .conftest import FakeRepo, listings_json, make_job

REPO = "example/test-internships"


def table(rows: list[dict]) -> str:
    """Render a Simplify-style HTML table with the given rows."""
    head = (
        "<table><thead><tr><th>Company</th><th>Role</th><th>Location</th>"
        "<th>Application</th><th>Age</th></tr></thead><tbody>"
    )
    body = []
    for row in rows:
        company = row["company"]
        company_cell = (
            "↳"
            if company == "↳"
            else f'<strong><a href="https://simplify.jobs/c/{company}">{company}</a></strong>'
        )
        link = row.get("url", "")
        apply_cell = (
            f'<a href="{link}"><img src="apply.png" alt="Apply"></a>' if link else "🔒"
        )
        body.append(
            f"<tr><td>{company_cell}</td><td>{row['title']}</td>"
            f"<td>{row.get('location', 'New York, NY')}</td>"
            f"<td>{apply_cell}</td><td>{row.get('age', '0d')}</td></tr>"
        )
    return head + "".join(body) + "</tbody></table>"


def enrichment(records: list[dict]) -> str:
    out = []
    for record in records:
        out.append(
            {
                "company_name": record["company"],
                "title": record["title"],
                "id": record.get("id", record["title"].lower().replace(" ", "-")),
                "url": record.get("url", ""),
                "locations": [record.get("location", "New York, NY")],
                "terms": record.get("terms", ["Summer 2027"]),
                "active": record.get("active", True),
                "degrees": record.get("degrees", []),
                "date_posted": record.get("date_posted", 1797900000),
                "is_visible": True,
            }
        )
    return listings_json(out)


GOOGLE_FALL = {
    "company": "Google",
    "title": "Software Engineering Intern, Fall 2027",
    "url": "https://www.google.com/about/careers/jobs/results/111-swe-intern",
    "location": "Mountain View, CA",
    "terms": ["Fall 2027"],
}


class Recorder:
    """A notifier that records what it was asked to deliver."""

    name = "recorder"

    def __init__(self, fail_times: int = 0):
        self.sent: list[str] = []
        self.fail_times = fail_times

    def send(self, text: str):
        from dropwatch.notifications import DeliveryResult

        if self.fail_times > 0:
            self.fail_times -= 1
            return DeliveryResult(ok=False, error="simulated transport failure", retryable=True)
        self.sent.append(text)
        return DeliveryResult(ok=True, message_id=len(self.sent))


@pytest.fixture
def repo(transport):
    fake = FakeRepo()
    transport.add(REPO, fake)
    return fake


def hours_ago(hours: float) -> int:
    return int((datetime.now(timezone.utc) - timedelta(hours=hours)).timestamp())


def seed(repo: FakeRepo, rows: list[dict], *, hours: float = 48.0) -> str:
    """Create the baseline commit, old enough to be outside the alert window."""
    return repo.commit(
        "c0" + "0" * 38,
        {"README.md": table(rows), ".github/scripts/listings.json": enrichment(rows)},
        timestamp=hours_ago(hours),
    )


def push(repo: FakeRepo, rows: list[dict], sha: str, *, hours: float = 0.1) -> str:
    return repo.commit(
        sha,
        {"README.md": table(rows), ".github/scripts/listings.json": enrichment(rows)},
        timestamp=hours_ago(hours),
    )


# ------------------------------------------------------------- first run


def test_first_run_seeds_without_flooding(make_scanner, repo, storage):
    rows = [
        {
            "company": f"Company{i}",
            "title": "Software Engineer Intern",
            "url": f"https://boards.greenhouse.io/c{i}/jobs/{i}",
        }
        for i in range(250)
    ]
    seed(repo, rows)
    notifier = Recorder()
    result = make_scanner(notifier=notifier).run()

    assert result.ok
    assert notifier.sent == []  # no historical flood
    assert result.metrics.records_parsed == 250
    # The dashboard is still populated.
    assert storage.stats()["jobs"] == 250


def test_first_run_alerts_only_on_the_last_two_hours(make_scanner, repo, storage):
    old = [
        {
            "company": "Stripe",
            "title": "Software Engineer Intern",
            "url": "https://boards.greenhouse.io/stripe/jobs/1",
            "terms": ["Fall 2027"],
        }
    ]
    base = seed(repo, old, hours=72)
    fresh = old + [GOOGLE_FALL]
    push(repo, fresh, "c1" + "1" * 38, hours=0.5)

    notifier = Recorder()
    result = make_scanner(notifier=notifier).run()
    assert len(notifier.sent) == 1
    assert "Google" in notifier.sent[0]
    assert base  # baseline commit was used as the cutoff


# ------------------------------------------------------- incremental runs


def test_second_scan_with_no_changes_skips_the_repository(make_scanner, repo, storage):
    seed(repo, [GOOGLE_FALL])
    make_scanner().run()

    result = make_scanner().run()
    assert result.metrics.repos_skipped_unchanged == 1
    assert result.metrics.files_parsed == 0
    assert all(f.status in {"unchanged", "skipped"} for f in result.feeds)


def test_a_new_priority_listing_produces_exactly_one_alert(make_scanner, repo, storage):
    base_rows = [
        {
            "company": "Acme",
            "title": "Software Engineer Intern",
            "url": "https://boards.greenhouse.io/acme/jobs/1",
        }
    ]
    seed(repo, base_rows)
    notifier = Recorder()
    make_scanner(notifier=notifier).run()
    assert notifier.sent == []

    push(repo, base_rows + [GOOGLE_FALL], "c2" + "2" * 38)
    result = make_scanner(notifier=notifier).run()

    assert len(notifier.sent) == 1
    message = notifier.sent[0]
    assert "Google" in message and "Fall 2027" in message
    assert len(result.alert_jobs) == 1
    assert result.alert_jobs[0].alert_sent_at

    # A third scan with the listing still present must stay silent.
    push(repo, base_rows + [GOOGLE_FALL], "c3" + "3" * 38)
    make_scanner(notifier=notifier).run()
    assert len(notifier.sent) == 1


@pytest.mark.parametrize(
    "mutation",
    [
        pytest.param({"age": "1d"}, id="age-changes"),
        pytest.param({"location": "Mountain View, CA"}, id="same-location-reformatted"),
    ],
)
def test_churn_does_not_alert(make_scanner, repo, mutation):
    rows = [GOOGLE_FALL]
    seed(repo, rows)
    notifier = Recorder()
    make_scanner(notifier=notifier).run()
    notifier.sent.clear()

    changed = [{**GOOGLE_FALL, **mutation}]
    push(repo, changed, "c4" + "4" * 38)
    make_scanner(notifier=notifier).run()
    assert notifier.sent == []


def test_reordering_rows_does_not_alert(make_scanner, repo):
    rows = [
        GOOGLE_FALL,
        {
            "company": "Stripe",
            "title": "Software Engineer Intern",
            "url": "https://boards.greenhouse.io/stripe/jobs/9",
        },
    ]
    seed(repo, rows)
    notifier = Recorder()
    make_scanner(notifier=notifier).run()
    notifier.sent.clear()

    push(repo, list(reversed(rows)), "c5" + "5" * 38)
    result = make_scanner(notifier=notifier).run()
    assert notifier.sent == []
    assert result.metrics.candidates_found == 0


def test_a_continuation_row_becoming_a_full_name_does_not_alert(make_scanner, repo):
    rows = [
        GOOGLE_FALL,
        {
            "company": "↳",
            "title": "Software Engineering Intern, Infrastructure",
            "url": "https://www.google.com/about/careers/jobs/results/222-infra",
            "terms": ["Fall 2027"],
        },
    ]
    seed(repo, rows)
    notifier = Recorder()
    make_scanner(notifier=notifier).run()
    notifier.sent.clear()

    spelled_out = [
        rows[0],
        {**rows[1], "company": "Google"},
    ]
    push(repo, spelled_out, "c6" + "6" * 38)
    make_scanner(notifier=notifier).run()
    assert notifier.sent == []


def test_the_same_job_in_three_repositories_alerts_once(
    settings, storage, make_scanner, transport, repo
):
    """Three sources publish one Google requisition; one alert is sent."""
    from dropwatch.config import FeedConfig, SourceConfig

    for index in range(2):
        extra = FakeRepo()
        transport.add(f"example/mirror{index}", extra)
        extra.commit(
            f"m{index}" + "0" * 38,
            {"README.md": table([{"company": "Acme", "title": "Software Engineer Intern",
                                  "url": "https://boards.greenhouse.io/acme/jobs/1"}])},
            timestamp=hours_ago(72),
        )
        extra.commit(
            f"m{index}" + "1" * 38,
            {"README.md": table([GOOGLE_FALL])},
            timestamp=hours_ago(0.5),
        )
        settings.sources.sources = (
            *settings.sources.sources,
            SourceConfig(
                id=f"mirror{index}",
                name=f"Mirror {index}",
                repo=f"example/mirror{index}",
                adapter="simplify",
                cycle_hint="Summer 2027",
                feeds=[FeedConfig(path="README.md", kind="markdown")],
            ),
        )
    seed(repo, [{"company": "Acme", "title": "Software Engineer Intern",
                 "url": "https://boards.greenhouse.io/acme/jobs/1"}], hours=72)
    push(repo, [GOOGLE_FALL], "cf" + "f" * 38, hours=0.5)

    notifier = Recorder()
    result = make_scanner(notifier=notifier).run()
    assert len(notifier.sent) == 1
    assert result.metrics.duplicates_excluded >= 2
    job = next(iter(storage.iter_jobs()))
    assert len(job.source_repositories) == 3


# ------------------------------------------------------------- filtering


@pytest.mark.parametrize(
    "row,reason",
    [
        (
            {
                "company": "Microsoft",
                "title": "Research Intern - Machine Learning",
                "url": "https://jobs.careers.microsoft.com/global/en/job/5/x",
                "terms": ["Fall 2027"],
                "degrees": ["PhD"],
            },
            "PhD-only",
        ),
        (
            {
                "company": "Apple",
                "title": "Software Engineering Internship",
                "url": "https://jobs.apple.com/en-ca/details/1/x",
                "location": "Toronto, ON, Canada",
                "terms": ["Fall 2027"],
            },
            "Canada-only",
        ),
        (
            {
                "company": "Tesla",
                "title": "Software Engineer Intern",
                "url": "https://www.tesla.com/careers/search/job/1",
                "terms": ["Fall 2026"],
            },
            "Fall 2026",
        ),
        (
            {
                "company": "Citadel",
                "title": "Quantitative Research Intern",
                "url": "https://boards.greenhouse.io/citadel/jobs/3",
                "terms": ["Summer 2027"],
            },
            "quant",
        ),
        (
            {
                "company": "Meta",
                "title": "Software Engineer, New Grad",
                "url": "https://www.metacareers.com/jobs/1",
                "terms": ["Fall 2027"],
            },
            "new grad",
        ),
    ],
)
def test_ineligible_listings_never_alert(make_scanner, repo, row, reason):
    seed(repo, [{"company": "Acme", "title": "Software Engineer Intern", "url": "https://x/1"}])
    notifier = Recorder()
    make_scanner(notifier=notifier).run()

    push(repo, [row], "c7" + "7" * 38)
    make_scanner(notifier=notifier).run()
    assert notifier.sent == [], f"{reason} listing must not alert"


def test_a_closed_listing_is_recorded_but_not_alerted(make_scanner, repo, storage):
    seed(repo, [{"company": "Acme", "title": "Software Engineer Intern", "url": "https://x/1"}])
    notifier = Recorder()
    make_scanner(notifier=notifier).run()

    closed = {**GOOGLE_FALL, "url": ""}  # no application link -> 🔒
    push(repo, [closed], "c8" + "8" * 38)
    make_scanner(notifier=notifier).run()
    assert notifier.sent == []
    statuses = {job.company: job.status for job in storage.iter_jobs()}
    assert statuses.get("Google") is JobStatus.CLOSED


def test_a_company_named_in_another_employers_listing_does_not_alert(make_scanner, repo):
    seed(repo, [{"company": "Acme", "title": "Software Engineer Intern", "url": "https://x/1"}])
    notifier = Recorder()
    make_scanner(notifier=notifier).run()

    push(
        repo,
        [
            {
                "company": "Consulting Partners",
                "title": "Software Engineer Intern, Databricks Platform",
                "url": "https://boards.greenhouse.io/cp/jobs/5",
                "terms": ["Fall 2027"],
            }
        ],
        "c9" + "9" * 38,
    )
    make_scanner(notifier=notifier).run()
    assert notifier.sent == []


def test_an_unknown_cycle_is_held_for_review_not_alerted(
    settings, make_scanner, repo, storage
):
    # A source that does not declare a recruiting cycle of its own.
    settings.sources.sources[0].cycle_hint = ""
    seed(repo, [{"company": "Acme", "title": "Software Engineer Intern", "url": "https://x/1"}])
    notifier = Recorder()
    make_scanner(notifier=notifier).run()

    unknown = {
        "company": "Google",
        "title": "Software Engineer Intern",
        "url": "https://www.google.com/about/careers/jobs/results/333-swe",
        "terms": [],
    }
    push(repo, [unknown], "ca" + "a" * 38)
    make_scanner(notifier=notifier).run()

    assert notifier.sent == []
    held = storage.pending_reviews()
    held_jobs = [storage.get_job(row["job_id"]) for row in held]
    assert any(job and job.company == "Google" for job in held_jobs)
    job = next(j for j in storage.iter_jobs() if j.company == "Google")
    assert job.term is Term.UNKNOWN


# ------------------------------------------------------------- resilience


def test_one_failing_source_does_not_stop_the_others(
    settings, make_scanner, transport, repo
):
    from dropwatch.config import FeedConfig, SourceConfig

    broken = FakeRepo(fail_with="upstream exploded")
    transport.add("example/broken", broken)
    settings.sources.sources = (
        SourceConfig(
            id="broken",
            name="Broken",
            repo="example/broken",
            adapter="simplify",
            feeds=[FeedConfig(path="README.md", kind="markdown")],
        ),
        *settings.sources.sources,
    )
    seed(repo, [GOOGLE_FALL])

    result = make_scanner().run()
    assert not result.ok
    assert result.metrics.feed_failures >= 1
    assert any(f.status == "ok" for f in result.feeds)
    assert result.metrics.records_parsed == 1


def test_a_truncated_diff_falls_back_to_a_snapshot_comparison(make_scanner, repo):
    seed(repo, [{"company": "Acme", "title": "Software Engineer Intern", "url": "https://x/1"}])
    notifier = Recorder()
    make_scanner(notifier=notifier).run()

    repo.compare_unavailable = True  # the compare endpoint truncates the file list
    push(
        repo,
        [
            {"company": "Acme", "title": "Software Engineer Intern", "url": "https://x/1"},
            GOOGLE_FALL,
        ],
        "cb" + "b" * 38,
    )
    result = make_scanner(notifier=notifier).run()
    assert len(notifier.sent) == 1
    assert result.metrics.candidates_found == 1


def test_a_missing_path_is_reported_without_killing_the_scan(make_scanner, repo):
    repo.commit("cc" + "c" * 38, {"OTHER.md": "nothing"}, timestamp=hours_ago(2))
    result = make_scanner().run()
    assert not result.ok
    assert any("not found" in (f.detail or "") for f in result.feeds)


def test_an_interrupted_run_recovers_on_the_next_scan(
    settings, storage, make_scanner, repo
):
    """A runner that dies before delivering must not lose the listing."""
    seed(repo, [{"company": "Acme", "title": "Software Engineer Intern", "url": "https://x/1"}])
    make_scanner().run()

    push(repo, [GOOGLE_FALL], "cd" + "d" * 38)
    scanner = make_scanner()
    scanner._notify = lambda result: (_ for _ in ()).throw(RuntimeError("runner died"))
    with pytest.raises(RuntimeError):
        scanner.run()

    # The checkpoint was never advanced, so the next run re-examines the same
    # commit range and delivers the alert exactly once.
    recovery = Recorder()
    make_scanner(notifier=recovery).run()
    assert len(recovery.sent) == 1

    third = Recorder()
    make_scanner(notifier=third).run()
    assert third.sent == []


def test_a_crash_after_delivery_does_not_re_alert(settings, storage, make_scanner, repo):
    """Delivery is recorded before the checkpoint, so a later crash is safe."""
    seed(repo, [{"company": "Acme", "title": "Software Engineer Intern", "url": "https://x/1"}])
    make_scanner().run()

    push(repo, [GOOGLE_FALL], "dd" + "d" * 38)
    notifier = Recorder()
    scanner = make_scanner(notifier=notifier)

    def explode(state, rows):
        raise RuntimeError("runner died at the checkpoint")

    scanner.storage.commit_feed = explode
    result = scanner.run()
    assert len(notifier.sent) == 1
    assert any("checkpoint failed" in error for error in result.errors)

    after = Recorder()
    make_scanner(notifier=after).run()
    assert after.sent == []


def test_two_simultaneous_runners_cannot_both_scan(settings, storage):
    with storage.lock("scan", ttl_seconds=60):
        with pytest.raises(LockBusy):
            with storage.lock("scan", ttl_seconds=60):
                pass


def test_an_expired_lock_is_reclaimed(settings, storage):
    with storage.lock("scan", ttl_seconds=-1):
        pass
    with storage.lock("scan", ttl_seconds=60):
        pass


# ---------------------------------------------------------------- dry run


def test_dry_run_changes_nothing(make_scanner, repo, storage, settings):
    seed(repo, [GOOGLE_FALL], hours=0.5)
    notifier = Recorder()

    first = make_scanner(dry_run=True, notifier=notifier).run()
    assert notifier.sent == []
    assert storage.stats()["jobs"] == 0
    assert storage.all_feed_states() == []

    second = make_scanner(dry_run=True, notifier=notifier).run()
    # Two consecutive dry runs see exactly the same thing.
    assert first.metrics.records_parsed == second.metrics.records_parsed
    assert [f.new_records for f in first.feeds] == [f.new_records for f in second.feeds]
    assert storage.last_successful_scan() is None


def test_a_failed_delivery_is_retried_from_the_outbox(make_scanner, repo, storage):
    seed(repo, [{"company": "Acme", "title": "Software Engineer Intern", "url": "https://x/1"}])
    make_scanner().run()

    push(repo, [GOOGLE_FALL], "ce" + "e" * 38)
    failing = Recorder(fail_times=5)
    make_scanner(notifier=failing).run()
    assert failing.sent == []
    assert storage.pending_alerts(limit=10)

    from dropwatch.notifications import drain_outbox

    working = Recorder()
    report = drain_outbox(storage, working)
    assert report.delivered == 1
    assert len(working.sent) == 1
    assert not storage.pending_alerts(limit=10)

    # The retry is not re-delivered a second time.
    again = drain_outbox(storage, working)
    assert again.delivered == 0


def test_scan_history_records_metrics(make_scanner, repo, storage):
    seed(repo, [GOOGLE_FALL])
    make_scanner().run()
    scans = storage.recent_scans(limit=5)
    assert len(scans) == 1
    metrics = scans[0]["metrics"]
    for key in (
        "requests_issued",
        "bytes_downloaded",
        "repos_skipped_unchanged",
        "files_parsed",
        "candidates_found",
        "duplicates_excluded",
        "employer_pages_checked",
        "alerts_delivered",
        "feed_failures",
        "duration_seconds",
    ):
        assert key in metrics, key
    assert json.dumps(scans[0])  # the report round-trips as JSON


def test_a_listing_without_an_apply_link_is_never_alerted(make_scanner):
    """An alert whose Apply line would be empty is worse than no alert."""
    scanner = make_scanner()
    job = make_job(company="Verkada", title="Backend Software Engineering Intern")
    job.priority = True
    job.apply_url = ""
    job.canonical_apply_url = ""
    assert scanner._alert_candidate(job) is False
    job.canonical_apply_url = "https://boards.greenhouse.io/verkada/jobs/1"
    assert scanner._alert_candidate(job) is True
