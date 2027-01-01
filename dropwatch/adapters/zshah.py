"""zshah101 / Automated list of 2027 tech internships.

The file also carries a "Recently closed" changelog inside a ``<details>``
block, shaped like the listing table (Company | Role | Cycle | Closed | Why).
Those rows are roles the source dropped, not openings, and they carry no apply
link; ``is_removed_listing_table`` keeps them out.

Sections name the recruiting cycle: ``## Summer 2027``, ``## Fall 2026`` and
``## Recently posted — cycle not stated``. The section is authoritative term
evidence for the first two and deliberately produces *no* term evidence for
the third, so those listings are kept for review but never alerted on.
"""

from __future__ import annotations

import re

from ..config import FeedConfig
from ..normalization import clean_text
from .base import (
    Adapter,
    ParseResult,
    cell_is_closed,
    cell_link,
    is_removed_listing_table,
    iter_rows,
)

_CYCLE_SECTION = re.compile(
    r"^(summer|fall|autumn|spring|winter)\s+(20\d{2})", re.IGNORECASE
)
_NOT_STATED = "cycle not stated"


class ZshahAdapter(Adapter):
    key = "zshah"

    def parse(self, feed: FeedConfig, text: str) -> ParseResult:
        result = ParseResult()
        previous_company = ""
        for row in iter_rows(text):
            headers = {h.strip().lower() for h in row.headers if h}
            if "role" not in headers or "company" not in headers:
                continue  # the intro tables are prose, not listings
            if is_removed_listing_table(row):
                continue  # the "Recently closed" changelog, not openings
            section = clean_text(row.h2)
            company = self.resolve_company(row.text("Company"), previous_company)
            if company:
                previous_company = company
            title = row.text("Role")
            if not company or not title:
                continue
            apply_cell = row.raw("Apply", "Application")
            url = cell_link(apply_cell) or cell_link(row.raw("Role"))
            term_section = ""
            match = _CYCLE_SECTION.match(section)
            if match:
                term_section = f"{match.group(1)} {match.group(2)}"
            result.records.append(
                self.record(
                    feed,
                    company=company,
                    title=title,
                    apply_url=url,
                    locations=row.text("Location"),
                    section=section,
                    closed=cell_is_closed(apply_cell),
                    posted_text=row.text("Posted"),
                    term_text=" | ".join(p for p in (title, term_section) if p),
                    extra={
                        "line": row.line,
                        "skills": row.text("Skills"),
                        "cycle_not_stated": _NOT_STATED in section.lower(),
                    },
                )
            )
        return result

