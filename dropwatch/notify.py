"""Notification delivery with bounded retries and exponential backoff.

Three destinations are supported:

* ``slack``   -- Slack incoming webhook (``{"text": ...}`` payload)
* ``webhook`` -- generic JSON POST carrying the full match payload
* ``stdout``  -- prints the rendered digest; used for dry runs and local use

Endpoints are read from environment variables named in the config, never from
the config file itself. A notifier whose environment variable is unset is
reported as unconfigured and the run is *not* failed by it in dry-run mode.
"""

from __future__ import annotations

import json
import logging
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Sequence

from .config import NotifierConfig
from .models import Match

log = logging.getLogger(__name__)

# Status codes that are worth retrying: transient server and throttle errors.
RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504, 509})

Sleeper = Callable[[float], None]


@dataclass
class DeliveryResult:
    notifier: str
    ok: bool
    attempts: int = 0
    status: int | None = None
    error: str = ""
    skipped: str = ""
    payload_preview: str = ""
    sent_fingerprints: list[str] = field(default_factory=list)


class NotificationError(RuntimeError):
    """Delivery failed after exhausting retries."""


def render_text(matches: Sequence[Match], dry_run: bool = False, limit: int = 25) -> str:
    """Render a human-readable digest of matched listings."""
    if not matches:
        return "dropwatch: no new matching internship listings."
    prefix = "[DRY RUN] " if dry_run else ""
    header = (
        f"{prefix}dropwatch: {len(matches)} new matching internship "
        f"listing{'s' if len(matches) != 1 else ''}"
    )
    lines = [header, ""]
    for match in matches[:limit]:
        listing = match.listing
        lines.append(f"• {listing.company} — {listing.title}")
        lines.append(f"  {listing.location_text} · source: {listing.source}")
        if listing.url:
            lines.append(f"  {listing.url}")
        if match.reasons:
            lines.append(f"  matched: {'; '.join(match.reasons)}")
        lines.append("")
    if len(matches) > limit:
        lines.append(f"…and {len(matches) - limit} more.")
    return "\n".join(lines).rstrip() + "\n"


def render_slack_payload(
    matches: Sequence[Match], dry_run: bool = False, limit: int = 25
) -> dict[str, object]:
    return {"text": render_text(matches, dry_run=dry_run, limit=limit)}


def render_webhook_payload(
    matches: Sequence[Match], dry_run: bool = False, limit: int = 25
) -> dict[str, object]:
    return {
        "event": "dropwatch.new_listings",
        "dry_run": dry_run,
        "count": len(matches),
        "text": render_text(matches, dry_run=dry_run, limit=limit),
        "listings": [m.to_dict() for m in matches[:limit]],
    }


def _post_json(
    url: str,
    payload: dict[str, object],
    headers: dict[str, str],
    timeout: float,
) -> int:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(  # noqa: S310 - https URL from env, by design
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "dropwatch/1.0 (+https://github.com/skale-07/dropwatch-v2)",
            **headers,
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return int(response.status or 0)


class Notifier:
    """Delivers a digest to one configured destination, with retries."""

    def __init__(
        self,
        config: NotifierConfig,
        sleeper: Sleeper = time.sleep,
        poster: Callable[[str, dict[str, object], dict[str, str], float], int] | None = None,
    ):
        self.config = config
        self.sleeper = sleeper
        self.poster = poster or _post_json

    @property
    def name(self) -> str:
        return self.config.name or self.config.kind

    def _backoff(self, attempt: int) -> float:
        delay = self.config.backoff_seconds * (2 ** (attempt - 1))
        delay = min(delay, self.config.backoff_max_seconds)
        # Full jitter keeps parallel retries from synchronizing.
        return random.uniform(0, delay) if delay > 0 else 0.0

    def send(self, matches: Sequence[Match], dry_run: bool = False) -> DeliveryResult:
        cfg = self.config
        fingerprints = [m.listing.fingerprint for m in matches]

        if cfg.kind == "stdout":
            text = render_text(matches, dry_run=dry_run, limit=cfg.max_listings_per_message)
            print(text)
            return DeliveryResult(
                notifier=self.name,
                ok=True,
                attempts=1,
                payload_preview=text,
                sent_fingerprints=fingerprints,
            )

        if cfg.kind == "slack":
            payload = render_slack_payload(
                matches, dry_run=dry_run, limit=cfg.max_listings_per_message
            )
        else:
            payload = render_webhook_payload(
                matches, dry_run=dry_run, limit=cfg.max_listings_per_message
            )
        preview = json.dumps(payload, indent=2)[:4000]

        url = cfg.resolved_url()
        if not url:
            return DeliveryResult(
                notifier=self.name,
                ok=False,
                skipped=(
                    f"environment variable {cfg.url_env} is not set; "
                    "nothing was delivered"
                ),
                payload_preview=preview,
            )

        if dry_run:
            return DeliveryResult(
                notifier=self.name,
                ok=True,
                skipped="dry run: delivery suppressed",
                payload_preview=preview,
                sent_fingerprints=fingerprints,
            )

        headers = cfg.resolved_headers()
        last_error = ""
        status: int | None = None
        for attempt in range(1, cfg.max_attempts + 1):
            try:
                status = self.poster(url, payload, headers, cfg.timeout_seconds)
                return DeliveryResult(
                    notifier=self.name,
                    ok=True,
                    attempts=attempt,
                    status=status,
                    payload_preview=preview,
                    sent_fingerprints=fingerprints,
                )
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                last_error = f"HTTP {exc.code}"
                if status not in RETRY_STATUS:
                    break
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            if attempt < cfg.max_attempts:
                delay = self._backoff(attempt)
                log.warning(
                    "%s delivery attempt %d/%d failed (%s); retrying in %.1fs",
                    self.name,
                    attempt,
                    cfg.max_attempts,
                    last_error,
                    delay,
                )
                self.sleeper(delay)

        return DeliveryResult(
            notifier=self.name,
            ok=False,
            attempts=cfg.max_attempts,
            status=status,
            error=last_error or "delivery failed",
            payload_preview=preview,
        )


def deliver(
    notifiers: Sequence[NotifierConfig],
    matches: Sequence[Match],
    dry_run: bool = False,
    sleeper: Sleeper = time.sleep,
    poster: Callable[[str, dict[str, object], dict[str, str], float], int] | None = None,
) -> list[DeliveryResult]:
    """Deliver the digest to every enabled notifier."""
    results = []
    for cfg in notifiers:
        results.append(
            Notifier(cfg, sleeper=sleeper, poster=poster).send(matches, dry_run=dry_run)
        )
    return results
