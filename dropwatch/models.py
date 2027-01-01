"""Unified data model for dropwatch.

Two layers:

* :class:`RawRecord` -- whatever an adapter could read out of one source file
  row, before normalization. Adapters produce these and nothing else.
* :class:`Job` -- the normalized, deduplicated record the rest of the system
  works with, stored in SQLite and published to the dashboard.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Iterable


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def utcnow_iso() -> str:
    return utcnow().isoformat()


def iso(value: datetime | None) -> str:
    return value.replace(microsecond=0).isoformat() if value else ""


class Term(str, Enum):
    """Recruiting cycle a listing belongs to."""

    FALL_2027 = "fall_2027"
    SUMMER_2027 = "summer_2027"
    UNKNOWN = "unknown"
    OTHER = "other"  # a cycle we explicitly do not want (Fall 2026, Summer 2028…)

    @property
    def is_target(self) -> bool:
        return self in (Term.FALL_2027, Term.SUMMER_2027)

    @property
    def label(self) -> str:
        return {
            Term.FALL_2027: "Fall 2027",
            Term.SUMMER_2027: "Summer 2027",
            Term.UNKNOWN: "Unknown",
            Term.OTHER: "Other cycle",
        }[self]

    @property
    def rank(self) -> int:
        """Lower sorts first: Fall 2027 outranks Summer 2027."""
        return {
            Term.FALL_2027: 0,
            Term.SUMMER_2027: 1,
            Term.UNKNOWN: 2,
            Term.OTHER: 3,
        }[self]


class TermEvidence(str, Enum):
    """Where a term came from, most reliable first (see spec §3)."""

    EMPLOYER_DESCRIPTION = "employer_description"
    STRUCTURED_METADATA = "structured_metadata"
    TITLE = "title"
    SOURCE_SECTION = "source_section"
    SOURCE_CYCLE = "source_cycle"
    NONE = "none"

    @property
    def strength(self) -> int:
        order = {
            TermEvidence.EMPLOYER_DESCRIPTION: 1,
            TermEvidence.STRUCTURED_METADATA: 2,
            TermEvidence.TITLE: 3,
            TermEvidence.SOURCE_SECTION: 4,
            TermEvidence.SOURCE_CYCLE: 5,
            TermEvidence.NONE: 99,
        }
        return order[self]


class Eligibility(str, Enum):
    ELIGIBLE = "eligible"
    LIKELY_ELIGIBLE = "likely_eligible"
    UNKNOWN = "unknown"
    INELIGIBLE = "ineligible"


class VerificationStatus(str, Enum):
    UNVERIFIED = "unverified"
    VERIFIED_OPEN = "verified_open"
    VERIFIED_CLOSED = "verified_closed"
    UNREACHABLE = "unreachable"
    SKIPPED = "skipped"


class JobStatus(str, Enum):
    ACTIVE = "active"
    CLOSED = "closed"
    UNKNOWN = "unknown"


@dataclass
class RawRecord:
    """One listing as an adapter read it, before normalization."""

    source_id: str
    feed_path: str
    company: str
    title: str
    apply_url: str = ""
    locations: list[str] = field(default_factory=list)
    section: str = ""
    source_record_id: str = ""
    term_text: str = ""
    posted_text: str = ""
    posted_at: str = ""
    degree_text: str = ""
    category_hint: str = ""
    closed: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def fingerprint(self) -> str:
        """Stable identity of this row *within its feed*.

        Used for feed-snapshot diffing, so it must ignore the volatile parts
        of a row (age counters, ordering, tracking parameters).
        """
        basis = "|".join(
            [
                self.source_id,
                self.feed_path,
                self.company.strip().lower(),
                self.title.strip().lower(),
                (self.source_record_id or self.apply_url).strip().lower(),
            ]
        )
        return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:20]


@dataclass
class SourceRef:
    """Where a normalized job was seen."""

    source_id: str
    feed_path: str
    record_id: str = ""
    url: str = ""

    def key(self) -> str:
        return f"{self.source_id}:{self.feed_path}:{self.record_id or self.url}"


@dataclass
class Job:
    """The normalized job record (spec §9)."""

    job_id: str = ""
    employer_job_id: str = ""
    company: str = ""
    normalized_company: str = ""
    title: str = ""
    normalized_title: str = ""
    category: str = ""
    locations: list[str] = field(default_factory=list)
    country: str = ""
    term: Term = Term.UNKNOWN
    term_evidence: TermEvidence = TermEvidence.NONE
    apply_url: str = ""
    canonical_apply_url: str = ""
    source_urls: list[str] = field(default_factory=list)
    source_repositories: list[str] = field(default_factory=list)
    source_record_ids: list[str] = field(default_factory=list)
    employer_posted_at: str = ""
    first_seen_at: str = ""
    last_seen_at: str = ""
    last_verified_at: str = ""
    status: JobStatus = JobStatus.ACTIVE
    degree_eligibility: str = ""
    graduation_year_eligibility: str = ""
    verification_status: VerificationStatus = VerificationStatus.UNVERIFIED
    priority: bool = False
    alert_sent_at: str = ""
    # Supporting detail, not part of the required field list.
    ats: str = ""
    term_detail: str = ""
    eligibility: Eligibility = Eligibility.UNKNOWN
    eligibility_reason: str = ""
    classification_reason: str = ""
    notes: list[str] = field(default_factory=list)

    # -- identity ----------------------------------------------------------

    def compute_job_id(self) -> str:
        """Deterministic id from the strongest identity available."""
        if self.normalized_company and self.employer_job_id:
            basis = f"ats:{self.normalized_company}:{self.employer_job_id.lower()}"
        elif self.canonical_apply_url:
            basis = f"url:{self.canonical_apply_url}"
        else:
            basis = "fuzzy:" + "|".join(
                [
                    self.normalized_company,
                    self.normalized_title,
                    self.term.value,
                    ",".join(sorted(loc.lower() for loc in self.locations)),
                ]
            )
        return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:24]

    # -- presentation ------------------------------------------------------

    @property
    def location_text(self) -> str:
        if not self.locations:
            return "Unspecified"
        if len(self.locations) <= 3:
            return ", ".join(self.locations)
        return ", ".join(self.locations[:3]) + f" +{len(self.locations) - 3}"

    @property
    def is_alertable_term(self) -> bool:
        return self.term.is_target

    # -- serialization -----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("term", "term_evidence", "status", "verification_status", "eligibility"):
            value = getattr(self, key)
            data[key] = value.value if isinstance(value, Enum) else value
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"), sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Job":
        payload = dict(data)
        payload["term"] = Term(payload.get("term") or Term.UNKNOWN.value)
        payload["term_evidence"] = TermEvidence(
            payload.get("term_evidence") or TermEvidence.NONE.value
        )
        payload["status"] = JobStatus(payload.get("status") or JobStatus.ACTIVE.value)
        payload["verification_status"] = VerificationStatus(
            payload.get("verification_status") or VerificationStatus.UNVERIFIED.value
        )
        payload["eligibility"] = Eligibility(
            payload.get("eligibility") or Eligibility.UNKNOWN.value
        )
        known = {f for f in cls.__dataclass_fields__}  # noqa: SLF001
        return cls(**{k: v for k, v in payload.items() if k in known})


def merge_lists(*values: Iterable[str]) -> list[str]:
    """Union of string lists, order-preserving and de-duplicated."""
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        for item in value or []:
            key = item.strip()
            if key and key.lower() not in seen:
                seen.add(key.lower())
                out.append(key)
    return out


@dataclass
class ScanMetrics:
    """Per-run instrumentation (spec §15)."""

    started_at: str = field(default_factory=utcnow_iso)
    finished_at: str = ""
    requests_issued: int = 0
    bytes_downloaded: int = 0
    repos_skipped_unchanged: int = 0
    repos_checked: int = 0
    files_parsed: int = 0
    records_parsed: int = 0
    candidates_found: int = 0
    duplicates_excluded: int = 0
    employer_pages_checked: int = 0
    alerts_delivered: int = 0
    alerts_queued: int = 0
    feed_failures: int = 0
    duration_seconds: float = 0.0
    dry_run: bool = True
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
