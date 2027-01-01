from __future__ import annotations

import urllib.error

import pytest

from dropwatch.config import NotifierConfig
from dropwatch.models import Listing, Match
from dropwatch.notify import (
    Notifier,
    deliver,
    render_slack_payload,
    render_text,
    render_webhook_payload,
)


def match(company: str = "Stripe") -> Match:
    listing = Listing(
        source="src",
        company=company,
        title="SWE Intern",
        url="https://example.invalid/job",
        locations=("New York, NY",),
        listing_id=company.lower(),
    )
    return Match(listing=listing, reasons=[f"employer watchlist: {company}"])


class RecordingPoster:
    """Stand-in for the HTTP POST, scripted with a sequence of outcomes."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, url, payload, headers, timeout):
        self.calls.append((url, payload, headers, timeout))
        outcome = self.outcomes.pop(0) if self.outcomes else 200
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://example.invalid", code=code, msg="err", hdrs=None, fp=None
    )


@pytest.fixture
def slack_cfg():
    return NotifierConfig(
        kind="slack",
        name="slack",
        url_env="TEST_HOOK",
        max_attempts=4,
        backoff_seconds=0.01,
        backoff_max_seconds=0.02,
    )


def test_render_text_empty():
    assert "no new matching" in render_text([])


def test_render_text_includes_details_and_truncates():
    matches = [match(f"Company{i}") for i in range(5)]
    text = render_text(matches, dry_run=True, limit=2)
    assert text.startswith("[DRY RUN] dropwatch: 5 new matching")
    assert "Company0" in text and "Company1" in text
    assert "Company4" not in text
    assert "and 3 more" in text


def test_payload_shapes():
    slack = render_slack_payload([match()])
    assert set(slack) == {"text"}
    webhook = render_webhook_payload([match()], dry_run=False)
    assert webhook["event"] == "dropwatch.new_listings"
    assert webhook["count"] == 1
    assert webhook["listings"][0]["company"] == "Stripe"
    assert "fingerprint" in webhook["listings"][0]


def test_stdout_notifier_prints(capsys):
    notifier = Notifier(NotifierConfig(kind="stdout", name="console"))
    result = notifier.send([match()])
    assert result.ok and result.attempts == 1
    assert "Stripe" in capsys.readouterr().out


def test_missing_env_var_is_reported_not_raised(slack_cfg, monkeypatch):
    monkeypatch.delenv("TEST_HOOK", raising=False)
    result = Notifier(slack_cfg).send([match()])
    assert result.ok is False
    assert "TEST_HOOK" in result.skipped


def test_dry_run_does_not_post(slack_cfg, monkeypatch):
    monkeypatch.setenv("TEST_HOOK", "https://hooks.example.invalid/x")
    poster = RecordingPoster([])
    result = Notifier(slack_cfg, poster=poster).send([match()], dry_run=True)
    assert result.ok is True
    assert result.skipped.startswith("dry run")
    assert poster.calls == []
    assert "Stripe" in result.payload_preview


def test_successful_post_sends_once(slack_cfg, monkeypatch):
    monkeypatch.setenv("TEST_HOOK", "https://hooks.example.invalid/x")
    poster = RecordingPoster([200])
    result = Notifier(slack_cfg, poster=poster, sleeper=lambda _: None).send([match()])
    assert result.ok and result.attempts == 1 and result.status == 200
    url, payload, headers, timeout = poster.calls[0]
    assert url == "https://hooks.example.invalid/x"
    assert "Stripe" in payload["text"]


def test_retries_transient_failures_then_succeeds(slack_cfg, monkeypatch):
    monkeypatch.setenv("TEST_HOOK", "https://hooks.example.invalid/x")
    slept = []
    poster = RecordingPoster(
        [http_error(503), urllib.error.URLError("conn reset"), http_error(429), 200]
    )
    result = Notifier(slack_cfg, poster=poster, sleeper=slept.append).send([match()])
    assert result.ok is True
    assert result.attempts == 4
    assert len(poster.calls) == 4
    assert len(slept) == 3


def test_gives_up_after_max_attempts(slack_cfg, monkeypatch):
    monkeypatch.setenv("TEST_HOOK", "https://hooks.example.invalid/x")
    poster = RecordingPoster([http_error(500)] * 10)
    result = Notifier(slack_cfg, poster=poster, sleeper=lambda _: None).send([match()])
    assert result.ok is False
    assert result.attempts == slack_cfg.max_attempts
    assert len(poster.calls) == slack_cfg.max_attempts
    assert "HTTP 500" in result.error


def test_does_not_retry_permanent_errors(slack_cfg, monkeypatch):
    monkeypatch.setenv("TEST_HOOK", "https://hooks.example.invalid/x")
    poster = RecordingPoster([http_error(404), 200])
    result = Notifier(slack_cfg, poster=poster, sleeper=lambda _: None).send([match()])
    assert result.ok is False
    assert len(poster.calls) == 1
    assert result.status == 404


def test_backoff_is_bounded(slack_cfg):
    notifier = Notifier(slack_cfg)
    for attempt in range(1, 8):
        assert 0 <= notifier._backoff(attempt) <= slack_cfg.backoff_max_seconds


def test_headers_from_environment_are_sent(monkeypatch):
    monkeypatch.setenv("HOOK_URL", "https://example.invalid/h")
    monkeypatch.setenv("HOOK_AUTH", "Bearer abc")
    cfg = NotifierConfig(
        kind="webhook",
        name="hook",
        url_env="HOOK_URL",
        header_env={"Authorization": "HOOK_AUTH"},
    )
    poster = RecordingPoster([200])
    Notifier(cfg, poster=poster, sleeper=lambda _: None).send([match()])
    assert poster.calls[0][2]["Authorization"] == "Bearer abc"


def test_deliver_runs_every_notifier(monkeypatch, capsys):
    monkeypatch.setenv("HOOK_URL", "https://example.invalid/h")
    poster = RecordingPoster([200])
    results = deliver(
        [
            NotifierConfig(kind="stdout", name="console"),
            NotifierConfig(kind="webhook", name="hook", url_env="HOOK_URL"),
        ],
        [match()],
        dry_run=False,
        sleeper=lambda _: None,
        poster=poster,
    )
    capsys.readouterr()
    assert [r.notifier for r in results] == ["console", "hook"]
    assert all(r.ok for r in results)
