"""End-to-end scanner tests against real (local) git repositories."""

from __future__ import annotations

from pathlib import Path

import pytest

from dropwatch.config import NotifierConfig
from dropwatch.gitsource import GitMirror
from dropwatch.scanner import run_scan, scan_source
from dropwatch.state import open_state

from .conftest import listing_record


def no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture
def state(tmp_path: Path):
    with open_state(tmp_path / "state" / "dropwatch.sqlite3") as store:
        yield store


def test_first_run_seeds_baseline_without_notifying(upstream, make_config, state):
    upstream.write_listings([listing_record("Stripe", "SWE Intern")], "seed")
    config = make_config(upstream)
    report, _ = run_scan(config, state, dry_run=False)
    assert report.matches == []
    assert "baseline recorded" in report.sources[0].skipped
    assert state.get_cursor("test-source").last_commit == upstream.head
    assert state.get_cursor("test-source").seeded is True


def test_second_run_reports_only_new_listings(upstream, make_config, state):
    upstream.write_listings([listing_record("Stripe", "SWE Intern")], "seed")
    config = make_config(upstream)
    run_scan(config, state, dry_run=False)

    upstream.write_listings(
        [
            listing_record("Stripe", "SWE Intern"),
            listing_record("Stripe", "Infra Intern"),
            listing_record("Unwatched Corp", "Intern"),
        ],
        "add roles",
    )
    report, _ = run_scan(config, state, dry_run=False)
    titles = [m.listing.title for m in report.matches]
    assert titles == ["Infra Intern"]
    assert report.sources[0].new_listings == 2  # both new, one filtered out
    assert report.sources[0].commits_examined == 1
    assert report.matches[0].listing.commit == upstream.head


def test_no_new_commits_is_a_cheap_noop(upstream, make_config, state):
    upstream.write_listings([listing_record("Stripe", "SWE Intern")], "seed")
    config = make_config(upstream)
    run_scan(config, state, dry_run=False)
    report, _ = run_scan(config, state, dry_run=False)
    assert report.sources[0].skipped == "no new commits"
    assert report.matches == []


def test_listings_are_attributed_to_the_commit_that_added_them(
    upstream, make_config, state
):
    upstream.write_listings([listing_record("Stripe", "A")], "seed")
    config = make_config(upstream)
    run_scan(config, state, dry_run=False)

    first = upstream.write_listings(
        [listing_record("Stripe", "A"), listing_record("Stripe", "B")], "add B"
    )
    upstream.touch_unrelated()
    second = upstream.write_listings(
        [
            listing_record("Stripe", "A"),
            listing_record("Stripe", "B"),
            listing_record("Stripe", "C"),
        ],
        "add C",
    )
    report, _ = run_scan(config, state, dry_run=False)
    by_title = {m.listing.title: m.listing for m in report.matches}
    assert set(by_title) == {"B", "C"}
    assert by_title["B"].commit == first
    assert by_title["C"].commit == second
    assert by_title["B"].commit_time is not None
    assert report.sources[0].commits_examined == 3


def test_deduplication_across_separate_runs(upstream, make_config, state):
    upstream.write_listings([listing_record("Stripe", "A")], "seed")
    config = make_config(upstream)
    run_scan(config, state, dry_run=False)

    upstream.write_listings(
        [listing_record("Stripe", "A"), listing_record("Stripe", "B")], "add B"
    )
    first_report, _ = run_scan(config, state, dry_run=False)
    assert [m.listing.title for m in first_report.matches] == ["B"]
    baseline = first_report.sources[0].from_commit

    # Simulate a replayed run (a cloud run whose cursor save was lost but
    # whose ledger survived): B is rediscovered as "new" by the diff, and the
    # dedupe ledger must keep it from being announced twice.
    state.set_cursor("test-source", baseline, seeded=True)
    upstream.touch_unrelated("force a new head")
    second_report, _ = run_scan(config, state, dry_run=False)
    assert second_report.matches == []
    assert second_report.suppressed_duplicates == 1


def test_dry_run_persists_nothing(upstream, make_config, tmp_path):
    upstream.write_listings([listing_record("Stripe", "A")], "seed")
    config = make_config(upstream)
    with open_state(config.db_path) as state:
        run_scan(config, state, dry_run=False)  # seed baseline
        upstream.write_listings(
            [listing_record("Stripe", "A"), listing_record("Stripe", "B")], "add B"
        )
        cursor_before = state.get_cursor("test-source").last_commit
        report_a, _ = run_scan(config, state, dry_run=True)
        assert [m.listing.title for m in report_a.matches] == ["B"]
        assert state.get_cursor("test-source").last_commit == cursor_before
        assert state.stats()["seen_listings"] == 0
        assert state.stats()["scans"] == 1  # only the live seeding run

        # A repeated dry run produces the same answer.
        report_b, _ = run_scan(config, state, dry_run=True)
        assert [m.listing.title for m in report_b.matches] == ["B"]


def test_dry_run_suppresses_delivery_but_renders_payload(upstream, make_config, monkeypatch):
    monkeypatch.setenv("TEST_HOOK", "https://hooks.example.invalid/x")
    upstream.write_listings([listing_record("Stripe", "A")], "seed")
    notifiers = (NotifierConfig(kind="slack", name="slack", url_env="TEST_HOOK"),)
    config = make_config(upstream, notifiers=notifiers)
    with open_state(config.db_path) as state:
        run_scan(config, state, dry_run=False)
        upstream.write_listings(
            [listing_record("Stripe", "A"), listing_record("Stripe", "B")], "add B"
        )

        calls = []

        def poster(url, payload, headers, timeout):
            calls.append(url)
            return 200

        report, deliveries = run_scan(
            config, state, dry_run=True, sleeper=no_sleep, poster=poster
        )
    assert calls == []
    assert deliveries[0].skipped.startswith("dry run")
    assert "Stripe" in deliveries[0].payload_preview
    assert report.ok is True


