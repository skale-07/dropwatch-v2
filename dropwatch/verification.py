"""Employer-side verification of candidate roles (spec §11).

Verification runs only for newly discovered priority candidates and for
listings whose term or eligibility is ambiguous — never for the whole
catalogue on every scan. Results are cached with a TTL so an hourly scan
re-checks almost nothing.

A verification can say four things: the role is open and eligible, it is
open but eligibility is unclear, it is confirmed closed, or the employer
page could not be read. The last is never reported as "verified": a
temporary 403, a rate limit or a bot challenge is recorded as unreachable
and retried later.
"""

from __future__ import annotations

import html
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .http import HttpClient, HttpError
from .models import Eligibility, Job, JobStatus, TermEvidence, VerificationStatus
from .normalization import (
    clean_text,
    classify_degrees,
    detect_term,
    extract_graduation_years,
    infer_country,
    url_host,
)

log = logging.getLogger(__name__)

_TAG = re.compile(r"<(script|style)\b.*?</\1>", re.IGNORECASE | re.DOTALL)
_ANY_TAG = re.compile(r"<[^>]+>")

CLOSED_MARKERS = (
    "no longer accepting applications",
    "this job is no longer available",
    "position has been filled",
    "job posting has closed",
    "applications are closed",
    "this posting is closed",
    "req is closed",
    "no longer available",
)

BLOCKED_MARKERS = (
    "captcha",
    "are you a robot",
    "security check",
    "access denied",
    "request blocked",
    "enable javascript and cookies",
)


@dataclass
class VerificationResult:
    status: VerificationStatus
    eligibility: Eligibility
    reason: str = ""
    term_text: str = ""
    checked_at: str = ""
    from_cache: bool = False
    details: dict[str, str] = field(default_factory=dict)

    @property
    def verified(self) -> bool:
        return self.status in (
            VerificationStatus.VERIFIED_OPEN,
            VerificationStatus.VERIFIED_CLOSED,
        )


def strip_html(body: str, limit: int = 60000) -> str:
    text = _TAG.sub(" ", body[: limit * 2])
    text = _ANY_TAG.sub(" ", text)
    return clean_text(html.unescape(text))[:limit]


