"""Persistent scan state: source cursors, dedupe ledger, scan history.

A single SQLite file under the state directory holds everything that must
survive between separate cloud runs. The GitHub Actions workflow restores and
saves that directory around each run (see ``.github/workflows/dropwatch.yml``),
so state is durable even though each run gets a fresh container.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_cursor (
    source        TEXT PRIMARY KEY,
    last_commit   TEXT NOT NULL DEFAULT '',
    last_scan_at  INTEGER NOT NULL DEFAULT 0,
    seeded        INTEGER NOT NULL DEFAULT 0,
    listing_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS seen_listing (
    fingerprint  TEXT PRIMARY KEY,
    source       TEXT NOT NULL,
    company      TEXT NOT NULL,
    title        TEXT NOT NULL,
    url          TEXT NOT NULL DEFAULT '',
    first_seen   INTEGER NOT NULL,
    notified_at  INTEGER NOT NULL DEFAULT 0,
    commit_sha   TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS seen_listing_source_idx ON seen_listing(source);
CREATE INDEX IF NOT EXISTS seen_listing_first_seen_idx ON seen_listing(first_seen);

CREATE TABLE IF NOT EXISTS scan_history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at   TEXT NOT NULL,
    finished_at  TEXT NOT NULL DEFAULT '',
    dry_run      INTEGER NOT NULL DEFAULT 1,
    new_listings INTEGER NOT NULL DEFAULT 0,
    matched      INTEGER NOT NULL DEFAULT 0,
    notified     INTEGER NOT NULL DEFAULT 0,
    ok           INTEGER NOT NULL DEFAULT 1,
    report_json  TEXT NOT NULL DEFAULT '{}'
);
"""


@dataclass
class Cursor:
    """Where a source's incremental processing left off."""

    source: str
    last_commit: str = ""
    last_scan_at: int = 0
    seeded: bool = False
    listing_count: int = 0


