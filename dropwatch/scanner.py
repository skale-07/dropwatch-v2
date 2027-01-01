"""Scan orchestration.

One scan does, for each configured source:

1. read the repository's default branch and head commit (one cheap request;
   unchanged repositories are skipped entirely);
2. work out which configured feed paths changed since the last processed
   commit, using the commit list where it is available;
3. parse the changed feeds at the head commit, reconcile enrichment feeds;
4. diff the parsed records against the stored per-feed snapshot, so reordering,
   age counters and formatting churn produce nothing;
5. normalize, classify and deduplicate the new records into jobs;
6. verify alert candidates against the employer posting;
7. queue alerts for genuinely new, eligible, priority roles, and drain the
   outbox;
8. advance feed checkpoints — last, and only for feeds that got that far.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from .adapters import AdapterError, apply_enrichment, get_adapter
from .classification import Classifier
from .config import FeedConfig, Settings, SourceConfig
from .deduplication import Deduplicator
from .github_client import GitHubClient, TransportError
from .http import HttpClient
from .models import (
    Eligibility,
    Job,
    JobStatus,
    RawRecord,
    ScanMetrics,
    Term,
    VerificationStatus,
    utcnow_iso,
)
from .normalization import canonicalize_url, extract_ats, is_indirect_url
from .notifications import Notifier, drain_outbox, queue_alerts
from .pipeline import JobBuilder
from .storage import FeedState, Storage
from .verification import Verifier, apply_verification

log = logging.getLogger(__name__)


@dataclass
class FeedOutcome:
    source_id: str
    feed_path: str
    status: str = "ok"
    detail: str = ""
    head: str = ""
    records: int = 0
    new_records: int = 0
    candidates: int = 0
    seeded: bool = False

    @property
    def failed(self) -> bool:
        return self.status == "error"


@dataclass
class ScanResult:
    metrics: ScanMetrics
    feeds: list[FeedOutcome] = field(default_factory=list)
    new_jobs: list[Job] = field(default_factory=list)
    alert_jobs: list[Job] = field(default_factory=list)
    alerted_ids: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict:
        data = self.metrics.to_dict()
        data.update(
            {
                "feeds": [f.__dict__ for f in self.feeds],
                "new_jobs": [j.to_dict() for j in self.new_jobs],
                "alerts": [j.to_dict() for j in self.alert_jobs],
                "errors": list(self.errors),
                "notes": list(self.notes),
                "ok": self.ok,
            }
        )
        return data


class Scanner:
    """Runs one scan across every enabled source."""

    def __init__(
        self,
        settings: Settings,
        storage: Storage,
        client: GitHubClient,
        http: HttpClient,
        notifier: Notifier,
        dry_run: bool = True,
    ):
        self.settings = settings
        self.storage = storage
        self.client = client
        self.http = http
        self.notifier = notifier
        self.dry_run = dry_run
        self.builder = JobBuilder(
            settings.companies,
            Classifier(settings.classification),
            graduation_year=settings.graduation_year,
        )
        self.dedupe = Deduplicator(storage, alias_lookup=storage.get_alias)
        self.redirect_budget = 40
        self._pending_checkpoints: list[tuple[Any, list[tuple[str, str]]]] = []
        self.verifier = Verifier(
            http,
            storage,
            graduation_year=settings.graduation_year,
            ttl_hours=settings.verification_ttl_hours,
            budget=settings.verification_budget,
        )

    # -- public ------------------------------------------------------------

    def run(self, only_sources: Sequence[str] = ()) -> ScanResult:
        metrics = ScanMetrics(dry_run=self.dry_run)
        result = ScanResult(metrics=metrics)
        started = datetime.now(timezone.utc)

        wanted = {s.strip().lower() for s in only_sources if s.strip()}
        sources = [
            s
            for s in self.settings.sources.enabled()
            if not wanted or s.id.lower() in wanted
        ]
        if wanted and not sources:
            raise ValueError(
                "no enabled source matched: "
                + ", ".join(sorted(wanted))
                + "; configured: "
                + ", ".join(s.id for s in self.settings.sources.enabled())
            )

        for source in sources:
            try:
                self._scan_source(source, result)
            except TransportError as exc:
                metrics.feed_failures += 1
                result.errors.append(f"{source.id}: {exc}")
                log.error("%s: %s", source.id, exc)
                for feed in source.feeds:
                    self.storage.record_feed_failure(source.id, feed.path, str(exc))
                    result.feeds.append(
                        FeedOutcome(source.id, feed.path, status="error", detail=str(exc))
                    )

        self._notify(result)
        # Alerts are out; only now is it safe to advance the checkpoints.
        if not self.dry_run:
            self._commit_checkpoints(result)

        metrics.requests_issued = self.http.stats.requests
        metrics.bytes_downloaded = self.http.stats.bytes
        metrics.employer_pages_checked = self.verifier.checks_performed
        metrics.finished_at = utcnow_iso()
        metrics.duration_seconds = round(
            (datetime.now(timezone.utc) - started).total_seconds(), 2
        )
        result.notes.extend(self.client.notes)
        # A dry run is side-effect free: it records no history either.
        if not self.dry_run:
            self.storage.record_scan(result.to_dict(), ok=result.ok, dry_run=False)
            self.storage.trim_scans(500)
        return result

    # -- per source --------------------------------------------------------

    def _scan_source(self, source: SourceConfig, result: ScanResult) -> None:
        metrics = result.metrics
        stored_repo = self.storage.get_repo_state(source.repo)
        etag = stored_repo["etag"] if stored_repo else ""
        state = self.client.repo_state(source.repo, source.branch_hint, etag=etag)
        metrics.repos_checked += 1

        if state.unchanged and stored_repo:
            head = stored_repo["head_sha"]
            branch = stored_repo["default_branch"]
        else:
            head, branch = state.head_sha, state.default_branch

        primary_feeds = [f for f in source.feeds if f.is_primary or f.is_fallback]
        feed_states = {
            feed.path: self.storage.get_feed_state(source.id, feed.path)
            for feed in source.feeds
        }
        pending = [
            feed
            for feed in primary_feeds
            if feed_states[feed.path].last_commit != head
        ]
        if not pending:
            metrics.repos_skipped_unchanged += 1
            for feed in primary_feeds:
                result.feeds.append(
                    FeedOutcome(
                        source.id,
                        feed.path,
                        status="unchanged",
                        detail="no new commits",
                        head=head,
                    )
                )
            if not self.dry_run:
                self.storage.set_repo_state(source.repo, branch, head, state.etag or etag)
            return

        # Which of our paths actually changed? When the answer is unavailable
        # (first run, truncated compare, shallow mirror) every feed is read
        # and the record-level diff does the filtering instead.
        oldest = min(
            (feed_states[f.path].last_commit for f in pending if feed_states[f.path].last_commit),
            default="",
        )
        changed_paths: set[str] | None = None
        if oldest:
            try:
                changed_paths = self.client.changed_paths(source.repo, oldest, head)
            except TransportError as exc:
                log.info("%s: compare unavailable (%s); using snapshot diff", source.id, exc)
                changed_paths = None
            commits = self.client.commits_between(
                source.repo,
                branch,
                oldest,
                head,
                [f.path for f in pending],
                self.settings.max_commits_per_feed,
            )
            if commits:
                metrics.notes.append(
                    f"{source.id}: {len(commits)} commit(s) touched configured paths"
                )

        enrichment = self._load_enrichment(source, head, result)

        primary_ok = False
        for feed in sorted(pending, key=lambda f: 1 if f.is_fallback else 0):
            feed_state = feed_states[feed.path]
            if feed.is_fallback and primary_ok:
                result.feeds.append(
                    FeedOutcome(
                        source.id,
                        feed.path,
                        status="skipped",
                        detail="primary feed parsed; fallback not needed",
                        head=head,
                    )
                )
                continue
            if (
                changed_paths is not None
                and feed_state.last_commit
                and feed.path not in changed_paths
            ):
                # Path untouched: advance the checkpoint without parsing.
                if not self.dry_run:
                    feed_state.last_commit = head
                    feed_state.repo, feed_state.branch = source.repo, branch
                    feed_state.last_ok_at = utcnow_iso()
                    self.storage.save_feed_state(feed_state)
                result.feeds.append(
                    FeedOutcome(
                        source.id,
                        feed.path,
                        status="unchanged",
                        detail="path not touched by the new commits",
                        head=head,
                    )
                )
                continue
            parsed_ok = self._scan_feed(
                source, feed, feed_state, head, branch, enrichment, result
            )
            if parsed_ok and feed.is_primary:
                primary_ok = True

        if not self.dry_run:
            self.storage.set_repo_state(source.repo, branch, head, state.etag or etag)

    def _load_enrichment(
        self, source: SourceConfig, head: str, result: ScanResult
    ) -> dict:
        index: dict = {}
        adapter = get_adapter(source)
        for feed in source.feeds:
            if not feed.is_enrichment:
                continue
            text = self.client.read_file(source.repo, head, feed.path)
            if text is None:
                result.notes.append(f"{source.id}: enrichment feed missing: {feed.path}")
                continue
            result.metrics.files_parsed += 1
            try:
                index.update(adapter.enrich(feed, text))
            except (AdapterError, ValueError) as exc:
                result.notes.append(f"{source.id}: enrichment parse failed: {exc}")
        return index

    # -- per feed ----------------------------------------------------------

    def _scan_feed(
        self,
        source: SourceConfig,
        feed: FeedConfig,
        feed_state: FeedState,
        head: str,
        branch: str,
        enrichment: dict,
        result: ScanResult,
    ) -> bool:
        """Parse one feed. Returns True when records were produced."""
        metrics = result.metrics
        adapter = get_adapter(source)
        try:
            text = self.client.read_file(source.repo, head, feed.path)
        except TransportError as exc:
            self._fail_feed(source, feed, result, str(exc))
            return False
        if text is None:
            if feed.is_fallback:
                result.feeds.append(
                    FeedOutcome(source.id, feed.path, status="skipped", detail="fallback unused")
                )
                return False
            self._fail_feed(
                source, feed, result, f"path not found at {head[:10]} (renamed upstream?)"
            )
            return False

        metrics.files_parsed += 1
        try:
            parsed = adapter.parse(feed, text)
        except (AdapterError, ValueError) as exc:
            self._fail_feed(source, feed, result, f"parse failed: {exc}")
            return False

        records = parsed.records
        metrics.records_parsed += len(records)
        for record in records:
            apply_enrichment(record, enrichment)

        previous = self.storage.feed_fingerprints(source.id, feed.path)
        seeding = not feed_state.seeded or not previous
        baseline: set[str] = previous
        if seeding:
            baseline = self._seed_baseline(source, feed, adapter, branch, head, enrichment)

        current = {record.fingerprint(): record for record in records}
        new_records = [record for fp, record in current.items() if fp not in baseline]
        metrics.candidates_found += len(new_records)

        outcome = FeedOutcome(
            source.id,
            feed.path,
            head=head,
            records=len(records),
            new_records=len(new_records),
            seeded=seeding,
        )
        if seeding:
            outcome.detail = (
                f"baseline established from the last {self.settings.first_run_lookback_hours}h"
            )

        # Every parsed record is folded into the catalogue so the dashboard
        # shows the full picture; only the new ones can produce alerts.
        fingerprint_rows: list[tuple[str, str]] = []
        for fingerprint, record in current.items():
            job = self._ingest(record, source, feed, is_new_record=fingerprint not in baseline, result=result)
            fingerprint_rows.append((fingerprint, job.job_id if job else ""))

        outcome.candidates = len(
            [j for j in result.alert_jobs if source.repo in j.source_repositories]
        )
        result.feeds.append(outcome)

        if not self.dry_run:
            feed_state.repo = source.repo
            feed_state.branch = branch
            feed_state.last_commit = head
            feed_state.seeded = True
            feed_state.record_count = len(records)
            feed_state.last_ok_at = utcnow_iso()
            feed_state.last_error = ""
            feed_state.failures = 0
            # The checkpoint is held back until the run's alerts have been
            # delivered (see _commit_checkpoints): a run that dies in the
            # middle re-examines the same commits and loses nothing.
            self._pending_checkpoints.append((feed_state, fingerprint_rows))
        return bool(records)

    def _commit_checkpoints(self, result: ScanResult) -> None:
        for state, rows in self._pending_checkpoints:
            try:
                self.storage.commit_feed(state, rows)
            except Exception as exc:  # noqa: BLE001 - reported, never fatal
                result.errors.append(
                    f"{state.source_id}/{state.feed_path}: checkpoint failed: {exc}"
                )
        self._pending_checkpoints.clear()

    def _seed_baseline(
        self,
        source: SourceConfig,
        feed: FeedConfig,
        adapter,
        branch: str,
        head: str,
        enrichment: dict,
    ) -> set[str]:
        """Fingerprints as of the first-run cutoff.

        Everything already listed at that commit counts as history and never
        produces an alert; anything added after it is genuinely new.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(
            hours=max(0, self.settings.first_run_lookback_hours)
        )
        try:
            ref = self.client.commit_before(source.repo, branch, cutoff.isoformat())
        except TransportError:
            ref = ""
        if not ref or ref == head:
            ref = ref or head
        text = None
        try:
            text = self.client.read_file(source.repo, ref, feed.path)
        except TransportError:
            text = None
        if text is None:
            # Without a historical snapshot, treat the whole current file as
            # history. That is the conservative choice: no alert flood.
            text = self.client.read_file(source.repo, head, feed.path) or ""
        try:
            records = adapter.parse(feed, text).records
        except (AdapterError, ValueError):
            return set()
        for record in records:
            apply_enrichment(record, enrichment)
        return {record.fingerprint() for record in records}

    def _fail_feed(
        self, source: SourceConfig, feed: FeedConfig, result: ScanResult, detail: str
    ) -> None:
        result.metrics.feed_failures += 1
        result.errors.append(f"{source.id}/{feed.path}: {detail}")
        self.storage.record_feed_failure(source.id, feed.path, detail)
        result.feeds.append(
            FeedOutcome(source.id, feed.path, status="error", detail=detail)
        )

    # -- record ingestion --------------------------------------------------

    def _ingest(
        self,
        record: RawRecord,
        source: SourceConfig,
        feed: FeedConfig,
        is_new_record: bool,
        result: ScanResult,
    ) -> Job | None:
        built = self.builder.build(record, source, feed)
        if not built.kept or built.job is None:
            return None
        job = built.job

        # Aggregator short links hide the employer's requisition id, which is
        # our strongest identity. Resolve them for candidates only, and cache
        # the result so each short link is followed at most once, ever.
        if is_new_record and job.priority and job.term.is_target:
            self._resolve_apply_url(job)

        outcome = self.dedupe.resolve(job)
        if not outcome.is_new:
            result.metrics.duplicates_excluded += 1
        merged = outcome.job

        # A record new to this feed can alert even when the job is already on
        # file: it may have been stored by an interrupted run, or first seen
        # without enough evidence to qualify. The alert ledger is what stops a
        # second notification, not the job's novelty.
        should_alert = (
            is_new_record
            and self._alert_candidate(merged)
            and not self.storage.alert_sent(merged.job_id)
            and merged.job_id not in result.alerted_ids
        )
        if should_alert and self.settings.verification_enabled:
            merged = self._verify(merged, result)
            should_alert = self._alert_candidate(merged, post_verification=True)

        if outcome.is_new:
            result.new_jobs.append(merged)
        if merged.term is Term.UNKNOWN and self._would_alert_but_for_term(merged):
            if not self.dry_run:
                self.storage.add_pending_review(
                    merged.job_id, "recruiting cycle not established"
                )
        if should_alert:
            result.alert_jobs.append(merged)
            result.alerted_ids.add(merged.job_id)

        if not self.dry_run:
            self.dedupe.persist(outcome if outcome.is_new else _with_job(outcome, merged))
        return merged

    def _resolve_apply_url(self, job: Job) -> None:
        url = job.canonical_apply_url
        if not url or not is_indirect_url(url):
            return
        resolved = self.storage.get_alias(url)
        if not resolved:
            if self.redirect_budget <= 0:
                return
            self.redirect_budget -= 1
            try:
                resolved = canonicalize_url(self.http.resolve_redirect(url))
            except Exception as exc:  # noqa: BLE001 - never fail a scan on this
                log.info("could not resolve %s (%s)", url, exc)
                return
            if resolved and resolved != url and not self.dry_run:
                self.storage.set_alias(url, resolved)
        if not resolved or resolved == url or is_indirect_url(resolved):
            return
        ats, employer_job_id = extract_ats(resolved)
        job.source_urls = [u for u in job.source_urls if u] or [job.apply_url]
        if url not in job.source_urls:
            job.source_urls.append(url)
        job.apply_url = resolved
        job.canonical_apply_url = resolved
        if employer_job_id:
            job.ats, job.employer_job_id = ats, employer_job_id
        job.job_id = job.compute_job_id()
        job.notes.append(f"resolved aggregator link to {resolved}")

    def _verify(self, job: Job, result: ScanResult) -> Job:
        verification = self.verifier.verify(job)
        if verification.status is VerificationStatus.UNREACHABLE:
            result.notes.append(
                f"{job.company} — {job.title}: employer page unreachable; "
                "alerting with a verification caveat"
            )
        return apply_verification(job, verification)

    def _alert_candidate(self, job: Job, post_verification: bool = False) -> bool:
        if job.status is not JobStatus.ACTIVE:
            return False
        if not job.canonical_apply_url:
            # An alert exists to hand over a link. A listing parsed without
            # one is a parsing fault or a feed's own bookkeeping row, so it
            # stays on the dashboard for review and is never announced.
            return False
        if not job.term.is_target:
            return False
        if job.eligibility is Eligibility.INELIGIBLE:
            return False
        if job.country == "non-US":
            return False
        if job.priority:
            return True
        return self.settings.alert_all_fall_roles and job.term is Term.FALL_2027

    def _would_alert_but_for_term(self, job: Job) -> bool:
        return (
            job.status is JobStatus.ACTIVE
            and job.eligibility is not Eligibility.INELIGIBLE
            and (job.priority or self.settings.alert_all_fall_roles)
        )

    # -- notification ------------------------------------------------------

    def _notify(self, result: ScanResult) -> None:
        if not result.alert_jobs and not self.storage.pending_alerts(limit=1):
            return
        if self.dry_run:
            # Render the messages so a dry run shows exactly what would be
            # sent, but queue nothing and deliver nothing.
            from .notifications import render_alert

            for job in result.alert_jobs:
                self.notifier.send(
                    render_alert(
                        job, dashboard_url=self.settings.dashboard_url, dry_run=True
                    )
                )
            result.metrics.alerts_queued = len(result.alert_jobs)
            return

        ordered = sorted(result.alert_jobs, key=lambda j: (j.term.rank, j.company.lower()))
        result.metrics.alerts_queued = queue_alerts(
            self.storage, ordered, dashboard_url=self.settings.dashboard_url
        )
        report = drain_outbox(self.storage, self.notifier)
        result.metrics.alerts_delivered = report.delivered
        # Reflect delivery on the in-memory jobs so the report is accurate.
        for job in result.alert_jobs:
            stored = self.storage.get_job(job.job_id)
            if stored is not None:
                job.alert_sent_at = stored.alert_sent_at
        for error in report.errors:
            result.notes.append(f"notification: {error}")
        if report.failed and not report.delivered:
            result.errors.extend(report.errors)


def _with_job(outcome, job: Job):
    outcome.job = job
    return outcome
