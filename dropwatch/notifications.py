"""Telegram notifications with a durable outbox (spec §12).

Flow: the scanner queues one outbox row per alertable job, then the outbox is
drained. Delivery is recorded *before* the outbox row is retired, in one
transaction, so a crash between the two cannot lose the record of a sent
message. The residual risk is documented in the README: if the process dies
after Telegram accepted the message but before the transaction commits, the
next run re-sends that one alert.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from .http import HttpClient, HttpError
from .models import Eligibility, Job, VerificationStatus

log = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"
MAX_ATTEMPTS = 5


def escape_markdown(value: str) -> str:
    """Escape MarkdownV2 control characters."""
    out = []
    for char in value or "":
        if char in "_*[]()~`>#+-=|{}.!\\":
            out.append("\\" + char)
        else:
            out.append(char)
    return "".join(out)


def eligibility_line(job: Job) -> str:
    """One honest sentence about eligibility and how it was established."""
    base = {
        Eligibility.ELIGIBLE: "Undergraduates eligible",
        Eligibility.LIKELY_ELIGIBLE: "Likely open to undergraduates",
        Eligibility.UNKNOWN: "Eligibility unconfirmed",
        Eligibility.INELIGIBLE: "Not eligible",
    }[job.eligibility]
    if job.verification_status is VerificationStatus.VERIFIED_OPEN:
        suffix = "verified on the employer posting"
    elif job.verification_status is VerificationStatus.UNREACHABLE:
        suffix = "employer page could not be read — not verified"
    elif job.verification_status is VerificationStatus.SKIPPED:
        suffix = "not verified"
    else:
        suffix = "from source metadata"
    detail = job.eligibility_reason or ""
    if detail:
        return f"{base} ({suffix}) — {detail}"
    return f"{base} ({suffix})"


def render_alert(job: Job, dashboard_url: str = "", dry_run: bool = False) -> str:
    """The alert body (MarkdownV2), in the format the spec specifies."""
    heading = f"🚨 NEW {job.term.label.upper()} INTERNSHIP"
    if dry_run:
        heading = "🧪 [DRY RUN] " + heading
    lines = [
        f"*{escape_markdown(heading)}*",
        "",
        f"*Company:* {escape_markdown(job.company)}",
        f"*Role:* {escape_markdown(job.title)}",
        f"*Location:* {escape_markdown(job.location_text)}",
        f"*Term:* {escape_markdown(job.term.label)}",
        f"*Eligibility:* {escape_markdown(eligibility_line(job))}",
    ]
    apply_url = job.canonical_apply_url or job.apply_url
    if apply_url:
        lines.append(f"*Apply:* [{escape_markdown('Employer application')}]({apply_url})")
    if dashboard_url:
        lines.append(f"*Dashboard:* [{escape_markdown('dropwatch')}]({dashboard_url})")
    if job.source_repositories:
        seen_in = ", ".join(job.source_repositories[:3])
        lines.append(f"_{escape_markdown('Seen in: ' + seen_in)}_")
    return "\n".join(lines)


@dataclass
class DeliveryResult:
    ok: bool
    message_id: str = ""
    error: str = ""
    retryable: bool = False
    skipped: str = ""


class Notifier:
    """Base notifier interface."""

    name = "notifier"

    def send(self, text: str) -> DeliveryResult:  # pragma: no cover - interface
        raise NotImplementedError


class TelegramNotifier(Notifier):
    name = "telegram"

    def __init__(self, http: HttpClient, bot_token: str, chat_id: str):
        self.http = http
        self.bot_token = bot_token
        self.chat_id = chat_id

    @property
    def configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def send(self, text: str) -> DeliveryResult:
        if not self.configured:
            return DeliveryResult(
                ok=False,
                skipped="TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set",
            )
        url = f"{TELEGRAM_API}/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "MarkdownV2",
            "disable_web_page_preview": False,
        }
        try:
            response = self.http.post_json(url, payload, timeout=20)
        except HttpError as exc:
            return DeliveryResult(
                ok=False,
                error=str(exc),
                retryable=exc.retryable or exc.status in (None, 429, 500, 502, 503),
            )
        try:
            body = json.loads(response.text)
        except json.JSONDecodeError:
            return DeliveryResult(ok=False, error="Telegram returned a non-JSON body")
        if not body.get("ok"):
            description = str(body.get("description") or "unknown error")
            return DeliveryResult(
                ok=False,
                error=f"Telegram rejected the message: {description}",
                retryable="retry" in description.lower() or "flood" in description.lower(),
            )
        message_id = str((body.get("result") or {}).get("message_id") or "")
        return DeliveryResult(ok=True, message_id=message_id)


class ConsoleNotifier(Notifier):
    """Prints instead of sending; used for dry runs and local inspection."""

    name = "console"

    def __init__(self, printer: Callable[[str], None] = print):
        self.printer = printer
        self.messages: list[str] = []

    def send(self, text: str) -> DeliveryResult:
        self.messages.append(text)
        self.printer(text)
        return DeliveryResult(ok=True, message_id="console")


@dataclass
class OutboxReport:
    delivered: int = 0
    failed: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def queue_alerts(
    storage,
    jobs: Sequence[Job],
    dashboard_url: str = "",
    dry_run: bool = False,
) -> int:
    """Queue one alert per job. Returns the number newly queued."""
    queued = 0
    for job in jobs:
        payload = {
            "job_id": job.job_id,
            "company": job.company,
            "title": job.title,
            "term": job.term.value,
            "text": render_alert(job, dashboard_url=dashboard_url, dry_run=dry_run),
        }
        if storage.enqueue_alert(job.job_id, payload):
            queued += 1
    return queued


def drain_outbox(
    storage,
    notifier: Notifier,
    limit: int = 50,
    max_attempts: int = MAX_ATTEMPTS,
    sleeper: Callable[[float], None] = time.sleep,
) -> OutboxReport:
    """Deliver queued alerts, retrying transient failures on later runs."""
    report = OutboxReport()
    rows = storage.pending_alerts(limit=limit)
    for row in rows:
        payload: dict[str, Any] = json.loads(row["payload"] or "{}")
        text = payload.get("text") or ""
        if not text:
            storage.mark_alert_failed(row["id"], "empty payload", give_up=True)
            report.failed += 1
            continue
        result = notifier.send(text)
        if result.ok:
            storage.mark_alert_delivered(row["id"], row["job_id"], result.message_id)
            report.delivered += 1
            # Telegram allows ~30 messages/second; stay far below that.
            sleeper(0.4)
            continue
        if result.skipped:
            report.skipped += 1
            report.errors.append(f"{notifier.name}: {result.skipped}")
            break  # nothing will be deliverable this run
        attempts = int(row["attempts"]) + 1
        give_up = not result.retryable or attempts >= max_attempts
        storage.mark_alert_failed(row["id"], result.error, give_up=give_up)
        report.failed += 1
        report.errors.append(f"{notifier.name}: {result.error}")
        if not result.retryable:
            continue
    return report


def build_notifier(settings, http: HttpClient, dry_run: bool) -> Notifier:
    """Console in dry-run mode; Telegram otherwise."""
    if dry_run or not settings.telegram_configured:
        return ConsoleNotifier()
    return TelegramNotifier(http, settings.telegram_bot_token, settings.telegram_chat_id)
