"""Durable state: feed checkpoints, snapshots, jobs, aliases, alerts, outbox.

One SQLite database holds everything that has to survive between ephemeral
cloud runs (spec §13). Writes are transactional, a feed checkpoint is never
advanced before its records are durably stored, and a lease-based lock keeps
two overlapping runs from processing or notifying twice.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from .models import Job, JobStatus, Term, utcnow_iso

log = logging.getLogger(__name__)

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS repo_state (
    repo           TEXT PRIMARY KEY,
    default_branch TEXT NOT NULL DEFAULT '',
    head_sha       TEXT NOT NULL DEFAULT '',
    etag           TEXT NOT NULL DEFAULT '',
    checked_at     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS feed_state (
    source_id    TEXT NOT NULL,
    feed_path    TEXT NOT NULL,
    repo         TEXT NOT NULL DEFAULT '',
    branch       TEXT NOT NULL DEFAULT '',
    last_commit  TEXT NOT NULL DEFAULT '',
    seeded       INTEGER NOT NULL DEFAULT 0,
    record_count INTEGER NOT NULL DEFAULT 0,
    last_ok_at   TEXT NOT NULL DEFAULT '',
    last_error   TEXT NOT NULL DEFAULT '',
    failures     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (source_id, feed_path)
);

CREATE TABLE IF NOT EXISTS feed_record (
    source_id   TEXT NOT NULL,
    feed_path   TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    job_id      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source_id, feed_path, fingerprint)
);

CREATE TABLE IF NOT EXISTS job (
    job_id        TEXT PRIMARY KEY,
    company_key   TEXT NOT NULL DEFAULT '',
    company       TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    term          TEXT NOT NULL DEFAULT 'unknown',
    category      TEXT NOT NULL DEFAULT '',
    country       TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'active',
    priority      INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL DEFAULT '',
    last_seen_at  TEXT NOT NULL DEFAULT '',
    alert_sent_at TEXT NOT NULL DEFAULT '',
    payload       TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS job_company_idx ON job(company_key);
CREATE INDEX IF NOT EXISTS job_term_idx ON job(term);
CREATE INDEX IF NOT EXISTS job_first_seen_idx ON job(first_seen_at);

CREATE TABLE IF NOT EXISTS job_key (
    key    TEXT PRIMARY KEY,
    job_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS url_alias (
    alias_url     TEXT PRIMARY KEY,
    canonical_url TEXT NOT NULL,
    resolved_at   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS verification_cache (
    key         TEXT PRIMARY KEY,
    status      TEXT NOT NULL DEFAULT '',
    eligibility TEXT NOT NULL DEFAULT '',
    reason      TEXT NOT NULL DEFAULT '',
    checked_at  TEXT NOT NULL DEFAULT '',
    payload     TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS alert (
    job_id     TEXT PRIMARY KEY,
    sent_at    TEXT NOT NULL DEFAULT '',
    channel    TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS outbox (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id     TEXT NOT NULL,
    channel    TEXT NOT NULL DEFAULT 'telegram',
    payload    TEXT NOT NULL DEFAULT '{}',
    state      TEXT NOT NULL DEFAULT 'pending',
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS outbox_state_idx ON outbox(state);
CREATE UNIQUE INDEX IF NOT EXISTS outbox_job_channel_idx
    ON outbox(job_id, channel);

CREATE TABLE IF NOT EXISTS pending_review (
    job_id     TEXT PRIMARY KEY,
    reason     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    attempts   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS scan (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    ok          INTEGER NOT NULL DEFAULT 1,
    dry_run     INTEGER NOT NULL DEFAULT 1,
    metrics     TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS run_lock (
    name       TEXT PRIMARY KEY,
    owner      TEXT NOT NULL DEFAULT '',
    expires_at REAL NOT NULL DEFAULT 0
);
"""


@dataclass
class FeedState:
    source_id: str
    feed_path: str
    repo: str = ""
    branch: str = ""
    last_commit: str = ""
    seeded: bool = False
    record_count: int = 0
    last_ok_at: str = ""
    last_error: str = ""
    failures: int = 0

    @property
    def key(self) -> str:
        return f"{self.source_id}:{self.feed_path}"


class LockBusy(RuntimeError):
    """Another run holds the scan lock."""


