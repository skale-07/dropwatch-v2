from __future__ import annotations

import pytest

from dropwatch.config import FilterConfig
from dropwatch.matching import ListingFilter, Watchlist
from dropwatch.models import Listing


def listing(**kwargs) -> Listing:
    base = {
        "source": "src",
        "company": "Stripe",
        "title": "Software Engineer Intern",
        "terms": ("Summer 2027",),
        "locations": ("New York, NY",),
        "category": "Software",
    }
    base.update(kwargs)
    return Listing(**base)


def test_watchlist_exact_and_normalized():
    watchlist = Watchlist(employers=["Stripe", "Jane Street"])
    assert watchlist.lookup("stripe, Inc.") == "Stripe"
    assert watchlist.lookup("JANE STREET") == "Jane Street"
    assert watchlist.lookup("Square") is None


def test_watchlist_prefix_and_regex():
    watchlist = Watchlist(employers=["Goldman*", "/^two sigma/"], patterns=["citadel.*"])
    assert watchlist.lookup("Goldman Sachs") == "Goldman*"
    assert watchlist.lookup("Two Sigma Investments") == "/^two sigma/"
    assert watchlist.lookup("Citadel Securities") == "citadel.*"
    assert watchlist.lookup("Morgan Stanley") is None


def test_watchlist_match_all():
    watchlist = Watchlist(match_all=True)
    assert watchlist.lookup("Anything At All") == "*"


def test_invalid_pattern_raises():
    with pytest.raises(ValueError, match="invalid employer pattern"):
        Watchlist(patterns=["([unclosed"])


def test_empty_watchlist_is_rejected():
    with pytest.raises(ValueError, match="filters.employers is empty"):
        ListingFilter(FilterConfig())


def test_filter_keeps_watched_employer():
    f = ListingFilter(FilterConfig(employers=("Stripe",), title_keywords=("intern",)))
    match = f.evaluate(listing())
    assert match is not None
    assert "employer watchlist: Stripe" in match.reasons
    assert any("title keyword" in r for r in match.reasons)


def test_filter_drops_unwatched_employer():
    f = ListingFilter(FilterConfig(employers=("Stripe",)))
    assert f.evaluate(listing(company="Initech")) is None


def test_filter_respects_title_keywords_and_exclusions():
    f = ListingFilter(
        FilterConfig(
            employers=("Stripe",), title_keywords=("intern",), title_exclude=("PhD",)
        )
    )
    assert f.evaluate(listing(title="Full-time Engineer")) is None
    assert f.evaluate(listing(title="PhD Research Intern")) is None
    assert f.evaluate(listing(title="Engineering Intern")) is not None


def test_filter_requires_active_by_default():
    f = ListingFilter(FilterConfig(employers=("Stripe",)))
    assert f.evaluate(listing(active=False)) is None
    relaxed = ListingFilter(FilterConfig(employers=("Stripe",), require_active=False))
    assert relaxed.evaluate(listing(active=False)) is not None


def test_filter_terms_categories_and_locations():
    f = ListingFilter(
        FilterConfig(
            employers=("Stripe",),
            terms=("Summer 2027",),
            categories=("Software",),
            location_keywords=("NY",),
        )
    )
    assert f.evaluate(listing()) is not None
    assert f.evaluate(listing(terms=("Fall 2026",))) is None
    assert f.evaluate(listing(category="Quant")) is None
    assert f.evaluate(listing(locations=("Austin, TX",))) is None


def test_filter_sponsorship_requirement():
    f = ListingFilter(FilterConfig(employers=("Stripe",), require_sponsorship=True))
    assert f.evaluate(listing(sponsorship="Does NOT offer Sponsorship")) is None
    assert f.evaluate(listing(sponsorship="Other")) is not None


def test_apply_returns_only_matches():
    f = ListingFilter(FilterConfig(employers=("Stripe", "Ramp")))
    matches = f.apply(
        [listing(), listing(company="Ramp"), listing(company="Nowhere Inc")]
    )
    assert [m.listing.company for m in matches] == ["Stripe", "Ramp"]
