"""Role classification: every rule needs a keep case and a drop case."""

from __future__ import annotations

import pytest

from dropwatch.classification import Classifier
from dropwatch.config import load_classification

from .conftest import CONFIG_DIR


@pytest.fixture(scope="module")
def classifier() -> Classifier:
    return Classifier(load_classification(CONFIG_DIR / "classification.yaml"))


KEEP = [
    ("Software Engineer Intern", "Software Engineering"),
    ("Software Engineering Internship - Fall 2027", "Software Engineering"),
    ("Backend Engineer Intern", "Software Engineering"),
    ("Full Stack Developer Intern", "Software Engineering"),
    ("Mobile Engineer Intern, iOS", "Software Engineering"),
    ("Embedded Software Engineer Intern", "Software Engineering"),
    ("Software Engineering Co-op", "Software Engineering"),
    ("Forward Deployed Software Engineer Intern", "Software Engineering"),
    ("Forward Deployed Engineer Intern", "Forward Deployed Engineering"),
    ("Site Reliability Engineer Intern", "Infrastructure & Platform"),
    ("Platform Engineering Intern", "Infrastructure & Platform"),
    ("Cloud Infrastructure Engineer Intern", "Infrastructure & Platform"),
    ("Developer Productivity Intern, Build Systems", "Software Engineering"),
    ("Machine Learning Engineer Intern", "AI / Machine Learning"),
    ("AI Engineer Intern", "AI / Machine Learning"),
    ("Applied Scientist Intern, Machine Learning", "AI / Machine Learning"),
    ("Data Engineer Intern", "Data Engineering"),
    ("Data Platform Engineer Intern", "Infrastructure & Platform"),
    ("Analytics Engineer Intern", "Data Engineering"),
]

DROP = [
    # quantitative finance
    "Quantitative Trading Intern",
    "Quantitative Researcher Intern",
    "Quantitative Developer Internship",
    "Quant Strategist Summer Analyst",
    # banking / finance
    "Investment Banking Summer Analyst",
    "Financial Analyst Intern",
    "Equity Research Intern",
    # non-engineering
    "Product Manager Intern",
    "Marketing Analytics Intern",
    "Business Intelligence Analyst Intern",
    "Sales Engineer Intern",
    "UX Designer Intern",
    "Technical Program Manager Intern",
    # hardware only
    "Hardware Engineer Intern",
    "Mechanical Engineering Intern",
    "Electrical Engineer Intern",
    "RF Design Engineer Intern",
    # wrong population
    "PhD Research Intern, Machine Learning",
    "Software Engineer Intern (Master's students only)",
    "MBA Intern, Strategy",
    # not an internship at all
    "Senior Software Engineer",
    "Software Engineer, New Grad 2027",
    "Front End Lead Trainee",
]


@pytest.mark.parametrize("title,category", KEEP)
def test_included_titles(classifier, title, category):
    result = classifier.classify(title)
    assert result.included, f"{title} should be kept: {result.reason}"
    assert result.category == category


@pytest.mark.parametrize("title", DROP)
def test_excluded_titles(classifier, title):
    result = classifier.classify(title)
    assert not result.included, f"{title} should be dropped, got {result.category}"


def test_generic_keywords_alone_do_not_qualify(classifier):
    """AI / data / technology / engineering in a title is not enough."""
    for title in (
        "AI Strategy Intern",
        "Data Entry Intern",
        "Technology Consulting Intern",
        "Engineering Operations Intern",
        "AI Policy Research Intern",
    ):
        assert not classifier.classify(title).included, title


def test_forward_deployed_needs_engineering_context(classifier):
    assert not classifier.classify("Forward Deployed Strategist Intern").included
    assert classifier.classify("Forward Deployed Engineer Intern").included


def test_software_role_inside_a_hardware_org_is_kept(classifier):
    result = classifier.classify("Software Engineer Intern - SI Hardware Architecture")
    assert result.included
    assert result.category == "Software Engineering"


def test_source_category_hint_can_exclude(classifier):
    assert not classifier.classify(
        "Summer Intern", category_hint="Quantitative Finance"
    ).included


def test_internship_only_source_keeps_bare_titles(classifier):
    """A source that only publishes internships need not repeat 'Intern'."""
    bare = classifier.classify("Software Engineer", source_is_internship_only=False)
    assert not bare.included
    flagged = classifier.classify("Software Engineer", source_is_internship_only=True)
    assert flagged.included


def test_employer_description_can_exclude_on_population(classifier):
    result = classifier.classify(
        "Software Engineer Intern",
        extra_text="This internship is open to PhD candidates only.",
    )
    assert not result.included


def test_classification_is_deterministic(classifier):
    first = [classifier.classify(t).category for t, _ in KEEP]
    second = [classifier.classify(t).category for t, _ in KEEP]
    assert first == second
