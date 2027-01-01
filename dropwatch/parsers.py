"""Parsers that turn a source repository file into :class:`Listing` objects.

Two formats are supported, covering every community internship repository this
project targets:

* ``listings.json`` -- the machine-readable list published by the
  Pitt CSC / Simplify family of repositories (and forks).
* ``README.md`` -- HTML/markdown role tables, used as a fallback for
  repositories that publish no JSON.
"""

from __future__ import annotations

import html
import json
import re
from typing import Callable, Iterable

from .models import Listing, normalize_text

ParserFn = Callable[[str, str], list[Listing]]


class ParseError(ValueError):
    """The file could not be parsed in the expected format."""


def parse_listings_json(source: str, text: str) -> list[Listing]:
    """Parse an upstream ``listings.json`` document."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ParseError(f"{source}: listings.json is not valid JSON: {exc}") from exc
    if isinstance(data, dict):
        for key in ("listings", "data", "roles"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            raise ParseError(f"{source}: listings.json object has no listings array")
    if not isinstance(data, list):
        raise ParseError(f"{source}: listings.json must hold a list of listings")
    out: list[Listing] = []
    for raw in data:
        if not isinstance(raw, dict):
            continue
        listing = Listing.from_mapping(source, raw)
        if not listing.company and not listing.title:
            continue
        out.append(listing)
    return out


_TAG = re.compile(r"<[^>]+>")
_LINK = re.compile(r"<a[^>]*href=\"([^\"]+)\"[^>]*>", re.IGNORECASE)
_MD_LINK = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
_EMPHASIS = re.compile(r"(\*\*|__|`|\*(?=\S)|(?<=\S)\*)")
_ROW = re.compile(r"<tr>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_CELL = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.IGNORECASE | re.DOTALL)


def _strip_markup(cell: str) -> str:
    text = cell.replace("<br>", ", ").replace("<br/>", ", ").replace("<br />", ", ")
    text = _MD_LINK.sub(r"\1", text)
    text = _TAG.sub(" ", text)
    text = _EMPHASIS.sub("", text)
    return normalize_text(html.unescape(text))


def _first_url(cell: str) -> str:
    match = _LINK.search(cell)
    if match:
        return html.unescape(match.group(1))
    match = _MD_LINK.search(cell)
    if match:
        return html.unescape(match.group(2))
    return ""


def _split_locations(value: str) -> tuple[str, ...]:
    if not value:
        return ()
    cleaned = value.replace("</br>", ",").replace("\n", ",")
    parts = [normalize_text(p) for p in cleaned.split(",")]
    merged: list[str] = []
    # Re-join "City" + "ST" pairs that the comma split broke apart.
    for part in parts:
        if not part:
            continue
        if merged and len(part) == 2 and part.isupper():
            merged[-1] = f"{merged[-1]}, {part}"
        else:
            merged.append(part)
    return tuple(m for m in merged if m.lower() not in {"", "n/a"})


def parse_readme_tables(source: str, text: str) -> list[Listing]:
    """Parse role tables out of a README.

    Handles both the HTML ``<table>`` layout and the older pipe-delimited
    markdown layout. Rows whose company cell is a continuation marker
    (``↳``) inherit the previous row's company, as upstream does.
    """
    listings: list[Listing] = []
    listings.extend(_parse_html_tables(source, text))
    if not listings:
        listings.extend(_parse_pipe_tables(source, text))
    return listings


def _emit(
    source: str,
    company: str,
    title: str,
    locations: tuple[str, ...],
    url: str,
    closed: bool,
) -> Listing | None:
    if not company or not title:
        return None
    if company.lower() in {"company", "name"}:
        return None
    return Listing(
        source=source,
        company=company,
        title=title,
        url=url,
        locations=locations,
        active=not closed,
    )


def _is_closed(cell: str) -> bool:
    return "🔒" in cell or "closed" in cell.lower()


def _parse_html_tables(source: str, text: str) -> list[Listing]:
    out: list[Listing] = []
    last_company = ""
    for row in _ROW.findall(text):
        cells = _CELL.findall(row)
        if len(cells) < 3:
            continue
        company_cell, role_cell, location_cell = cells[0], cells[1], cells[2]
        application_cell = cells[3] if len(cells) > 3 else ""
        company = _strip_markup(company_cell)
        if company in {"↳", "->", "⤷"} or not company:
            company = last_company
        else:
            last_company = company
        title = _strip_markup(role_cell)
        url = _first_url(application_cell) or _first_url(role_cell) or _first_url(
            company_cell
        )
        listing = _emit(
            source,
            company,
            title,
            _split_locations(_strip_markup(location_cell)),
            url,
            _is_closed(application_cell) or _is_closed(role_cell),
        )
        if listing:
            out.append(listing)
    return out


def _parse_pipe_tables(source: str, text: str) -> list[Listing]:
    out: list[Listing] = []
    last_company = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or not stripped.endswith("|"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 3:
            continue
        if set("".join(cells).replace(" ", "")) <= {"-", ":"}:
            continue
        company = _strip_markup(cells[0])
        if company in {"↳", "->", "⤷"} or not company:
            company = last_company
        else:
            last_company = company
        title = _strip_markup(cells[1])
        url = _first_url(cells[3]) if len(cells) > 3 else _first_url(cells[1])
        listing = _emit(
            source,
            company,
            title,
            _split_locations(_strip_markup(cells[2])),
            url,
            _is_closed(cells[3]) if len(cells) > 3 else False,
        )
        if listing:
            out.append(listing)
    return out


def parser_for_path(path: str) -> ParserFn:
    """Pick a parser from the file's name."""
    lowered = path.lower()
    if lowered.endswith(".json"):
        return parse_listings_json
    if lowered.endswith((".md", ".markdown")):
        return parse_readme_tables
    raise ParseError(f"No parser for listing path {path!r} (expected .json or .md)")


def index_by_fingerprint(listings: Iterable[Listing]) -> dict[str, Listing]:
    """Index listings by fingerprint, keeping the first occurrence."""
    index: dict[str, Listing] = {}
    for listing in listings:
        index.setdefault(listing.fingerprint, listing)
    return index
