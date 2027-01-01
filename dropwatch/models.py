"""Core value types shared across dropwatch modules."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Iterable

_WHITESPACE = re.compile(r"\s+")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_COMPANY_SUFFIXES = (
    "incorporated",
    "corporation",
    "limited",
    "holdings",
    "group",
    "labs",
    "inc",
    "llc",
    "ltd",
    "plc",
    "co",
    "corp",
    "the",
)


def normalize_text(value: str | None) -> str:
    """Collapse whitespace and strip, tolerating None."""
    if not value:
        return ""
    return _WHITESPACE.sub(" ", str(value)).strip()


def normalize_company(value: str | None) -> str:
    """Normalize an employer name for watchlist comparison.

    Lowercases, drops punctuation and common corporate suffixes so that
    ``Stripe, Inc.`` and ``stripe`` compare equal.
    """
    slug = _NON_ALNUM.sub(" ", normalize_text(value).lower()).strip()
    if not slug:
        return ""
    parts = [p for p in slug.split(" ") if p]
    while len(parts) > 1 and parts[-1] in _COMPANY_SUFFIXES:
        parts.pop()
    while len(parts) > 1 and parts[0] in _COMPANY_SUFFIXES:
        parts.pop(0)
    return " ".join(parts)


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [normalize_text(value)] if value.strip() else []
    if isinstance(value, Iterable):
        return [normalize_text(v) for v in value if normalize_text(v)]
    return [normalize_text(value)]


@dataclass(frozen=True)
class Listing:
    """A single internship posting observed in a source repository."""

    source: str
    company: str
    title: str
    url: str = ""
    locations: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()
    category: str = ""
    sponsorship: str = ""
    degrees: tuple[str, ...] = ()
    active: bool = True
    listing_id: str = ""
    date_posted: int | None = None
    commit: str = ""
    commit_time: int | None = None

    @property
    def company_key(self) -> str:
        return normalize_company(self.company)

    @property
    def fingerprint(self) -> str:
        """Stable identity used for cross-run deduplication.

        Prefers the upstream listing id (stable across README regeneration);
        falls back to a hash of the identifying fields so that README-only
        sources still dedupe correctly.
        """
        if self.listing_id:
            basis = f"{self.source}|id:{self.listing_id}"
        else:
            basis = "|".join(
                [
                    self.source,
                    self.company_key,
                    normalize_text(self.title).lower(),
                    self.url.strip().lower(),
                    ",".join(sorted(loc.lower() for loc in self.locations)),
                ]
            )
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]

    @property
    def location_text(self) -> str:
        return ", ".join(self.locations) if self.locations else "Unspecified"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "company": self.company,
            "title": self.title,
            "url": self.url,
            "locations": list(self.locations),
            "terms": list(self.terms),
            "category": self.category,
            "sponsorship": self.sponsorship,
            "degrees": list(self.degrees),
            "active": self.active,
            "listing_id": self.listing_id,
            "date_posted": self.date_posted,
            "commit": self.commit,
            "commit_time": self.commit_time,
            "fingerprint": self.fingerprint,
        }

    def with_commit(self, commit: str, commit_time: int | None = None) -> "Listing":
        """A copy attributed to the commit that introduced it."""
        return replace(self, commit=commit, commit_time=commit_time)

    @classmethod
    def from_mapping(cls, source: str, raw: dict[str, Any]) -> "Listing":
        """Build a Listing from an upstream ``listings.json`` record."""
        return cls(
            source=source,
            company=normalize_text(raw.get("company_name") or raw.get("company")),
            title=normalize_text(raw.get("title") or raw.get("role")),
            url=normalize_text(raw.get("url")),
            locations=tuple(_as_list(raw.get("locations") or raw.get("location"))),
            terms=tuple(_as_list(raw.get("terms"))),
            category=normalize_text(raw.get("category")),
            sponsorship=normalize_text(raw.get("sponsorship")),
            degrees=tuple(_as_list(raw.get("degrees"))),
            active=bool(raw.get("active", True)) and bool(raw.get("is_visible", True)),
            listing_id=normalize_text(raw.get("id")),
            date_posted=_as_int(raw.get("date_posted")),
        )


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass
class Match:
    """A listing that passed the filters, with the reason it was kept."""

    listing: Listing
    reasons: list[str] = field(default_factory=list)
    watchlist_entry: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = self.listing.to_dict()
        data["match_reasons"] = list(self.reasons)
        data["watchlist_entry"] = self.watchlist_entry
        return data


@dataclass
class SourceResult:
    """Per-source outcome of one scan."""

    source: str
    from_commit: str = ""
    to_commit: str = ""
    commits_examined: int = 0
    listings_seen: int = 0
    new_listings: int = 0
    matches: list[Match] = field(default_factory=list)
    error: str = ""
    skipped: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "from_commit": self.from_commit,
            "to_commit": self.to_commit,
            "commits_examined": self.commits_examined,
            "listings_seen": self.listings_seen,
            "new_listings": self.new_listings,
            "matches": [m.to_dict() for m in self.matches],
            "error": self.error,
            "skipped": self.skipped,
        }


@dataclass
class ScanReport:
    """Whole-run outcome, persisted to scan history and rendered to the CLI."""

    started_at: str
    finished_at: str = ""
    dry_run: bool = True
    sources: list[SourceResult] = field(default_factory=list)
    notified: int = 0
    suppressed_duplicates: int = 0
    notification_errors: list[str] = field(default_factory=list)

    @property
    def matches(self) -> list[Match]:
        out: list[Match] = []
        for result in self.sources:
            out.extend(result.matches)
        return out

    @property
    def ok(self) -> bool:
        return not any(s.error for s in self.sources) and not self.notification_errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "dry_run": self.dry_run,
            "sources": [s.to_dict() for s in self.sources],
            "notified": self.notified,
            "suppressed_duplicates": self.suppressed_duplicates,
            "notification_errors": list(self.notification_errors),
            "ok": self.ok,
        }


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
