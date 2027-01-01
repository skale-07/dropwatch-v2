"""Publish the normalized dataset the dashboard reads.

The browser never fetches or parses GitHub feeds (spec §14): the scheduled
runner is the authoritative collector and writes one compact JSON document.
"""

from __future__ import annotations

import gzip
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Settings
from .models import Job, JobStatus, Term, utcnow_iso
from .storage import Storage

DATASET_VERSION = 1


def _recent(job: Job, hours: int) -> bool:
    if not job.first_seen_at:
        return False
    try:
        seen = datetime.fromisoformat(job.first_seen_at)
    except ValueError:
        return False
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - seen <= timedelta(hours=hours)


def job_row(job: Job) -> dict[str, Any]:
    """The subset of a job the dashboard needs, with short keys."""
    return {
        "id": job.job_id,
        "company": job.company,
        "company_key": job.normalized_company,
        "title": job.title,
        "category": job.category,
        "locations": job.locations,
        "country": job.country,
        "term": job.term.value,
        "term_label": job.term.label,
        "term_evidence": job.term_evidence.value,
        "url": job.canonical_apply_url or job.apply_url,
        "sources": job.source_repositories,
        "source_count": len(job.source_repositories),
        "posted": job.employer_posted_at,
        "first_seen": job.first_seen_at,
        "last_seen": job.last_seen_at,
        "status": job.status.value,
        "eligibility": job.eligibility.value,
        "eligibility_reason": job.eligibility_reason,
        "verification": job.verification_status.value,
        "degrees": job.degree_eligibility,
        "priority": job.priority,
        "alerted": bool(job.alert_sent_at),
    }


@dataclass
class Dataset:
    path: Path
    jobs: int
    bytes_written: int


def build_dataset(settings: Settings, storage: Storage) -> dict[str, Any]:
    jobs = list(storage.iter_jobs())
    rows = [job_row(job) for job in jobs]
    rows.sort(
        key=lambda row: (
            0 if row["status"] == "active" else 1,
            {"fall_2027": 0, "summer_2027": 1}.get(row["term"], 2),
            row["first_seen"] or "",
        ),
        reverse=False,
    )
    rows.sort(key=lambda row: row["first_seen"] or "", reverse=True)

    active = [j for j in jobs if j.status is JobStatus.ACTIVE]
    last_scan = storage.last_successful_scan(live_only=True) or storage.last_successful_scan()
    feeds = [
        {
            "source": state.source_id,
            "path": state.feed_path,
            "repo": state.repo,
            "branch": state.branch,
            "commit": state.last_commit[:10],
            "records": state.record_count,
            "last_ok": state.last_ok_at,
            "error": state.last_error,
            "failures": state.failures,
            "healthy": not state.last_error,
        }
        for state in storage.all_feed_states()
    ]
    repositories = sorted({f["repo"] for f in feeds if f["repo"]})

    summary = {
        "total_active": len(active),
        "fall_2027": sum(1 for j in active if j.term is Term.FALL_2027),
        "summer_2027": sum(1 for j in active if j.term is Term.SUMMER_2027),
        "unknown_term": sum(1 for j in active if j.term is Term.UNKNOWN),
        "priority": sum(1 for j in active if j.priority),
        "new_24h": sum(1 for j in active if _recent(j, 24)),
        "new_7d": sum(1 for j in active if _recent(j, 24 * 7)),
        "alerts_sent": storage.stats()["alerts_sent"],
        "repositories": len(repositories),
        "feeds": len(feeds),
        "feeds_healthy": sum(1 for f in feeds if f["healthy"]),
        "last_scan_at": (last_scan or {}).get("finished_at", ""),
        "last_scan_ok": bool((last_scan or {}).get("ok", 0)),
        "scan_interval_minutes": settings.scan_interval_minutes,
    }
    return {
        "version": DATASET_VERSION,
        "generated_at": utcnow_iso(),
        "summary": summary,
        "feeds": feeds,
        "priority_companies": sorted(set(settings.companies.priority.values())),
        "jobs": rows,
    }


def write_dataset(
    settings: Settings, storage: Storage, directory: Path | None = None, gzip_copy: bool = True
) -> Dataset:
    """Write ``jobs.json`` (and a gzipped copy) for the dashboard."""
    target_dir = Path(directory or settings.data_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    dataset = build_dataset(settings, storage)
    payload = json.dumps(dataset, separators=(",", ":"))
    path = target_dir / "jobs.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(path)
    if gzip_copy:
        with gzip.open(target_dir / "jobs.json.gz", "wb", compresslevel=6) as handle:
            handle.write(payload.encode("utf-8"))
    return Dataset(path=path, jobs=len(dataset["jobs"]), bytes_written=len(payload))
