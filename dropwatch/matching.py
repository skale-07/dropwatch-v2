"""Filter newly-seen listings against the employer watchlist and rules."""

from __future__ import annotations

import re
from typing import Iterable

from .config import FilterConfig
from .models import Listing, Match, normalize_company, normalize_text


class Watchlist:
    """Employer watchlist with exact, alias and regex matching.

    Entries are matched on a normalized company name (case, punctuation and
    corporate suffixes removed), so ``Stripe``, ``stripe`` and ``Stripe, Inc.``
    are one employer. An entry ending in ``*`` is a prefix match; an entry
    written as ``/regex/`` (or listed under ``employer_patterns``) is a regex.
    """

    def __init__(
        self,
        employers: Iterable[str] = (),
        patterns: Iterable[str] = (),
        match_all: bool = False,
    ):
        self.match_all = match_all
        self.exact: dict[str, str] = {}
        self.prefixes: list[tuple[str, str]] = []
        self.patterns: list[tuple[re.Pattern[str], str]] = []
        for entry in employers:
            raw = normalize_text(entry)
            if not raw:
                continue
            if raw.startswith("/") and raw.endswith("/") and len(raw) > 2:
                self._add_pattern(raw[1:-1], raw)
                continue
            if raw.endswith("*"):
                key = normalize_company(raw[:-1])
                if key:
                    self.prefixes.append((key, raw))
                continue
            key = normalize_company(raw)
            if key:
                self.exact[key] = raw
        for entry in patterns:
            raw = normalize_text(entry)
            if raw:
                self._add_pattern(raw, raw)

    def _add_pattern(self, pattern: str, label: str) -> None:
        try:
            self.patterns.append((re.compile(pattern, re.IGNORECASE), label))
        except re.error as exc:
            raise ValueError(f"invalid employer pattern {pattern!r}: {exc}") from exc

    def __len__(self) -> int:
        return len(self.exact) + len(self.prefixes) + len(self.patterns)

    @property
    def is_empty(self) -> bool:
        return len(self) == 0

    def lookup(self, company: str) -> str | None:
        """Return the watchlist entry that matched, or None."""
        key = normalize_company(company)
        if self.match_all:
            return "*"
        if not key:
            return None
        if key in self.exact:
            return self.exact[key]
        for prefix, label in self.prefixes:
            if key.startswith(prefix):
                return label
        raw = normalize_text(company)
        for pattern, label in self.patterns:
            if pattern.search(raw) or pattern.search(key):
                return label
        return None


def _contains_any(haystack: str, needles: Iterable[str]) -> str | None:
    lowered = haystack.lower()
    for needle in needles:
        candidate = needle.strip().lower()
        if candidate and candidate in lowered:
            return needle
    return None


class ListingFilter:
    """Applies the configured watchlist and listing rules."""

    def __init__(self, filters: FilterConfig):
        self.filters = filters
        self.watchlist = Watchlist(
            employers=filters.employers,
            patterns=filters.employer_patterns,
            match_all=filters.match_all_employers,
        )
        if self.watchlist.is_empty and not filters.match_all_employers:
            raise ValueError(
                "filters.employers is empty: set at least one employer, or set "
                "filters.match_all_employers: true to watch every company."
            )

    def evaluate(self, listing: Listing) -> Match | None:
        """Return a Match when the listing passes every configured rule."""
        f = self.filters
        reasons: list[str] = []

        if f.require_active and not listing.active:
            return None

        entry = self.watchlist.lookup(listing.company)
        if entry is None:
            return None
        reasons.append(
            "all employers watched" if entry == "*" else f"employer watchlist: {entry}"
        )

        title = listing.title
        if f.title_exclude and _contains_any(title, f.title_exclude):
            return None
        if f.title_keywords:
            hit = _contains_any(title, f.title_keywords)
            if not hit:
                return None
            reasons.append(f"title keyword: {hit}")

        if f.categories:
            if not _contains_any(listing.category, f.categories):
                return None
            reasons.append(f"category: {listing.category}")

        if f.terms:
            joined = " | ".join(listing.terms)
            hit = _contains_any(joined, f.terms)
            if not hit:
                return None
            reasons.append(f"term: {hit}")

        if f.location_keywords:
            joined = " | ".join(listing.locations) or "Unspecified"
            hit = _contains_any(joined, f.location_keywords)
            if not hit:
                return None
            reasons.append(f"location: {hit}")

        if f.require_sponsorship and "does not offer sponsorship" in (
            listing.sponsorship or ""
        ).lower():
            return None

        return Match(listing=listing, reasons=reasons, watchlist_entry=entry)

    def apply(self, listings: Iterable[Listing]) -> list[Match]:
        matches = []
        for listing in listings:
            match = self.evaluate(listing)
            if match is not None:
                matches.append(match)
        return matches