class Verifier:
    """Checks employer postings, preferring structured ATS endpoints."""

    def __init__(
        self,
        http: HttpClient,
        storage,
        graduation_year: int = 2029,
        ttl_hours: int = 72,
        budget: int = 25,
    ):
        self.http = http
        self.storage = storage
        self.graduation_year = graduation_year
        self.ttl_hours = ttl_hours
        self.budget = budget
        self.checks_performed = 0

    # -- cache -------------------------------------------------------------

    def _cache_key(self, job: Job) -> str:
        return job.canonical_apply_url or f"job:{job.job_id}"

    def _cached(self, job: Job) -> VerificationResult | None:
        entry = self.storage.get_verification(self._cache_key(job))
        if not entry:
            return None
        checked_at = entry.get("checked_at") or ""
        try:
            when = datetime.fromisoformat(checked_at)
        except ValueError:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - when > timedelta(hours=self.ttl_hours):
            return None
        return VerificationResult(
            status=VerificationStatus(entry["status"] or VerificationStatus.UNVERIFIED.value),
            eligibility=Eligibility(entry["eligibility"] or Eligibility.UNKNOWN.value),
            reason=entry.get("reason", ""),
            term_text=(entry.get("payload") or {}).get("term_text", ""),
            checked_at=checked_at,
            from_cache=True,
            details=(entry.get("payload") or {}).get("details", {}),
        )

    def _store(self, job: Job, result: VerificationResult) -> None:
        self.storage.set_verification(
            self._cache_key(job),
            result.status.value,
            result.eligibility.value,
            result.reason,
            {"term_text": result.term_text, "details": result.details},
        )

    # -- entry point -------------------------------------------------------

    def verify(self, job: Job, force: bool = False) -> VerificationResult:
        """Verify one job, using the cache unless ``force``."""
        if not force:
            cached = self._cached(job)
            if cached:
                return cached
        if self.checks_performed >= self.budget:
            return VerificationResult(
                VerificationStatus.SKIPPED,
                job.eligibility,
                reason="verification budget exhausted for this run",
            )
        url = job.canonical_apply_url or job.apply_url
        if not url:
            return VerificationResult(
                VerificationStatus.SKIPPED, job.eligibility, reason="no application URL"
            )

        self.checks_performed += 1
        structured = self._verify_structured(job, url)
        result = structured or self._verify_html(job, url)
        self._store(job, result)
        return result

    # -- structured ATS endpoints -----------------------------------------

    def _verify_structured(self, job: Job, url: str) -> VerificationResult | None:
        host = url_host(url)
        try:
            if job.ats == "greenhouse" and job.employer_job_id:
                return self._greenhouse(job, url)
            if job.ats == "lever" and job.employer_job_id:
                return self._lever(job, url)
        except HttpError as exc:
            log.info("structured verification failed for %s (%s); falling back", host, exc)
        except OSError as exc:  # DNS, TLS, timeouts: fall back to HTML
            log.info("structured verification errored for %s (%s)", host, exc)
        return None

    def _greenhouse(self, job: Job, url: str) -> VerificationResult | None:
        match = re.search(
            r"(?:job-boards|boards)\.greenhouse\.io/([^/]+)/jobs/(\d+)", url
        )
        board = match.group(1) if match else ""
        if not board:
            return None
        api = (
            f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/"
            f"{job.employer_job_id}?questions=false"
        )
        try:
            response = self.http.get(api, timeout=20)
        except HttpError as exc:
            if exc.status in (404, 410):
                return VerificationResult(
                    VerificationStatus.VERIFIED_CLOSED,
                    Eligibility.INELIGIBLE,
                    reason="Greenhouse reports the posting no longer exists",
                )
            raise
        try:
            payload = json.loads(response.text)
        except json.JSONDecodeError:
            return None
        content = strip_html(str(payload.get("content") or ""))
        title = clean_text(str(payload.get("title") or ""))
        location = clean_text(str((payload.get("location") or {}).get("name") or ""))
        return self._assess(job, f"{title} {location} {content}", location, "greenhouse")

    def _lever(self, job: Job, url: str) -> VerificationResult | None:
        match = re.search(r"lever\.co/([^/]+)/([0-9a-f-]{8,})", url)
        if not match:
            return None
        api = f"https://api.lever.co/v0/postings/{match.group(1)}/{match.group(2)}"
        try:
            response = self.http.get(api, timeout=20)
        except HttpError as exc:
            if exc.status in (404, 410):
                return VerificationResult(
                    VerificationStatus.VERIFIED_CLOSED,
                    Eligibility.INELIGIBLE,
                    reason="Lever reports the posting no longer exists",
                )
            raise
        try:
            payload = json.loads(response.text)
        except json.JSONDecodeError:
            return None
        if isinstance(payload, list):
            payload = payload[0] if payload else {}
        text = " ".join(
            [
                clean_text(str(payload.get("text") or "")),
                strip_html(str(payload.get("description") or "")),
                " ".join(
                    strip_html(str(item.get("content") or ""))
                    for item in payload.get("lists") or []
                    if isinstance(item, dict)
                ),
            ]
        )
        location = clean_text(
            str((payload.get("categories") or {}).get("location") or "")
        )
        return self._assess(job, f"{text} {location}", location, "lever")

    # -- HTML fallback -----------------------------------------------------

    def _verify_html(self, job: Job, url: str) -> VerificationResult:
        try:
            response = self.http.get(url, timeout=25)
        except OSError as exc:
            return VerificationResult(
                VerificationStatus.UNREACHABLE,
                job.eligibility,
                reason=f"employer page unreachable: {exc}",
            )
        except HttpError as exc:
            if exc.status in (404, 410):
                return VerificationResult(
                    VerificationStatus.VERIFIED_CLOSED,
                    Eligibility.INELIGIBLE,
                    reason=f"employer page returned HTTP {exc.status}",
                )
            return VerificationResult(
                VerificationStatus.UNREACHABLE,
                job.eligibility,
                reason=f"employer page unreachable: {exc}",
            )
        text = strip_html(response.text)
        lowered = text.lower()
        # A short page that plainly says the role is closed is still an answer.
        if any(marker in lowered for marker in CLOSED_MARKERS):
            return VerificationResult(
                VerificationStatus.VERIFIED_CLOSED,
                Eligibility.INELIGIBLE,
                reason="employer page says the posting is closed",
            )
        if any(marker in lowered for marker in BLOCKED_MARKERS) or len(text) < 200:
            return VerificationResult(
                VerificationStatus.UNREACHABLE,
                job.eligibility,
                reason="employer page served a bot challenge or an empty body",
            )
        return self._assess(job, text, "", url_host(url))

    # -- shared assessment -------------------------------------------------

    def _assess(
        self, job: Job, text: str, location_hint: str, source: str
    ) -> VerificationResult:
        lowered = text.lower()
        details = {"source": source}

        if any(marker in lowered for marker in CLOSED_MARKERS):
            return VerificationResult(
                VerificationStatus.VERIFIED_CLOSED,
                Eligibility.INELIGIBLE,
                reason="employer page says applications are closed",
                details=details,
            )

        term, term_detail = detect_term(text)
        degree_text, graduate_only = classify_degrees(text)
        years = extract_graduation_years(text)
        country = infer_country([location_hint]) if location_hint else job.country

        if graduate_only:
            return VerificationResult(
                VerificationStatus.VERIFIED_OPEN,
                Eligibility.INELIGIBLE,
                reason="employer posting requires an advanced degree",
                term_text=term_detail,
                details=details,
            )
        if years and self.graduation_year not in years:
            return VerificationResult(
                VerificationStatus.VERIFIED_OPEN,
                Eligibility.INELIGIBLE,
                reason=(
                    "employer posting requires graduation in "
                    + "/".join(str(y) for y in years)
                ),
                term_text=term_detail,
                details=details,
            )
        if country == "non-US":
            return VerificationResult(
                VerificationStatus.VERIFIED_OPEN,
                Eligibility.INELIGIBLE,
                reason="employer posting is outside the United States",
                term_text=term_detail,
                details=details,
            )

        reasons = []
        if term.is_target:
            reasons.append(f"employer posting names {term.label}")
        elif term.value == "other":
            return VerificationResult(
                VerificationStatus.VERIFIED_OPEN,
                Eligibility.INELIGIBLE,
                reason=f"employer posting names a different cycle ({term_detail})",
                term_text=term_detail,
                details=details,
            )
        if degree_text:
            details["degrees"] = degree_text
        if years:
            details["graduation_years"] = ", ".join(str(y) for y in years)

        eligible = Eligibility.ELIGIBLE if (term.is_target or years) else Eligibility.LIKELY_ELIGIBLE
        reasons.append(
            f"undergraduates eligible; graduation requirements compatible with "
            f"{self.graduation_year}"
            if not years
            else f"graduation year {self.graduation_year} is within the stated window"
        )
        return VerificationResult(
            VerificationStatus.VERIFIED_OPEN,
            eligible,
            reason="; ".join(reasons),
            term_text=term_detail,
            details=details,
        )


def apply_verification(job: Job, result: VerificationResult) -> Job:
    """Fold a verification result back into the job record."""
    job.verification_status = result.status
    job.last_verified_at = result.checked_at or job.last_verified_at
    if result.status is VerificationStatus.VERIFIED_CLOSED:
        job.status = JobStatus.CLOSED
    if result.eligibility is not Eligibility.UNKNOWN:
        job.eligibility = result.eligibility
        job.eligibility_reason = result.reason
    if result.term_text:
        term, detail = detect_term(result.term_text)
        if term.is_target and term is not job.term:
            job.term = term
            job.term_evidence = TermEvidence.EMPLOYER_DESCRIPTION
            job.term_detail = detail
    return job
