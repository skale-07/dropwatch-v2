"""Adapter interface plus shared Markdown/HTML table parsing.

Every source adapter turns the bytes of one feed file into a list of
:class:`RawRecord`. Adapters never touch the network and never execute
anything they read: upstream repositories are untrusted data (spec §8).
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterator, Sequence

from ..config import FeedConfig, SourceConfig
from ..models import RawRecord
from ..normalization import clean_text, split_locations, strip_emoji

CONTINUATION_MARKERS = {"↳", "⤷", "->", "→", "↳:", "''", '"'}

_TAG = re.compile(r"<[^>]+>")
_MD_LINK = re.compile(r"\[([^\]]*)\]\(\s*([^)\s]+)[^)]*\)")
_HTML_LINK = re.compile(r"<a\b[^>]*href\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
_EMPHASIS = re.compile(r"(\*\*|__|`|\*(?=\S)|(?<=\S)\*)")
_BR = re.compile(r"<\s*br\s*/?\s*>", re.IGNORECASE)
_HTML_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_HTML_CELL = re.compile(r"<t([dh])\b[^>]*>(.*?)</t\1>", re.IGNORECASE | re.DOTALL)
_HTML_TABLE = re.compile(r"<table\b[^>]*>(.*?)</table>", re.IGNORECASE | re.DOTALL)
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*$")
_SUMMARY = re.compile(r"<summary[^>]*>(.*?)</summary>", re.IGNORECASE | re.DOTALL)
_CLOSED_MARKERS = ("🔒", "closed", "no longer accepting", "expired")


def cell_text(cell: str) -> str:
    """Visible text of a table cell: no tags, links flattened, no emphasis."""
    text = _BR.sub(", ", cell or "")
    text = _MD_LINK.sub(r"\1", text)
    text = _TAG.sub(" ", text)
    text = _EMPHASIS.sub("", text)
    return clean_text(html.unescape(text))


def cell_link(cell: str) -> str:
    """First href in a cell, whether HTML or Markdown."""
    match = _HTML_LINK.search(cell or "")
    if match:
        return html.unescape(match.group(1)).strip()
    match = _MD_LINK.search(cell or "")
    if match:
        return html.unescape(match.group(2)).strip()
    return ""


def cell_is_closed(*cells: str) -> bool:
    joined = " ".join(cells).lower()
    return any(marker in joined for marker in _CLOSED_MARKERS)


def is_continuation(value: str) -> bool:
    stripped = clean_text(value)
    return stripped in CONTINUATION_MARKERS or stripped in {"", "-", "—", "–"}


@dataclass
class TableRow:
    """One parsed row with its column mapping and section context."""

    cells: list[str]
    headers: list[str]
    h1: str = ""
    h2: str = ""
    h3: str = ""
    summary: str = ""
    line: int = 0

    def raw(self, *names: str) -> str:
        """Raw cell markup for the first matching header name."""
        for name in names:
            key = name.strip().lower()
            for index, header in enumerate(self.headers):
                if header.strip().lower() == key and index < len(self.cells):
                    return self.cells[index]
        return ""

    def text(self, *names: str) -> str:
        return cell_text(self.raw(*names))

    def link(self, *names: str) -> str:
        return cell_link(self.raw(*names))

    def at(self, index: int) -> str:
        return self.cells[index] if 0 <= index < len(self.cells) else ""

    @property
    def section(self) -> str:
        return self.h3 or self.h2 or self.h1


def _split_pipe_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    # Pipes inside HTML attributes are rare; a plain split is adequate and is
    # what every source format here uses.
    return [part.strip() for part in stripped.split("|")]


def _is_separator(cells: Sequence[str]) -> bool:
    if not cells:
        return False
    return all(re.fullmatch(r":?-{2,}:?", c.replace(" ", "")) for c in cells if c != "")


_REMOVED_SUMMARY = re.compile(
    r"recently closed|no longer|left the list|removed|archive[sd]?|closed roles",
    re.IGNORECASE,
)
_REMOVED_HEADERS = frozenset({"why", "closed", "removed", "reason"})


def is_removed_listing_table(row: TableRow) -> bool:
    """True when a row belongs to a table of listings that have *left* a feed.

    Several sources keep a changelog of roles they dropped, in a table shaped
    much like the listing table and often inside a ``<details>`` block. Those
    rows are not openings: announcing one would point at a job the source no
    longer carries, and the reason given ("out of scope") is the source's own
    filtering, not the employer closing the role. Neither justifies recording
    it as active or as closed, so adapters skip them.
    """
    if _REMOVED_SUMMARY.search(row.summary):
        return True
    headers = {h.strip().lower() for h in row.headers if h}
    return bool(headers & _REMOVED_HEADERS)


def iter_rows(text: str) -> Iterator[TableRow]:
    """Yield every data row of every table in a Markdown document.

    Handles pipe tables (header-mapped) and HTML ``<table>`` blocks, and keeps
    track of the enclosing Markdown headings so adapters can use section
    context for company names, categories or recruiting cycles.
    """
    lines = text.splitlines()
    h1 = h2 = h3 = ""
    summary = ""
    headers: list[str] = []
    in_pipe_table = False
    index = 0
    total = len(lines)

    while index < total:
        line = lines[index]
        stripped = line.strip()

        # <details><summary>…</summary> wraps tables that the enclosing
        # heading does not describe: an adapter needs the summary text to tell
        # a listing table from, say, a changelog of roles that were removed.
        found = _SUMMARY.search(stripped)
        if found:
            summary = cell_text(found.group(1))
            headers, in_pipe_table = [], False
            index += 1
            continue
        if "</details>" in stripped.lower():
            summary = ""
            headers, in_pipe_table = [], False
            index += 1
            continue

        heading = _HEADING.match(stripped)
        if heading:
            level = len(heading.group(1))
            title = cell_text(heading.group(2))
            summary = ""
            if level == 1:
                h1, h2, h3 = title, "", ""
            elif level == 2:
                h2, h3 = title, ""
            else:
                h3 = title
            headers, in_pipe_table = [], False
            index += 1
            continue

        if stripped.lower().startswith("<table"):
            block: list[str] = []
            while index < total and "</table>" not in lines[index].lower():
                block.append(lines[index])
                index += 1
            if index < total:
                block.append(lines[index])
                index += 1
            yield from _iter_html_rows("\n".join(block), h1, h2, h3, index, summary)
            headers, in_pipe_table = [], False
            continue

        if stripped.startswith("|") and stripped.count("|") >= 2:
            cells = _split_pipe_row(stripped)
            if _is_separator(cells):
                in_pipe_table = bool(headers)
                index += 1
                continue
            if not in_pipe_table and not headers:
                headers = [cell_text(c) for c in cells]
                index += 1
                continue
            if not in_pipe_table:
                # A second candidate header line without a separator: treat
                # the previous one as data after all.
                headers = [cell_text(c) for c in cells]
                index += 1
                continue
            yield TableRow(
                cells=cells,
                headers=list(headers),
                h1=h1,
                h2=h2,
                h3=h3,
                summary=summary,
                line=index + 1,
            )
            index += 1
            continue

        if stripped == "":
            # Blank line ends a pipe table.
            headers, in_pipe_table = [], False
        index += 1


def _iter_html_rows(
    block: str, h1: str, h2: str, h3: str, line: int, summary: str = ""
) -> Iterator[TableRow]:
    headers: list[str] = []
    for row_html in _HTML_ROW.findall(block):
        cells = _HTML_CELL.findall(row_html)
        if not cells:
            continue
        kinds = {kind.lower() for kind, _ in cells}
        values = [value for _, value in cells]
        if kinds == {"h"}:
            headers = [cell_text(v) for v in values]
            continue
        yield TableRow(
            cells=values,
            headers=list(headers),
            h1=h1,
            h2=h2,
            h3=h3,
            summary=summary,
            line=line,
        )


def iter_html_tables(text: str) -> Iterator[str]:
    yield from _HTML_TABLE.findall(text)


def load_json(text: str, feed_path: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise AdapterError(f"{feed_path}: invalid JSON ({exc})") from exc


class AdapterError(ValueError):
    """The feed could not be parsed in its expected format."""


@dataclass
class ParseResult:
    records: list[RawRecord] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.records)


class Adapter:
    """Base class for source adapters."""

    #: registry key, matched against ``SourceConfig.adapter``
    key: str = ""

    def __init__(self, source: SourceConfig):
        self.source = source

    # -- interface ---------------------------------------------------------

    def parse(self, feed: FeedConfig, text: str) -> ParseResult:
        """Parse one feed file into raw records."""
        raise NotImplementedError

    def enrich(self, feed: FeedConfig, text: str) -> dict[str, dict[str, Any]]:
        """Parse an enrichment feed into metadata keyed by record id.

        Default: no enrichment.
        """
        return {}

    # -- helpers for subclasses -------------------------------------------

    def record(
        self,
        feed: FeedConfig,
        company: str,
        title: str,
        apply_url: str = "",
        locations: Sequence[str] | str = (),
        **kwargs: Any,
    ) -> RawRecord:
        if isinstance(locations, str):
            location_list = split_locations(locations)
        else:
            location_list = [clean_text(loc) for loc in locations if clean_text(loc)]

        # Upstream marks listings with emoji before we strip them for display.
        marker_text = f"{company} {title}"
        flags = {
            "advanced_degree": "🎓" in marker_text,
            "no_sponsorship": "🛂" in marker_text,
            "us_citizenship": "🇺🇸" in marker_text,
            "new": "🆕" in marker_text,
        }
        if "🔒" in marker_text:
            kwargs["closed"] = True
        if flags["advanced_degree"]:
            kwargs["degree_text"] = " ".join(
                filter(None, [kwargs.get("degree_text", ""), "advanced degree required"])
            )
        extra = dict(kwargs.pop("extra", {}) or {})
        extra.setdefault("flags", {k: v for k, v in flags.items() if v})
        if kwargs.get("term_text"):
            kwargs["term_text"] = strip_emoji(clean_text(kwargs["term_text"]))

        return RawRecord(
            source_id=self.source.id,
            feed_path=feed.path,
            company=strip_emoji(clean_text(company)),
            title=strip_emoji(clean_text(title)),
            apply_url=clean_text(apply_url),
            locations=location_list,
            extra=extra,
            **kwargs,
        )

    def resolve_company(self, value: str, previous: str) -> str:
        """Resolve ``↳`` continuation rows to the company above them."""
        if is_continuation(value):
            return previous
        return clean_text(value)
