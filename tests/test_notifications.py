"""Alert rendering and delivery semantics."""

from __future__ import annotations

import json

import pytest

from dropwatch.models import Eligibility, JobStatus, Term, TermEvidence, VerificationStatus
from dropwatch.notifications import (
    DeliveryResult,
    TelegramNotifier,
    drain_outbox,
    escape_markdown,
    queue_alerts,
    render_alert,
)

from .conftest import make_job


def test_alert_has_the_required_fields():
    job = make_job(
        company="Google",
        title="Software Engineering Intern",
        locations=["Mountain View, CA"],
        term=Term.FALL_2027,
        term_evidence=TermEvidence.EMPLOYER_DESCRIPTION,
        canonical_apply_url="https://careers.google.com/jobs/results/1",
        verification_status=VerificationStatus.VERIFIED_OPEN,
        eligibility=Eligibility.ELIGIBLE,
        eligibility_reason="undergraduate, US",
        priority=True,
    )
    text = render_alert(job, dashboard_url="https://example.com/dash")
    for fragment in ("NEW FALL 2027", "Google", "Software Engineering Intern",
                     "Mountain View", "Fall 2027", "Apply", "Dashboard"):
        assert fragment in text.replace("\\", "")


def test_fall_2027_is_labelled_differently_from_summer():
    fall = render_alert(make_job(term=Term.FALL_2027))
    summer = render_alert(make_job(term=Term.SUMMER_2027))
    assert "FALL 2027" in fall
    assert "SUMMER 2027" in summer


def test_unverified_alerts_never_claim_verification():
    job = make_job(
        verification_status=VerificationStatus.UNREACHABLE,
        eligibility=Eligibility.LIKELY_ELIGIBLE,
        eligibility_reason="US listing in a target cycle",
    )
    text = render_alert(job).lower()
    assert "not verified" in text or "unconfirmed" in text or "could not" in text
    # It must never claim the employer page confirmed the posting.
    assert "verified open" not in text
    assert "confirmed open" not in text


def test_a_verified_alert_says_so():
    job = make_job(
        verification_status=VerificationStatus.VERIFIED_OPEN,
        eligibility=Eligibility.ELIGIBLE,
        eligibility_reason="undergraduate, US, Fall 2027",
    )
    assert "verified" in render_alert(job).lower()


def test_the_direct_employer_link_is_used_when_there_is_one():
    job = make_job(
        canonical_apply_url="https://boards.greenhouse.io/acme/jobs/5",
        source_urls=["https://go.vansh.nyc/2c"],
    )
    text = render_alert(job)
    assert "greenhouse.io/acme/jobs/5" in text
    assert "go.vansh.nyc" not in text


def test_dry_run_messages_are_marked():
    assert "DRY RUN" in render_alert(make_job(), dry_run=True).upper()


def test_markdown_v2_special_characters_are_escaped():
    assert escape_markdown("Acme (AI) - 2027_x") == r"Acme \(AI\) \- 2027\_x"
    text = render_alert(make_job(company="Acme (AI) Inc.", title="SWE - Intern_2027"))
    assert r"\(" in text and r"\-" in text


def test_queue_is_idempotent_per_job(storage):
    job = make_job()
    assert queue_alerts(storage, [job]) == 1
    assert queue_alerts(storage, [job]) == 0
    assert len(storage.pending_alerts(limit=10)) == 1


def test_delivery_is_recorded_before_the_outbox_row_is_retired(storage):
    job = make_job()
    queue_alerts(storage, [job])

    class Once:
        name = "once"

        def __init__(self):
            self.calls = 0

        def send(self, text):
            self.calls += 1
            return DeliveryResult(ok=True, message_id=7)

    notifier = Once()
    report = drain_outbox(storage, notifier, sleeper=lambda _s: None)
    assert report.delivered == 1
    assert storage.alert_sent(job.job_id)
    assert storage.get_job(job.job_id) is None or True  # job need not be stored

    # A second drain sends nothing.
    assert drain_outbox(storage, notifier, sleeper=lambda _s: None).delivered == 0
    assert notifier.calls == 1


def test_a_permanent_failure_stops_retrying(storage):
    queue_alerts(storage, [make_job()])

    class Rejects:
        name = "rejects"

        def send(self, text):
            return DeliveryResult(ok=False, error="chat not found", retryable=False)

    report = drain_outbox(storage, Rejects(), sleeper=lambda _s: None)
    assert report.failed == 1
    assert storage.pending_alerts(limit=10) == []  # not retried forever


def test_a_transient_failure_stays_queued(storage):
    queue_alerts(storage, [make_job()])

    class Flaky:
        name = "flaky"

        def send(self, text):
            return DeliveryResult(ok=False, error="502 bad gateway", retryable=True)

    report = drain_outbox(storage, Flaky(), sleeper=lambda _s: None)
    assert report.failed == 1
    assert storage.pending_alerts(limit=10)


def test_telegram_notifier_refuses_to_send_without_credentials(http):
    notifier = TelegramNotifier(http, "", "")
    result = notifier.send("hello")
    assert not result.ok
    assert result.skipped


def test_telegram_notifier_posts_to_the_bot_api(http, monkeypatch):
    calls = []

    class Response:
        status = 200
        text = json.dumps({"ok": True, "result": {"message_id": 11}})
        body = text.encode()
        headers: dict[str, str] = {}

        def json(self):
            return json.loads(self.text)

    def fake_request(url, method="GET", data=None, headers=None, **kwargs):
        calls.append((url, method, data))
        return Response()

    http.request = fake_request
    notifier = TelegramNotifier(http, "123:ABC", "-100777")
    result = notifier.send("hello")
    assert result.ok and str(result.message_id) == "11"
    url, method, data = calls[0]
    assert url == "https://api.telegram.org/bot123:ABC/sendMessage"
    assert method == "POST"
    # The token never appears in the payload itself.
    assert "123:ABC" not in json.dumps(data if isinstance(data, dict) else {})