class Storage:
    """SQLite-backed state store."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self._migrate()

    def _migrate(self) -> None:
        with self.conn:
            self.conn.executescript(_SCHEMA)
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(SCHEMA_VERSION),),
            )

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- locking -----------------------------------------------------------

    @contextmanager
    def lock(self, name: str = "scan", ttl_seconds: int = 3600) -> Iterator[str]:
        """Lease-based lock; raises :class:`LockBusy` if one is held."""
        owner = f"{socket.gethostname()}:{os.getpid()}:{int(time.time())}"
        now = time.time()
        with self.conn:
            row = self.conn.execute(
                "SELECT owner, expires_at FROM run_lock WHERE name = ?", (name,)
            ).fetchone()
            if row and row["expires_at"] > now:
                raise LockBusy(
                    f"lock {name!r} held by {row['owner']} for another "
                    f"{int(row['expires_at'] - now)}s"
                )
            self.conn.execute(
                "INSERT INTO run_lock(name, owner, expires_at) VALUES (?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET owner = excluded.owner, "
                "expires_at = excluded.expires_at",
                (name, owner, now + ttl_seconds),
            )
        try:
            yield owner
        finally:
            with self.conn:
                self.conn.execute(
                    "DELETE FROM run_lock WHERE name = ? AND owner = ?", (name, owner)
                )

    # -- repositories and feeds -------------------------------------------

    def get_repo_state(self, repo: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM repo_state WHERE repo = ?", (repo,)
        ).fetchone()

    def set_repo_state(self, repo: str, branch: str, head: str, etag: str = "") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO repo_state(repo, default_branch, head_sha, etag, checked_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(repo) DO UPDATE SET "
                "default_branch = excluded.default_branch, head_sha = excluded.head_sha, "
                "etag = excluded.etag, checked_at = excluded.checked_at",
                (repo, branch, head, etag, utcnow_iso()),
            )

    def get_feed_state(self, source_id: str, feed_path: str) -> FeedState:
        row = self.conn.execute(
            "SELECT * FROM feed_state WHERE source_id = ? AND feed_path = ?",
            (source_id, feed_path),
        ).fetchone()
        if not row:
            return FeedState(source_id=source_id, feed_path=feed_path)
        return FeedState(
            source_id=row["source_id"],
            feed_path=row["feed_path"],
            repo=row["repo"],
            branch=row["branch"],
            last_commit=row["last_commit"],
            seeded=bool(row["seeded"]),
            record_count=row["record_count"],
            last_ok_at=row["last_ok_at"],
            last_error=row["last_error"],
            failures=row["failures"],
        )

    def all_feed_states(self) -> list[FeedState]:
        rows = self.conn.execute(
            "SELECT * FROM feed_state ORDER BY source_id, feed_path"
        ).fetchall()
        return [
            FeedState(
                source_id=r["source_id"],
                feed_path=r["feed_path"],
                repo=r["repo"],
                branch=r["branch"],
                last_commit=r["last_commit"],
                seeded=bool(r["seeded"]),
                record_count=r["record_count"],
                last_ok_at=r["last_ok_at"],
                last_error=r["last_error"],
                failures=r["failures"],
            )
            for r in rows
        ]

    def save_feed_state(self, state: FeedState) -> None:
        with self.conn:
            self._write_feed_state(state)

    def _write_feed_state(self, state: FeedState) -> None:
        self.conn.execute(
                """
                INSERT INTO feed_state(source_id, feed_path, repo, branch, last_commit,
                                       seeded, record_count, last_ok_at, last_error, failures)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id, feed_path) DO UPDATE SET
                    repo = excluded.repo,
                    branch = excluded.branch,
                    last_commit = excluded.last_commit,
                    seeded = excluded.seeded,
                    record_count = excluded.record_count,
                    last_ok_at = excluded.last_ok_at,
                    last_error = excluded.last_error,
                    failures = excluded.failures
                """,
                (
                    state.source_id,
                    state.feed_path,
                    state.repo,
                    state.branch,
                    state.last_commit,
                    1 if state.seeded else 0,
                    state.record_count,
                    state.last_ok_at,
                    state.last_error,
                    state.failures,
                ),
            )

    def record_feed_failure(self, source_id: str, feed_path: str, error: str) -> None:
        state = self.get_feed_state(source_id, feed_path)
        state.last_error = error[:500]
        state.failures += 1
        self.save_feed_state(state)

    # -- feed snapshots ----------------------------------------------------

    def feed_fingerprints(self, source_id: str, feed_path: str) -> set[str]:
        rows = self.conn.execute(
            "SELECT fingerprint FROM feed_record WHERE source_id = ? AND feed_path = ?",
            (source_id, feed_path),
        ).fetchall()
        return {r["fingerprint"] for r in rows}

    def replace_feed_snapshot(
        self,
        source_id: str,
        feed_path: str,
        fingerprints: Iterable[tuple[str, str]],
    ) -> None:
        """Atomically replace a feed's record snapshot (fingerprint, job_id)."""
        rows = [(source_id, feed_path, fp, job_id) for fp, job_id in fingerprints]
        with self.conn:
            self.conn.execute(
                "DELETE FROM feed_record WHERE source_id = ? AND feed_path = ?",
                (source_id, feed_path),
            )
            self.conn.executemany(
                "INSERT OR REPLACE INTO feed_record(source_id, feed_path, fingerprint, job_id) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )

    def commit_feed(
        self,
        state: FeedState,
        fingerprints: Iterable[tuple[str, str]],
    ) -> None:
        """Advance a feed's snapshot and checkpoint in one transaction.

        Either both land or neither does, so an interrupted run always
        re-examines the same commit range and re-finds its candidates.
        """
        rows = [
            (state.source_id, state.feed_path, fp, job_id) for fp, job_id in fingerprints
        ]
        with self.conn:
            self.conn.execute(
                "DELETE FROM feed_record WHERE source_id = ? AND feed_path = ?",
                (state.source_id, state.feed_path),
            )
            self.conn.executemany(
                "INSERT OR REPLACE INTO feed_record(source_id, feed_path, fingerprint, job_id) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )
            self._write_feed_state(state)

    # -- jobs --------------------------------------------------------------

    def get_job(self, job_id: str) -> Job | None:
        row = self.conn.execute(
            "SELECT payload FROM job WHERE job_id = ?", (job_id,)
        ).fetchone()
        return Job.from_dict(json.loads(row["payload"])) if row else None

    def find_job_by_key(self, key: str) -> Job | None:
        row = self.conn.execute(
            "SELECT job_id FROM job_key WHERE key = ?", (key,)
        ).fetchone()
        return self.get_job(row["job_id"]) if row else None

    def save_job(self, job: Job, keys: Sequence[str] = ()) -> None:
        if not job.alert_sent_at:
            # Never lose delivery history by saving a freshly parsed copy.
            row = self.conn.execute(
                "SELECT alert_sent_at FROM job WHERE job_id = ?", (job.job_id,)
            ).fetchone()
            if row and row["alert_sent_at"]:
                job.alert_sent_at = row["alert_sent_at"]
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO job(job_id, company_key, company, title, term, category,
                                country, status, priority, first_seen_at, last_seen_at,
                                alert_sent_at, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    company_key = excluded.company_key,
                    company = excluded.company,
                    title = excluded.title,
                    term = excluded.term,
                    category = excluded.category,
                    country = excluded.country,
                    status = excluded.status,
                    priority = excluded.priority,
                    last_seen_at = excluded.last_seen_at,
                    alert_sent_at = excluded.alert_sent_at,
                    payload = excluded.payload
                """,
                (
                    job.job_id,
                    job.normalized_company,
                    job.company,
                    job.title,
                    job.term.value,
                    job.category,
                    job.country,
                    job.status.value,
                    1 if job.priority else 0,
                    job.first_seen_at,
                    job.last_seen_at,
                    job.alert_sent_at,
                    job.to_json(),
                ),
            )
            for key in keys:
                if key:
                    self.conn.execute(
                        "INSERT INTO job_key(key, job_id) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET job_id = excluded.job_id",
                        (key, job.job_id),
                    )

    def iter_jobs(self, only_active: bool = False) -> Iterator[Job]:
        sql = "SELECT payload FROM job"
        if only_active:
            sql += " WHERE status = 'active'"
        for row in self.conn.execute(sql):
            yield Job.from_dict(json.loads(row["payload"]))

    def job_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM job").fetchone()[0])

    def counts_by_term(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT term, COUNT(*) AS n FROM job WHERE status = 'active' GROUP BY term"
        ).fetchall()
        return {r["term"]: r["n"] for r in rows}

    # -- url aliases -------------------------------------------------------

    def get_alias(self, alias_url: str) -> str:
        row = self.conn.execute(
            "SELECT canonical_url FROM url_alias WHERE alias_url = ?", (alias_url,)
        ).fetchone()
        return row["canonical_url"] if row else ""

    def set_alias(self, alias_url: str, canonical_url: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO url_alias(alias_url, canonical_url, resolved_at) "
                "VALUES (?, ?, ?) ON CONFLICT(alias_url) DO UPDATE SET "
                "canonical_url = excluded.canonical_url, resolved_at = excluded.resolved_at",
                (alias_url, canonical_url, utcnow_iso()),
            )

    # -- verification cache ------------------------------------------------

    def get_verification(self, key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM verification_cache WHERE key = ?", (key,)
        ).fetchone()
        if not row:
            return None
        return {
            "status": row["status"],
            "eligibility": row["eligibility"],
            "reason": row["reason"],
            "checked_at": row["checked_at"],
            "payload": json.loads(row["payload"] or "{}"),
        }

    def set_verification(
        self,
        key: str,
        status: str,
        eligibility: str,
        reason: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO verification_cache(key, status, eligibility, reason, "
                "checked_at, payload) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET status = excluded.status, "
                "eligibility = excluded.eligibility, reason = excluded.reason, "
                "checked_at = excluded.checked_at, payload = excluded.payload",
                (
                    key,
                    status,
                    eligibility,
                    reason[:500],
                    utcnow_iso(),
                    json.dumps(payload or {}, separators=(",", ":")),
                ),
            )

    # -- alerts and outbox -------------------------------------------------

    def alert_sent(self, job_id: str) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM alert WHERE job_id = ?", (job_id,)
            ).fetchone()
            is not None
        )

    def record_alert(self, job_id: str, channel: str, message_id: str = "") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO alert(job_id, sent_at, channel, message_id) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(job_id) DO UPDATE SET "
                "sent_at = excluded.sent_at, channel = excluded.channel, "
                "message_id = excluded.message_id",
                (job_id, utcnow_iso(), channel, message_id),
            )

    def enqueue_alert(self, job_id: str, payload: dict[str, Any], channel: str = "telegram") -> bool:
        """Queue a notification. Returns False when it is already queued/sent."""
        if self.alert_sent(job_id):
            return False
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO outbox(job_id, channel, payload, state, created_at, updated_at) "
                "VALUES (?, ?, ?, 'pending', ?, ?) "
                "ON CONFLICT(job_id, channel) DO NOTHING",
                (
                    job_id,
                    channel,
                    json.dumps(payload, separators=(",", ":")),
                    utcnow_iso(),
                    utcnow_iso(),
                ),
            )
            return cursor.rowcount > 0

    def pending_alerts(self, limit: int = 50) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM outbox WHERE state = 'pending' ORDER BY id LIMIT ?",
            (int(limit),),
        ).fetchall()

    def mark_alert_delivered(self, outbox_id: int, job_id: str, message_id: str = "") -> None:
        """Record delivery, then retire the outbox row — in one transaction."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO alert(job_id, sent_at, channel, message_id) "
                "SELECT job_id, ?, channel, ? FROM outbox WHERE id = ? "
                "ON CONFLICT(job_id) DO UPDATE SET sent_at = excluded.sent_at",
                (utcnow_iso(), message_id, outbox_id),
            )
            self.conn.execute(
                "UPDATE outbox SET state = 'delivered', updated_at = ? WHERE id = ?",
                (utcnow_iso(), outbox_id),
            )
            sent_at = utcnow_iso()
            # The payload is the source of truth for reads, so it is updated
            # with the column; otherwise the next save would resurrect a job
            # that looks un-alerted.
            self.conn.execute(
                "UPDATE job SET alert_sent_at = ?, "
                "payload = json_set(payload, '$.alert_sent_at', ?) WHERE job_id = ?",
                (sent_at, sent_at, job_id),
            )

    def mark_alert_failed(self, outbox_id: int, error: str, give_up: bool = False) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE outbox SET attempts = attempts + 1, last_error = ?, "
                "state = ?, updated_at = ? WHERE id = ?",
                (error[:500], "failed" if give_up else "pending", utcnow_iso(), outbox_id),
            )

    def outbox_counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT state, COUNT(*) AS n FROM outbox GROUP BY state"
        ).fetchall()
        return {r["state"]: r["n"] for r in rows}

    # -- pending review ----------------------------------------------------

    def add_pending_review(self, job_id: str, reason: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO pending_review(job_id, reason, created_at, attempts) "
                "VALUES (?, ?, ?, 0) ON CONFLICT(job_id) DO UPDATE SET "
                "reason = excluded.reason, attempts = pending_review.attempts + 1",
                (job_id, reason[:300], utcnow_iso()),
            )

    def pending_reviews(self, limit: int = 100) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM pending_review ORDER BY created_at LIMIT ?", (int(limit),)
        ).fetchall()

    def clear_pending_review(self, job_id: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM pending_review WHERE job_id = ?", (job_id,))

    # -- scans -------------------------------------------------------------

    def record_scan(self, metrics: dict[str, Any], ok: bool, dry_run: bool) -> int:
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO scan(started_at, finished_at, ok, dry_run, metrics) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    metrics.get("started_at", utcnow_iso()),
                    metrics.get("finished_at", utcnow_iso()),
                    1 if ok else 0,
                    1 if dry_run else 0,
                    json.dumps(metrics, separators=(",", ":")),
                ),
            )
            return int(cursor.lastrowid or 0)

    def recent_scans(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM scan ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        out = []
        for row in rows:
            entry = dict(row)
            entry["metrics"] = json.loads(row["metrics"] or "{}")
            out.append(entry)
        return out

    def last_successful_scan(self, live_only: bool = False) -> dict[str, Any] | None:
        sql = "SELECT * FROM scan WHERE ok = 1"
        if live_only:
            sql += " AND dry_run = 0"
        sql += " ORDER BY id DESC LIMIT 1"
        row = self.conn.execute(sql).fetchone()
        if not row:
            return None
        entry = dict(row)
        entry["metrics"] = json.loads(row["metrics"] or "{}")
        return entry

    def trim_scans(self, keep: int = 500) -> int:
        with self.conn:
            cursor = self.conn.execute(
                "DELETE FROM scan WHERE id NOT IN "
                "(SELECT id FROM scan ORDER BY id DESC LIMIT ?)",
                (int(keep),),
            )
            return cursor.rowcount or 0

    # -- reporting ---------------------------------------------------------

    def schema_version(self) -> int:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        return int(row["value"]) if row else 0

    def stats(self) -> dict[str, Any]:
        def scalar(sql: str, *params: Any) -> int:
            return int(self.conn.execute(sql, params).fetchone()[0] or 0)

        terms = self.counts_by_term()
        return {
            "jobs": scalar("SELECT COUNT(*) FROM job"),
            "active_jobs": scalar("SELECT COUNT(*) FROM job WHERE status = 'active'"),
            "fall_2027": terms.get(Term.FALL_2027.value, 0),
            "summer_2027": terms.get(Term.SUMMER_2027.value, 0),
            "unknown_term": terms.get(Term.UNKNOWN.value, 0),
            "priority_jobs": scalar(
                "SELECT COUNT(*) FROM job WHERE priority = 1 AND status = 'active'"
            ),
            "feeds_tracked": scalar("SELECT COUNT(*) FROM feed_state"),
            "feed_records": scalar("SELECT COUNT(*) FROM feed_record"),
            "alerts_sent": scalar("SELECT COUNT(*) FROM alert"),
            "outbox": self.outbox_counts(),
            "pending_review": scalar("SELECT COUNT(*) FROM pending_review"),
            "url_aliases": scalar("SELECT COUNT(*) FROM url_alias"),
            "scans": scalar("SELECT COUNT(*) FROM scan"),
            "database": str(self.db_path),
        }

    def recent_jobs(self, hours: int = 24) -> int:
        from datetime import datetime, timedelta, timezone

        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        return int(
            self.conn.execute(
                "SELECT COUNT(*) FROM job WHERE first_seen_at >= ?", (cutoff,)
            ).fetchone()[0]
            or 0
        )


def open_storage(path: str | Path) -> Storage:
    return Storage(path)


__all__ = ["FeedState", "JobStatus", "LockBusy", "Storage", "open_storage", "SCHEMA_VERSION"]
