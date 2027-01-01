from __future__ import annotations

import json

import pytest

from dropwatch.models import Listing, normalize_company
from dropwatch.parsers import (
    ParseError,
    index_by_fingerprint,
    parse_listings_json,
    parse_readme_tables,
    parser_for_path,
)


def test_parse_listings_json_basic():
    payload = json.dumps(
        [
            {
                "id": "abc",
                "company_name": "Stripe",
                "title": "Software Engineer Intern",
                "url": "https://stripe.com/jobs/1",
                "locations": ["New York, NY", "Seattle, WA"],
                "terms": ["Summer 2027"],
                "category": "Software",
                "active": True,
                "is_visible": True,
            }
        ]
    )
    listings = parse_listings_json("src", payload)
    assert len(listings) == 1
    listing = listings[0]
    assert listing.company == "Stripe"
    assert listing.locations == ("New York, NY", "Seattle, WA")
    assert listing.terms == ("Summer 2027",)
    assert listing.active is True
    assert listing.listing_id == "abc"


def test_parse_listings_json_inactive_when_hidden():
    payload = json.dumps(
        [{"id": "x", "company_name": "A", "title": "B", "active": True, "is_visible": False}]
    )
    assert parse_listings_json("src", payload)[0].active is False


def test_parse_listings_json_accepts_wrapped_object():
    payload = json.dumps({"listings": [{"id": "1", "company_name": "A", "title": "B"}]})
    assert len(parse_listings_json("src", payload)) == 1


def test_parse_listings_json_rejects_garbage():
    with pytest.raises(ParseError):
        parse_listings_json("src", "not json at all")
    with pytest.raises(ParseError):
        parse_listings_json("src", json.dumps({"nope": 1}))


def test_parse_readme_html_table_with_continuation_rows():
    readme = """
<table>
<thead><tr><th>Company</th><th>Role</th><th>Location</th><th>Application</th></tr></thead>
<tbody>
<tr><td><strong>Stripe</strong></td><td>SWE Intern</td><td>New York, NY</td>
<td><a href="https://stripe.com/a">Apply</a></td></tr>
<tr><td>↳</td><td>Infra Intern</td><td>Seattle, WA</td>
<td><a href="https://stripe.com/b">Apply</a></td></tr>
<tr><td>Ramp</td><td>Closed Intern</td><td>Remote</td><td>🔒</td></tr>
</tbody>
</table>
"""
    listings = parse_readme_tables("src", readme)
    assert [listing.company for listing in listings] == ["Stripe", "Stripe", "Ramp"]
    assert listings[1].title == "Infra Intern"
    assert listings[0].url == "https://stripe.com/a"
    assert listings[2].active is False


def test_parse_readme_pipe_table_fallback():
    readme = """
| Company | Role | Location | Application |
| --- | --- | --- | --- |
| **Ramp** | [Backend Intern](https://ramp.com/jobs/1) | New York, NY | [Apply](https://ramp.com/apply) |
| ↳ | Data Intern | Remote | [Apply](https://ramp.com/apply2) |
"""
    listings = parse_readme_tables("src", readme)
    assert len(listings) == 2
    assert listings[0].company == "Ramp"
    assert listings[0].title == "Backend Intern"
    assert listings[1].company == "Ramp"
    assert listings[1].url == "https://ramp.com/apply2"


def test_parser_for_path():
    assert parser_for_path("a/b/listings.json") is parse_listings_json
    assert parser_for_path("README.md") is parse_readme_tables
    with pytest.raises(ParseError):
        parser_for_path("listings.xml")


def test_fingerprint_prefers_stable_listing_id():
    a = Listing(source="s", company="Stripe", title="SWE Intern", listing_id="abc")
    b = Listing(
        source="s",
        company="Stripe, Inc.",
        title="SWE Intern (2027)",
        listing_id="abc",
        locations=("Remote",),
    )
    assert a.fingerprint == b.fingerprint


def test_fingerprint_without_id_is_field_based():
    a = Listing(source="s", company="Stripe", title="SWE Intern")
    b = Listing(source="s", company="stripe inc", title="swe intern")
    c = Listing(source="s", company="Stripe", title="Data Intern")
    assert a.fingerprint == b.fingerprint
    assert a.fingerprint != c.fingerprint


def test_normalize_company_strips_suffixes():
    assert normalize_company("Stripe, Inc.") == "stripe"
    assert normalize_company("The Acme Group") == "acme"
    assert normalize_company("  HUDSON   river trading ") == "hudson river trading"
    assert normalize_company(None) == ""


def test_index_by_fingerprint_keeps_first():
    a = Listing(source="s", company="A", title="T", listing_id="1")
    b = Listing(source="s", company="B", title="T", listing_id="1")
    index = index_by_fingerprint([a, b])
    assert list(index.values()) == [a]
