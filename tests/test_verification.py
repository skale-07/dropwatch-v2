"""Employer-page verification: honest states, no network in tests."""

from __future__ import annotations

import json

import pytest

from dropwatch.models import Eligibility, JobStatus, Term, VerificationStatus
from dropwatch.verification import Verifier, apply_verification, strip_html

from .conftest import make_job


class FakeResponse:
    status = 200

    def __init__(self, text: str):
        self.text = text
        self.body = text.encode()
        self.headers: dict[str, str] = {}

    def json(self):
        return json.loads(self.text)


class FakeHttp:
    """Serves canned pages; records what was fetched."""

    def __init__(self, pages: dict[str, object]):
        self.pages = pages
        self.fetched: list[str] = []

    def get(self, url: str, **kwargs):
        self.fetched.append(url)
        page = self.pages.get(url)
        if page is None:
            raise OSError(f"no route to {url}")
        if isinstance(page, Exception):
            raise page
        body = page if isinstance(page, str) else json.dumps(page)
        return FakeResponse(body)


def verifier(pages, storage, **kwargs) -> Verifier:
    return Verifier(FakeHttp(pages), storage, graduation_year=2029, **kwargs)


GREENHOUSE_URL = "https://boards.greenhouse.io/acme/jobs/12345"
GREENHOUSE_API = (
    "https://boards-api.greenhouse.io/v1/boards/acme/jobs/12345?questions=false"
)


def test_an_open_greenhouse_posting_verifies(storage):
    pages = {
        GREENHOUSE_API: {
            "id": 12345,
            "title": "Software Engineer Intern, Fall 2027",
            "location": {"name": "New York, NY"},
            "content": "Join us for Fall 2027. Open to undergraduates graduating in 2029 or 2030.",
        }
    }
    job = make_job(
        ats="greenhouse", employer_job_id="12345", canonical_apply_url=GREENHOUSE_URL,
        term=Term.FALL_2027,
    )
    result = verifier(pages, storage).verify(job)
    assert result.status is VerificationStatus.VERIFIED_OPEN
    assert result.eligibility is Eligibility.ELIGIBLE


def test_a_graduate_only_posting_is_rejected(storage):
    pages = {
        GREENHOUSE_API: {
            "id": 12345,
            "title": "Research Intern",
            "content": "This role is open to PhD candidates only.",
        }
    }
    job = make_job(ats="greenhouse", employer_job_id="12345", canonical_apply_url=GREENHOUSE_URL)
    result = verifier(pages, storage).verify(job)
    assert result.eligibility is Eligibility.INELIGIBLE


def test_a_graduation_year_requirement_outside_the_window_is_rejected(storage):
    pages = {
        GREENHOUSE_API: {
            "id": 12345,
            "title": "Software Engineer Intern",
            "content": "Candidates must be graduating in 2027 or 2028.",
        }
    }
    job = make_job(ats="greenhouse", employer_job_id="12345", canonical_apply_url=GREENHOUSE_URL)
    result = verifier(pages, storage).verify(job)
    assert result.eligibility is Eligibility.INELIGIBLE
    assert "2029" in result.reason or "graduation" in result.reason.lower()


def test_a_closed_posting_is_reported_as_closed(storage):
    job = make_job(canonical_apply_url="https://careers.example.com/job/1")
    pages = {
        "https://careers.example.com/job/1": (
            "<html><body><h1>Software Engineer Intern</h1>"
            "<p>This job is no longer accepting applications.</p></body></html>"
        )
    }
    result = verifier(pages, storage).verify(job)
    assert result.status is VerificationStatus.VERIFIED_CLOSED


def test_a_blocked_page_is_unreachable_not_closed(storage):
    job = make_job(canonical_apply_url="https://careers.example.com/job/2")
    pages = {
        "https://careers.example.com/job/2": (
            "<html><body>Checking your browser before accessing. "
            "Please enable JavaScript and cookies.</body></html>"
        )
    }
    result = verifier(pages, storage).verify(job)
    assert result.status is VerificationStatus.UNREACHABLE
    assert result.eligibility is not Eligibility.INELIGIBLE


def test_a_network_failure_is_unreachable(storage):
    job = make_job(canonical_apply_url="https://careers.example.com/job/3")
    result = verifier({}, storage).verify(job)
    assert result.status is VerificationStatus.UNREACHABLE


def test_results_are_cached_so_pages_are_not_refetched(storage):
    pages = {
        GREENHOUSE_API: {"id": 12345, "title": "Software Engineer Intern",
                         "content": "Fall 2027, undergraduate."}
    }
    job = make_job(ats="greenhouse", employer_job_id="12345", canonical_apply_url=GREENHOUSE_URL)
    http = FakeHttp(pages)
    first = Verifier(http, storage, graduation_year=2029)
    first.verify(job)
    assert len(http.fetched) == 1

    second = Verifier(http, storage, graduation_year=2029)
    second.verify(job)
    assert len(http.fetched) == 1  # served from the cache


def test_the_per_run_budget_is_respected(storage):
    pages = {GREENHOUSE_API: {"id": 1, "title": "Software Engineer Intern", "content": "Fall 2027"}}
    http = FakeHttp(pages)
    limited = Verifier(http, storage, graduation_year=2029, budget=1)
    limited.verify(make_job(ats="greenhouse", employer_job_id="12345",
                            canonical_apply_url=GREENHOUSE_URL))
    second = limited.verify(
        make_job(
            company="Other",
            ats="greenhouse",
            employer_job_id="999",
            canonical_apply_url="https://boards.greenhouse.io/acme/jobs/999",
        )
    )
    assert second.status is VerificationStatus.SKIPPED
    assert limited.checks_performed == 1


def test_apply_verification_upgrades_the_term_evidence(storage):
    job = make_job(term=Term.SUMMER_2027)
    pages = {
        GREENHOUSE_API: {
            "id": 12345,
            "title": "Software Engineer Intern",
            "content": "This is a Fall 2027 internship for undergraduates.",
        }
    }
    job.ats, job.employer_job_id = "greenhouse", "12345"
    job.canonical_apply_url = GREENHOUSE_URL
    result = verifier(pages, storage).verify(job)
    updated = apply_verification(job, result)
    assert updated.term is Term.FALL_2027
    assert updated.term_evidence.value == "employer_description"


def test_verification_never_claims_success_when_it_failed(storage):
    job = make_job(canonical_apply_url="https://careers.example.com/job/9")
    result = verifier({}, storage).verify(job)
    updated = apply_verification(job, result)
    assert updated.verification_status is VerificationStatus.UNREACHABLE
    assert updated.eligibility is not Eligibility.ELIGIBLE


def test_strip_html_removes_scripts_and_tags():
    html = "<html><head><script>var x = 1;</script></head><body><p>Hello &amp; welcome</p></body>"
    text = strip_html(html)
    assert "var x" not in text
    assert "Hello & welcome" in text
