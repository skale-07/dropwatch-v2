"""speedyapply / 2027-SWE-College-Jobs (USA internships README).

Pipe tables whose column set varies between sections (the FAANG+ table has a
Salary column, the others do not), so columns are resolved by header name.
The Posting cell is an image button wrapped in the application link.
"""

from __future__ import annotations

from ..config import FeedConfig
from .base import Adapter, ParseResult, cell_is_closed, cell_link, cell_text, iter_rows


class SpeedyApplyAdapter(Adapter):
    key = "speedyapply"

    def parse(self, feed: FeedConfig, text: str) -> ParseResult:
        result = ParseResult()
        previous_company = ""
        for row in iter_rows(text):
            company_cell = row.raw("Company") or row.at(0)
            title_cell = row.raw("Position", "Role") or row.at(1)
            location_cell = row.raw("Location") or row.at(2)
            posting_cell = row.raw("Posting", "Application", "Apply")
            age_cell = row.raw("Age")
            salary_cell = row.raw("Salary")

            company = self.resolve_company(cell_text(company_cell), previous_company)
            if company:
                previous_company = company
            title = cell_text(title_cell)
            if not company or not title:
                continue
            # The landing-page table at the top of the README lists counts,
            # not jobs; those rows have no application link.
            url = cell_link(posting_cell) or cell_link(title_cell)
            if not url:
                continue
            result.records.append(
                self.record(
                    feed,
                    company=company,
                    title=title,
                    apply_url=url,
                    locations=cell_text(location_cell),
                    section=row.section,
                    closed=cell_is_closed(posting_cell, title_cell),
                    posted_text=cell_text(age_cell),
                    term_text=" | ".join(p for p in (title, row.section) if p),
                    category_hint=row.section,
                    extra={
                        "line": row.line,
                        "salary": cell_text(salary_cell),
                    },
                )
            )
        return result