def test_live_run_delivers_and_records(upstream, make_config, monkeypatch):
    monkeypatch.setenv("TEST_HOOK", "https://hooks.example.invalid/x")
    upstream.write_listings([listing_record("Stripe", "A")], "seed")
    notifiers = (NotifierConfig(kind="slack", name="slack", url_env="TEST_HOOK"),)
    config = make_config(upstream, notifiers=notifiers)
    posted = []

    def poster(url, payload, headers, timeout):
        posted.append(payload)
        return 200

    with open_state(config.db_path) as state:
        run_scan(config, state, dry_run=False, sleeper=no_sleep, poster=poster)
        upstream.write_listings(
            [listing_record("Stripe", "A"), listing_record("Stripe", "B")], "add B"
        )
        report, deliveries = run_scan(
            config, state, dry_run=False, sleeper=no_sleep, poster=poster
        )
        assert report.notified == 1
        assert deliveries[0].ok and not deliveries[0].skipped
        assert state.stats()["notified_listings"] == 1
        history = state.history(limit=5)
    assert len(posted) == 1
    assert "B" in posted[0]["text"]
    assert history[0]["notified"] == 1


def test_delivery_failure_is_reported_and_fails_the_run(upstream, make_config, monkeypatch):
    monkeypatch.setenv("TEST_HOOK", "https://hooks.example.invalid/x")
    upstream.write_listings([listing_record("Stripe", "A")], "seed")
    notifiers = (
        NotifierConfig(
            kind="slack",
            name="slack",
            url_env="TEST_HOOK",
            max_attempts=2,
            backoff_seconds=0,
        ),
    )
    config = make_config(upstream, notifiers=notifiers)

    def poster(url, payload, headers, timeout):
        raise TimeoutError("upstream timed out")

    with open_state(config.db_path) as state:
        run_scan(config, state, dry_run=False, sleeper=no_sleep, poster=poster)
        upstream.write_listings(
            [listing_record("Stripe", "A"), listing_record("Stripe", "B")], "add B"
        )
        report, _ = run_scan(
            config, state, dry_run=False, sleeper=no_sleep, poster=poster
        )
        assert report.ok is False
        assert report.notification_errors
        # Listing is still recorded so the next run does not stampede, but it
        # is not marked as notified.
        assert state.stats()["seen_listings"] == 1
        assert state.stats()["notified_listings"] == 0


def test_readme_fallback_source(upstream, make_config, state):
    upstream.write_readme_table(
        [("Stripe", "SWE Intern", "New York, NY", "https://s.example/1")], "seed readme"
    )
    config = make_config(upstream, listing_paths=(".github/scripts/listings.json", "README.md"))
    run_scan(config, state, dry_run=False)
    upstream.write_readme_table(
        [
            ("Stripe", "SWE Intern", "New York, NY", "https://s.example/1"),
            ("Stripe", "Data Intern", "Seattle, WA", "https://s.example/2"),
        ],
        "add row",
    )
    report, _ = run_scan(config, state, dry_run=False)
    assert [m.listing.title for m in report.matches] == ["Data Intern"]


def test_source_error_is_captured_not_raised(make_config, state, tmp_path, upstream):
    config = make_config(upstream)
    config.sources[0].clone_url = str(tmp_path / "does-not-exist")
    report, _ = run_scan(config, state, dry_run=False)
    assert report.sources[0].error
    assert report.ok is False


def test_only_sources_filter_rejects_unknown_name(upstream, make_config, state):
    upstream.write_listings([listing_record("Stripe", "A")], "seed")
    config = make_config(upstream)
    with pytest.raises(ValueError, match="no enabled source matched"):
        run_scan(config, state, dry_run=True, only_sources=["nope"])


def test_endpoint_diff_when_commit_walk_is_capped(upstream, make_config, state):
    upstream.write_listings([listing_record("Stripe", "A")], "seed")
    config = make_config(upstream, max_commits_per_run=2)
    run_scan(config, state, dry_run=False)
    for index in range(4):
        upstream.write_listings(
            [listing_record("Stripe", "A")]
            + [listing_record("Stripe", f"R{i}") for i in range(index + 1)],
            f"add R{index}",
        )
    report, _ = run_scan(config, state, dry_run=False)
    titles = sorted(m.listing.title for m in report.matches)
    assert titles == ["R0", "R1", "R2", "R3"]
    # Fallback path attributes everything to HEAD.
    assert {m.listing.commit for m in report.matches} == {upstream.head}


def test_scan_source_reports_missing_listing_paths(upstream, make_config, state):
    config = make_config(upstream, listing_paths=("does/not/exist.json",))
    scan = scan_source(config, config.sources[0], state)
    assert "none of the configured listing paths exist" in scan.result.error


def test_mirror_is_reused_between_runs(upstream, make_config, state):
    upstream.write_listings([listing_record("Stripe", "A")], "seed")
    config = make_config(upstream)
    run_scan(config, state, dry_run=False)
    mirror_path = config.cache_dir / config.sources[0].slug
    assert mirror_path.is_dir()
    mirror = GitMirror(upstream.url, upstream.branch, mirror_path)
    assert mirror.exists()
    assert mirror.head() == upstream.head
