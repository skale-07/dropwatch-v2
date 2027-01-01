"""Adapters for the four sources that use a plain header-mapped pipe table.

They differ only in which columns they carry and where the category or region
comes from, so they share one implementation with per-source column names.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..config import FeedConfig
from ..normalization import clean_text
from .base import Adapter, ParseResult, cell_is_closed, cell_link, iter_rows


@dataclass
class ColumnSpec:
    company: tuple[str, ...] = ("Company",)
    title: tuple[str, ...] = ("Role", "Position", "Title")
    location: tuple[str, ...] = ("Location",)
    apply: tuple[str, ...] = ("Apply", "Application", "Link")
    posted: tuple[str, ...] = ("Posted", "Date Posted", "Added", "Age")
    terms: tuple[str, ...] = ()
    category: tuple[str, ...] = ()
    extra_text: tuple[str, ...] = field(default=())


class PipeTableAdapter(Adapter):
    """Generic header-mapped pipe-table adapter."""

    columns = ColumnSpec()
    #: when the feed says so, the enclosing heading is the role category
    use_heading_category = True

    def parse(self, feed: FeedConfig, text: str) -> ParseResult:
        result = ParseResult()
        previous_company = ""
        columns = self.columns
        for row in iter_rows(text):
            headers = {h.strip().lower() for h in row.headers if h}
            if not headers or not ({"company", "role", "position", "title"} & headers):
                continue
            company_cell = row.raw(*columns.company)
            company = self.resolve_company(
                clean_text(row.text(*columns.company)), previous_company
            )
            if company:
                previous_company = company
            title_cell = row.raw(*columns.title)
            title = clean_text(row.text(*columns.title))
            if not company or not title:
                continue
            apply_cell = row.raw(*columns.apply)
            url = cell_link(apply_cell) or cell_link(title_cell) or cell_link(company_cell)
            category = row.text(*columns.category) if columns.category else ""
            if not category and self.use_heading_category and feed.category_from_heading:
                category = row.h3 or row.h2
            if feed.category:
                category = feed.category
            terms_text = row.text(*columns.terms) if columns.terms else ""
            extra_text = " ".join(
                row.text(name) for name in columns.extra_text if row.text(name)
            )
            locations = row.text(*columns.location)
            if feed.region and not locations:
                locations = feed.region
            result.records.append(
                self.record(
                    feed,
                    company=company,
                    title=title,
                    apply_url=url,
                    locations=locations,
                    section=row.section,
                    closed=cell_is_closed(apply_cell, title_cell),
                    posted_text=row.text(*columns.posted),
                    category_hint=category,
                    term_text=" | ".join(p for p in (title, terms_text, row.section) if p),
                    extra={
                        "line": row.line,
                        "region": feed.region,
                        "country_unknown": feed.country_unknown,
                        "structured_terms": [terms_text] if terms_text else [],
                        "detail": extra_text,
                    },
                )
            )
        return result


class DreamworkAdapter(PipeTableAdapter):
    """dreamworkhq / Open-Tech-Internships-2027 — category per ``###`` heading."""

    key = "dreamwork"
    columns = ColumnSpec(
        posted=("Added", "Posted"),
        extra_text=("Pay",),
    )


class HeadcountAdapter(PipeTableAdapter):
    """HeadcountLabs / internships — category per ``##`` heading."""

    key = "headcount"
    columns = ColumnSpec(
        apply=("Apply", "Application", "Details"),
        posted=("Posted", "Added"),
        extra_text=("Remote", "Pay"),
    )


class SuryaAdapter(PipeTableAdapter):
    """SuryaHarikrishnan / 2027-internship-tracker — explicit Terms column."""

    key = "surya"
    columns = ColumnSpec(
        apply=("Role", "Apply", "Application"),
        posted=("Date Posted", "Posted"),
        terms=("Terms",),
        extra_text=("Sources",),
    )
    use_heading_category = False


class StartupsAdapter(PipeTableAdapter):
    """Hendrikc4 / startup-internships-2027 — one file per region."""

    key = "startups"
    columns = ColumnSpec(
        posted=("Posted", "Added", "Last round"),
        extra_text=("Last round", "Investors", "Pay"),
    )
    use_heading_category = False
