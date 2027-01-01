"""SimplifyJobs / Summer2027-Internships (and its off-season list).

README files are HTML role tables inside Markdown; ``listings.json`` is the
authoritative structured feed used for enrichment (terms, sponsorship, degree
requirements, posting timestamps).
"""

from __future__ import annotations

from typing import Any

from ..config import FeedConfig
from ..models import RawRecord
from ..normalization import canonicalize_url, clean_text, normalize_company, normalize_title
from .base import Adapter, ParseResult, cell_is_closed, iter_rows, load_json


def enrichment_keys(company: str, title: str, url: str) -> list[str]:
    """Keys used to join a README row to a structured record."""
    keys = []
    canonical = canonicalize_url(url)
    if canonical:
        keys.append(f"url:{canonical.lower()}")
    company_key, title_key = normalize_company(company), normalize_title(title)
    if company_key and title_key:
        keys.append(f"ct:{company_key}|{title_key}")
    return keys


class SimplifyAdapter(Adapter):
    key = "simplify"

    def parse(self, feed: FeedConfig, text: str) -> ParseResult:
        result = ParseResult()
        previous_company = ""
        for row in iter_rows(text):
            company_cell = row.raw("Company") or row.at(0)
            role_cell = row.raw("Role") or row.at(1)
            location_cell = row.raw("Location") or row.at(2)
            application_cell = row.raw("Application", "Apply") or row.at(3)
            age_cell = row.raw("Age") or row.at(4)

            from .base import cell_text

            company = self.resolve_company(cell_text(company_cell), previous_company)
            if company:
                previous_company = company
            title = cell_text(role_cell)
            if not company or not title or title.lower() in {"role", "position"}:
                continue
            url = self._apply_url(application_cell, role_cell)
            record = self.record(
                feed,
                company=company,
                title=title,
                apply_url=url,
                locations=cell_text(location_cell),
                section=row.section,
                closed=cell_is_closed(application_cell, role_cell),
                posted_text=clean_text(cell_text(age_cell)),
                term_text=self._term_text(feed, row.section, title),
                extra={"line": row.line},
            )
            result.records.append(record)
        return result

    def _apply_url(self, *cells: str) -> str:
        from .base import cell_link

        for cell in cells:
            url = cell_link(cell)
            if url:
                return url
        return ""

    def _term_text(self, feed: FeedConfig, section: str, title: str) -> str:
        parts = [title, section]
        cycle = feed.cycle_hint if feed.cycle_hint is not None else self.source.cycle_hint
        if cycle:
            parts.append(cycle)
        return " | ".join(p for p in parts if p)

    # -- enrichment --------------------------------------------------------

    def enrich(self, feed: FeedConfig, text: str) -> dict[str, dict[str, Any]]:
        data = load_json(text, feed.path)
        records = data.get("listings") if isinstance(data, dict) else data
        if not isinstance(records, list):
            return {}
        index: dict[str, dict[str, Any]] = {}
        for raw in records:
            if not isinstance(raw, dict):
                continue
            company = clean_text(raw.get("company_name") or raw.get("company"))
            title = clean_text(raw.get("title"))
            url = clean_text(raw.get("url"))
            payload = {
                "source_record_id": clean_text(raw.get("id")),
                "terms": raw.get("terms") or ([raw["season"]] if raw.get("season") else []),
                "active": bool(raw.get("active", True)) and bool(raw.get("is_visible", True)),
                "sponsorship": clean_text(raw.get("sponsorship")),
                "degrees": raw.get("degrees") or [],
                "date_posted": raw.get("date_posted"),
                "date_updated": raw.get("date_updated"),
                "locations": raw.get("locations") or [],
                "url": url,
                "company": company,
                "title": title,
            }
            for key in enrichment_keys(company, title, url):
                index.setdefault(key, payload)
        return index


def apply_enrichment(record: RawRecord, index: dict[str, dict[str, Any]]) -> bool:
    """Merge structured metadata onto a README-derived record, in place."""
    if not index:
        return False
    for key in enrichment_keys(record.company, record.title, record.apply_url):
        payload = index.get(key)
        if not payload:
            continue
        record.source_record_id = record.source_record_id or payload.get("source_record_id", "")
        terms = [clean_text(t) for t in payload.get("terms") or [] if clean_text(t)]
        if terms:
            record.extra["structured_terms"] = terms
        if payload.get("degrees"):
            record.degree_text = ", ".join(str(d) for d in payload["degrees"])
        if payload.get("sponsorship"):
            record.extra["sponsorship"] = payload["sponsorship"]
        if payload.get("date_posted"):
            record.posted_at = str(payload["date_posted"])
        if not payload.get("active", True):
            record.closed = True
        if payload.get("locations") and not record.locations:
            record.locations = [clean_text(loc) for loc in payload["locations"]]
        if payload.get("url") and not record.apply_url:
            record.apply_url = payload["url"]
        return True
    return False
