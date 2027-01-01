"""vanshb03 / Summer2027-Internships.

Pipe tables whose application cell is an image button pointing at a
``go.vansh.nyc`` shortener; the structured ``listings.json`` carries the
season and the posting timestamps.
"""

from __future__ import annotations

from typing import Any

from ..config import FeedConfig
from ..normalization import clean_text
from .base import Adapter, ParseResult, cell_is_closed, cell_link, cell_text, iter_rows, load_json
from .simplify import enrichment_keys


class VanshAdapter(Adapter):
    key = "vansh"

    def parse(self, feed: FeedConfig, text: str) -> ParseResult:
        result = ParseResult()
        previous_company = ""
        for row in iter_rows(text):
            company_cell = row.raw("Company") or row.at(0)
            role_cell = row.raw("Role") or row.at(1)
            location_cell = row.raw("Location") or row.at(2)
            application_cell = row.raw("Application/Link", "Application", "Apply") or row.at(3)
            posted_cell = row.raw("Date Posted", "Age") or row.at(4)

            company = self.resolve_company(cell_text(company_cell), previous_company)
            if company:
                previous_company = company
            title = cell_text(role_cell)
            if not company or not title or title.lower() in {"role", "position"}:
                continue
            url = cell_link(application_cell) or cell_link(role_cell)
            cycle = feed.cycle_hint if feed.cycle_hint is not None else self.source.cycle_hint
            result.records.append(
                self.record(
                    feed,
                    company=company,
                    title=title,
                    apply_url=url,
                    locations=cell_text(location_cell),
                    section=row.section,
                    closed=cell_is_closed(application_cell, role_cell),
                    posted_text=cell_text(posted_cell),
                    term_text=" | ".join(p for p in (title, row.section, cycle) if p),
                    extra={"line": row.line, "short_url": url},
                )
            )
        return result

    def enrich(self, feed: FeedConfig, text: str) -> dict[str, dict[str, Any]]:
        data = load_json(text, feed.path)
        if not isinstance(data, list):
            return {}
        index: dict[str, dict[str, Any]] = {}
        for raw in data:
            if not isinstance(raw, dict):
                continue
            company = clean_text(raw.get("company_name"))
            title = clean_text(raw.get("title"))
            url = clean_text(raw.get("url"))
            season = clean_text(raw.get("season"))
            payload = {
                "source_record_id": clean_text(raw.get("id")),
                # vansh stores a bare season ("Summer", "Fall", "Winter"); the
                # repository's cycle supplies the year.
                "terms": [f"{season} {self._cycle_year()}"] if season else [],
                "active": bool(raw.get("active", True)) and bool(raw.get("is_visible", True)),
                "sponsorship": clean_text(raw.get("sponsorship")),
                "degrees": [],
                "date_posted": raw.get("date_posted"),
                "locations": raw.get("locations") or [],
                "url": url,
                "company": company,
                "title": title,
            }
            for key in enrichment_keys(company, title, url):
                index.setdefault(key, payload)
        return index

    def _cycle_year(self) -> str:
        digits = "".join(ch for ch in self.source.cycle_hint if ch.isdigit())
        return digits or "2027"
