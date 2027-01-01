from __future__ import annotations

import time
from pathlib import Path

from dropwatch.models import Listing, ScanReport, SourceResult
from dropwatch.state import StateStore, open_state


def make_listing(id_: str) -> Listing:
    return Listing(source="src", company="Stripe", title="Intern", listing_id=id_)


def test_cursor_roundtrip_persists_across_reopen(tmp_path: Path):
    db = tmp_path / "state.sqlite3"
    with open_state(db) as state:
        assert state.get_cursor("src").last_commit == ""
        state.set_cursor("src", "abc123", listing_count=7)
    with open_state(db) as state:
        cursor = state.get_cursor("src")
        assert cursor.last_commit == "abc123"
        assert cursor.listing_count == 7
        assert cursor.seeded is True
        assert cursor.last_scan_at > 0


def test_dedupe_ledger_survives_reopen(tmp_path: Path):
    db = tmp_path / "state.sqlite3"
    listings = [make_listing("a"), make_listing("b")]
    with open_state(db) as state:
        inserted = state.record_seen(listings, notified=True)
        assert inserted == 2
    with open_state(db) as state:
        fingerprints = [listing.fingerprint for listing in listings]
        assert state.known_fingerprints(fingerprints) == set(fingerprints)
        assert state.is_known(fingerprints[0]) is True
        assert state.is_known("unknown-fingerprint") is False
        # Re-recording is idempotent.
        assert state.record_seen(listings) == 0
        assert state.stats()["notified_listings"] == 2


def test_known_fingerprints_handles_large_batches(tmp_path: Path):
    with open_state(tmp_path / "s.sqlite3") as state:
        listings = [make_listing(str(i)) for i in range(1200)]
        state.record_seen(listings)
        fingerprints = [listing.fingerprint for listing in listings]
        assert len(state.known_fingerprints(fingerprints)) == 1200


def test_prune_removes_old_rows_only(tmp_path: Path):
    db = tmp_path / "state.sqlite3"
    with open_state(db) as state:
        state.record_seen([make_listing("old")])
        old_fp = make_listing("old").fingerprint
        ancient = int(time.time()) - 400 * 86400
        state._conn.execute(  # noqa: SLF001 - direct fixture setup
            "UPDATE seen_listing SET first_seen = ? WHERE fingerprint = ?",
            (ancient, old_fp),
        )
        state._conn.commit()  # noqa: SLF001
        state.record_seen([make_listing("fresh")])
        assert state.prune(120) == 1
        assert state.is_known(old_fp) is False
        assert state.is_known(make_listing("fresh").fingerprint) is True
        assert state.prune(0) == 0


def test_mark_notified(tmp_path: Path):
    with open_state(tmp_path / "s.sqlite3") as state:
        listing = make_listing("x")
        state.record_seen([listing], notified=False)
        assert state.stats()["notified_listings"] == 0
        state.mark_notified([listing.fingerprint])
        assert state.stats()["notified_listings"] == 1


def _report(dry_run: bool, matched: int = 0) -> ScanReport:
    report = ScanReport(started_at="2027-01-01T00:00:00+00:00", dry_run=dry_run)
    result = SourceResult(source="src", new_listings=matched)
    report.sources.append(result)
    report.finished_at = "2027-01-01T00:01:00+00:00"
    return report


def test_scan_history_is_recorded_and_trimmed(tmp_path: Path):
    db = tmp_path / "state.sqlite3"
    with open_state(db) as state:
        for _ in range(5):
            state.record_scan(_report(dry_run=False, matched=2))
        assert len(state.history(limit=10)) == 5
        assert state.trim_history(2) == 3
        history = state.history(limit=10)
        assert len(history) == 2
        assert history[0]["new_listings"] == 2
        assert history[0]["dry_run"] == 0


def test_last_successful_scan(tmp_path: Path):
    with open_state(tmp_path / "s.sqlite3") as state:
        assert state.last_successful_scan() is None
        failing = _report(dry_run=True)
        failing.notification_errors.append("boom")
        state.record_scan(failing)
        assert state.last_successful_scan() is None
        state.record_scan(_report(dry_run=True))
        assert state.last_successful_scan() is not None


def test_stats_and_all_cursors(tmp_path: Path):
    with open_state(tmp_path / "s.sqlite3") as state:
        state.set_cursor("a", "1")
        state.set_cursor("b", "2")
        assert [c.source for c in state.all_cursors()] == ["a", "b"]
        assert state.stats()["sources"] == 2


def test_store_creates_parent_directory(tmp_path: Path):
    nested = tmp_path / "deep" / "deeper" / "state.sqlite3"
    store = StateStore(nested)
    store.close()
    assert nested.exists()
