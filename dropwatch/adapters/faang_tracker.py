"""Emjumaev / FAANG-2027-Internships-Tracker.

One table per employer, with the employer in an ``## Heading`` above it. The
summary table at the top of the file links to those sections and must not be
mistaken for listings. Rows carry an explicit Degree column, which is the
strongest graduate-only signal any source gives us.
"""

from __future__ import annotations

from ..config import FeedConfig
from ..normalization import clean_text
from .base import Adapter, ParseResult, cell_is_closed, cell_link, cell_text, iter_rows

_SUMMARY_HEADERS = {"company", "open internships"}


class FaangTrackerAdapter(Adapter):
    key = "faang_tracker"

    def parse(self, feed: FeedConfig, text: str) -> ParseResult:
        result = ParseResult()
        for row in iter_rows(text):
            headers = {h.strip().lower() for h in row.headers if h}
            if headers & _SUMMARY_HEADERS and "role" not in headers:
                continue  # index table, not a listing table
            company = clean_text(row.h2 or row.h3)
            if not company or company.lower().startswith(("how ", "about", "contributing")):
                continue
            role_cell = row.raw("Role") or row.at(0)
            title = cell_text(role_cell)
            if not title:
                continue
            url = cell_link(role_cell)
            category = row.text("Category")
            degree = row.text("Degree")
            location = row.text("Location")
            posted = row.text("Posted", "First seen")
            result.records.append(
                self.record(
                    feed,
                    company=company,
                    title=title,
                    apply_url=url,
                    locations=location,
                    section=company,
                    closed=cell_is_closed(role_cell),
                    posted_text=posted,
                    degree_text="" if degree in {"—", "-", ""} else degree,
                    category_hint=category,
                    term_text=" | ".join(p for p in (title, category) if p),
                    extra={"line": row.line},
                )
            )
        return result