class StateStore:
    """SQLite-backed scan state. Safe to use as a context manager."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    # -- lifecycle ---------------------------------------------------------

    def _migrate(self) -> None:
        with self._conn:
            self._conn.executescript(_SCHEMA)
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- cursors -----------------------------------------------------------

    def get_cursor(self, source: str) -> Cursor:
        row = self._conn.execute(
            "SELECT * FROM source_cursor WHERE source = ?", (source,)
        ).fetchone()
        if row is None:
            return Cursor(source=source)
        return Cursor(
            source=row["source"],
            last_commit=row["last_commit"],
            last_scan_at=row["last_scan_at"],
            seeded=bool(row["seeded"]),
            listing_count=row["listing_count"],
        )

    def set_cursor(
        self,
        source: str,
        last_commit: str,
        listing_count: int = 0,
        seeded: bool = True,
        scanned_at: int | None = None,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO source_cursor
                    (source, last_commit, last_scan_at, seeded, listing_count)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    last_commit = excluded.last_commit,
                    last_scan_at = excluded.last_scan_at,
                    seeded = excluded.seeded,
                    listing_count = excluded.listing_count
                """,
                (
                    source,
                    last_commit,
                    int(scanned_at if scanned_at is not None else time.time()),
                    1 if seeded else 0,
                    int(listing_count),
                ),
            )

    def all_cursors(self) -> list[Cursor]:
        rows = self._conn.execute(
            "SELECT * FROM source_cursor ORDER BY source"
        ).fetchall()
        return [
            Cursor(
                source=r["source"],
                last_commit=r["last_commit"],
                last_scan_at=r["last_scan_at"],
                seeded=bool(r["seeded"]),
                listing_count=r["listing_count"],
            )
            for r in rows
        ]

    # -- dedupe ledger -----------------------------------------------------

    def known_fingerprints(self, fingerprints: Sequence[str]) -> set[str]:
        """Subset of ``fingerprints`` already recorded."""
        found: set[str] = set()
        for chunk_start in range(0, len(fingerprints), 500):
            chunk = fingerprints[chunk_start : chunk_start + 500]
            placeholders = ",".join("?" * len(chunk))
            rows = self._conn.execute(
                f"SELECT fingerprint FROM seen_listing WHERE fingerprint IN ({placeholders})",  # noqa: S608 - placeholders only
                tuple(chunk),
            ).fetchall()
            found.update(r["fingerprint"] for r in rows)
        return found

    def is_known(self, fingerprint: str) -> bool:
        return bool(self.known_fingerprints([fingerprint]))

    def record_seen(self, listings: Iterable[Any], notified: bool = False) -> int:
        """Record listings in the dedupe ledger; returns rows newly inserted."""
        now = int(time.time())
        rows = [
            (
                listing.fingerprint,
                listing.source,
                listing.company,
                listing.title,
                listing.url,
                now,
                now if notified else 0,
                listing.commit,
            )
            for listing in listings
        ]
        if not rows:
            return 0
        fingerprints = [row[0] for row in rows]
        already = self.known_fingerprints(fingerprints)
        inserted = len({fp for fp in fingerprints if fp not in already})
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO seen_listing
                    (fingerprint, source, company, title, url, first_seen,
                     notified_at, commit_sha)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    notified_at = CASE
                        WHEN excluded.notified_at > 0 THEN excluded.notified_at
                        ELSE seen_listing.notified_at END
                """,
                rows,
            )
        return inserted

    def mark_notified(self, fingerprints: Iterable[str]) -> None:
        now = int(time.time())
        with self._conn:
            self._conn.executemany(
                "UPDATE seen_listing SET notified_at = ? WHERE fingerprint = ?",
                [(now, fp) for fp in fingerprints],
            )

    def prune(self, ttl_days: int) -> int:
        """Drop ledger rows older than ``ttl_days``; returns rows removed."""
        if ttl_days <= 0:
            return 0
        cutoff = int(time.time()) - ttl_days * 86400
        with self._conn:
            cur = self._conn.execute(
                "DELETE FROM seen_listing WHERE first_seen < ?", (cutoff,)
            )
            return cur.rowcount or 0

    # -- history -----------------------------------------------------------

    def record_scan(self, report: Any) -> int:
        """Append a scan report to history; returns its row id."""
        data = report.to_dict()
        new_listings = sum(s["new_listings"] for s in data["sources"])
        matched = sum(len(s["matches"]) for s in data["sources"])
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO scan_history
                    (started_at, finished_at, dry_run, new_listings, matched,
                     notified, ok, report_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["started_at"],
                    data["finished_at"],
                    1 if data["dry_run"] else 0,
                    new_listings,
                    matched,
                    data["notified"],
                    1 if data["ok"] else 0,
                    json.dumps(data, separators=(",", ":")),
                ),
            )
            return int(cur.lastrowid or 0)

    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM scan_history ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(r) for r in rows]

    def last_successful_scan(self) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM scan_history WHERE ok = 1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def trim_history(self, keep: int) -> int:
        """Keep only the newest ``keep`` history rows."""
        if keep <= 0:
            return 0
        with self._conn:
            cur = self._conn.execute(
                """
                DELETE FROM scan_history WHERE id NOT IN (
                    SELECT id FROM scan_history ORDER BY id DESC LIMIT ?
                )
                """,
                (int(keep),),
            )
            return cur.rowcount or 0

    # -- reporting ---------------------------------------------------------

    def stats(self) -> dict[str, int]:
        def scalar(sql: str) -> int:
            row = self._conn.execute(sql).fetchone()
            return int(row[0] or 0)

        return {
            "sources": scalar("SELECT COUNT(*) FROM source_cursor"),
            "seen_listings": scalar("SELECT COUNT(*) FROM seen_listing"),
            "notified_listings": scalar(
                "SELECT COUNT(*) FROM seen_listing WHERE notified_at > 0"
            ),
            "scans": scalar("SELECT COUNT(*) FROM scan_history"),
        }


def open_state(db_path: str | Path) -> StateStore:
    """Open (creating if needed) the state database."""
    return StateStore(db_path)

