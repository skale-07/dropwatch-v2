"""ApplyGuy / 2027-Internships.

``data/internships.json`` is the machine-readable feed. ``listingUrl`` is the
direct employer link and takes precedence over ApplyGuy's own ``url``
redirect. The README is parsed only when the JSON feed is unavailable.
"""

from __future__ import annotations

from ..config import FeedConfig
from ..normalization import clean_text
from .base import Adapter, ParseResult, cell_is_closed, cell_link, iter_rows, load_json

_UNSPECIFIED = {"", "not specified", "n/a", "none", "unknown"}


class ApplyGuyAdapter(Adapter):
    key = "applyguy"

    def parse(self, feed: FeedConfig, text: str) -> ParseResult:
        if feed.kind == "json":
            return self._parse_json(feed, text)
        return self._parse_markdown(feed, text)

    def _parse_json(self, feed: FeedConfig, text: str) -> ParseResult:
        data = load_json(text, feed.path)
        jobs = data.get("jobs") if isinstance(data, dict) else data
        result = ParseResult()
        if not isinstance(jobs, list):
            result.warnings.append(f"{feed.path}: no 'jobs' array")
            return result
        for raw in jobs:
            if not isinstance(raw, dict):
                continue
            company = clean_text(raw.get("company"))
            title = clean_text(raw.get("title"))
            if not company or not title:
                continue
            direct = clean_text(raw.get("listingUrl"))
            indirect = clean_text(raw.get("url"))
            season = clean_text(raw.get("season"))
            location = clean_text(raw.get("location"))
            # ApplyGuy sometimes repeats the title in the location field.
            if location.lower() == title.lower():
                location = ""
            result.records.append(
                self.record(
                    feed,
                    company=company,
                    title=title,
                    apply_url=direct or indirect,
                    locations=location,
                    source_record_id=clean_text(raw.get("id")),
                    posted_at=clean_text(raw.get("posted")),
                    posted_text=clean_text(raw.get("age")),
                    category_hint=clean_text(raw.get("category")),
                    term_text=" | ".join(
                        p for p in (title, "" if season.lower() in _UNSPECIFIED else season) if p
                    ),
                    extra={
                        "structured_terms": []
                        if season.lower() in _UNSPECIFIED
                        else [season],
                        "indirect_url": indirect,
                    },
                )
            )
        return result

    def _parse_markdown(self, feed: FeedConfig, text: str) -> ParseResult:
        result = ParseResult()
        previous_company = ""
        for row in iter_rows(text):
            company = self.resolve_company(row.text("Company"), previous_company)
            if company:
                previous_company = company
            title = row.text("Role", "Position", "Title")
            if not company or not title:
                continue
            role_cell = row.raw("Role", "Position", "Title")
            apply_cell = row.raw("Apply", "Application", "Link")
            url = cell_link(apply_cell) or cell_link(role_cell)
            result.records.append(
                self.record(
                    feed,
                    company=company,
                    title=title,
                    apply_url=url,
                    locations=row.text("Location"),
                    section=row.section,
                    closed=cell_is_closed(apply_cell, role_cell),
                    posted_text=row.text("Posted", "Age", "Added"),
                    category_hint=row.text("Category") or row.section,
                    term_text=" | ".join(p for p in (title, row.text("Season"), row.section) if p),
                    extra={"line": row.line},
                )
            )
        return result
