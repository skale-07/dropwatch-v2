"""Scan orchestration: fetch, diff, parse, filter, dedupe, notify, persist."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Sequence

from .config import Config, SourceConfig
from .gitsource import GitError, GitMirror
from .matching import ListingFilter
from .models import Listing, Match, ScanReport, SourceResult, utc_now_iso
from .notify import DeliveryResult, deliver
from .parsers import ParseError, parser_for_path
from .state import StateStore

log = logging.getLogger(__name__)


@dataclass
class SourceScan:
    """New listings found in a source, plus the cursor to persist."""

    result: SourceResult
    new_listings: list[Listing]
    head: str
    listing_count: int
    seeded_only: bool = False


def _mirror_for(config: Config, source: SourceConfig) -> GitMirror:
    return GitMirror(
        repo_url=source.url,
        branch=source.branch,
        path=config.cache_dir / source.slug,
    )


def _parse_revision(
    source: SourceConfig, mirror: GitMirror, revision: str
) -> tuple[list[Listing], str]:
    """Parse the first listing path that exists at ``revision``.

    Returns ``(listings, path_used)``. An empty path means no listing file was
    found at that revision.
    """
    for path in source.listing_paths:
        text = mirror.read_file(revision, path)
        if text is None:
            continue
        parser = parser_for_path(path)
        listings = parser(source.name, text)
        if listings:
            return listings, path
        # An empty parse of an existing file is still authoritative.
        return [], path
    return [], ""


def scan_source(
    config: Config,
    source: SourceConfig,
    state: StateStore,
    mirror: GitMirror | None = None,
) -> SourceScan:
    """Process one source incrementally, from its stored cursor to HEAD."""
    result = SourceResult(source=source.name)
    mirror = mirror or _mirror_for(config, source)
    cursor = state.get_cursor(source.name)
    result.from_commit = cursor.last_commit

    try:
        mirror.ensure()
        head = mirror.head()
    except GitError as exc:
        result.error = str(exc)
        return SourceScan(result=result, new_listings=[], head="", listing_count=0)

    result.to_commit = head

    if cursor.last_commit == head:
        result.skipped = "no new commits"
        return SourceScan(
            result=result,
            new_listings=[],
            head=head,
            listing_count=cursor.listing_count,
        )

    try:
        head_listings, path_used = _parse_revision(source, mirror, head)
    except (GitError, ParseError) as exc:
        result.error = str(exc)
        return SourceScan(result=result, new_listings=[], head="", listing_count=0)

    if not path_used:
        result.error = (
            f"none of the configured listing paths exist at {head[:10]}: "
            + ", ".join(source.listing_paths)
        )
        return SourceScan(result=result, new_listings=[], head="", listing_count=0)

    result.listings_seen = len(head_listings)

    # Commit-by-commit walk so that each new listing is attributed to the
    # commit that introduced it. The walk is bounded; when the gap is larger
    # than the bound (or the old commit is outside the shallow mirror), we fall
    # back to comparing the cursor revision against HEAD directly.
    commits = mirror.commits_between(
        cursor.last_commit, head, source.max_commits_per_run
    )
    result.commits_examined = len(commits)

    baseline_known = bool(cursor.last_commit) and mirror.has_commit(cursor.last_commit)
    seeding = not cursor.seeded or not baseline_known

    if seeding and source.seed_without_notifying and not cursor.seeded:
        # First ever run for this source: record the baseline only.
        return SourceScan(
            result=result,
            new_listings=[],
            head=head,
            listing_count=len(head_listings),
            seeded_only=True,
        )

    previous_fingerprints: set[str] = set()
    if baseline_known:
        try:
            base_listings, _ = _parse_revision(source, mirror, cursor.last_commit)
            previous_fingerprints = {listing.fingerprint for listing in base_listings}
        except (GitError, ParseError) as exc:
            log.warning("%s: baseline parse failed (%s); using ledger only", source.name, exc)

    new_listings: list[Listing] = []
    attributed: dict[str, Listing] = {}

    if commits and baseline_known and len(commits) < source.max_commits_per_run:
        seen_fps = set(previous_fingerprints)
        previous_rev = cursor.last_commit
        for commit in commits:
            touched = mirror.changed_paths(previous_rev, commit.sha)
            previous_rev = commit.sha
            if path_used not in touched:
                continue
            try:
                listings, _ = _parse_revision(source, mirror, commit.sha)
            except (GitError, ParseError) as exc:
                log.warning("%s: commit %s unreadable (%s)", source.name, commit.sha[:10], exc)
                continue
            for listing in listings:
                fp = listing.fingerprint
                if fp in seen_fps:
                    continue
                seen_fps.add(fp)
                attributed[fp] = listing.with_commit(commit.sha, commit.timestamp)
        new_listings = list(attributed.values())
    else:
        # Endpoint diff: everything at HEAD that was not in the baseline.
        for listing in head_listings:
            if listing.fingerprint not in previous_fingerprints:
                new_listings.append(listing.with_commit(head))

    result.new_listings = len(new_listings)
    return SourceScan(
        result=result,
        new_listings=new_listings,
        head=head,
        listing_count=len(head_listings),
    )


def run_scan(
    config: Config,
    state: StateStore,
    dry_run: bool = True,
    only_sources: Sequence[str] = (),
    skip_notify: bool = False,
    force_notify_known: bool = False,
    sleeper=time.sleep,
    poster=None,
) -> tuple[ScanReport, list[DeliveryResult]]:
    """Run one full scan across every enabled source.

    In ``dry_run`` mode nothing is delivered, and neither the dedupe ledger nor
    the source cursors are advanced, so a dry run can be repeated and compared.
    """
    report = ScanReport(started_at=utc_now_iso(), dry_run=dry_run)
    listing_filter = ListingFilter(config.filters)

    wanted = {s.strip().lower() for s in only_sources if s.strip()}
    sources = [
        s
        for s in config.enabled_sources()
        if not wanted or s.name.lower() in wanted or s.slug in wanted
    ]
    if wanted and not sources:
        raise ValueError(
            "no enabled source matched --source "
            + ", ".join(sorted(wanted))
            + "; configured: "
            + ", ".join(s.name for s in config.enabled_sources())
        )

    pending: list[Match] = []
    cursor_updates: list[tuple[str, str, int]] = []

    for source in sources:
        scan = scan_source(config, source, state)
        report.sources.append(scan.result)
        if scan.result.error:
            log.error("%s: %s", source.name, scan.result.error)
            continue
        if scan.head:
            cursor_updates.append((source.name, scan.head, scan.listing_count))
        if scan.seeded_only:
            scan.result.skipped = (
                f"baseline recorded at {scan.head[:10]} "
                f"({scan.listing_count} listings); notifications start next run"
            )
            continue

        matches = listing_filter.apply(scan.new_listings)
        if not force_notify_known and matches:
            fingerprints = [m.listing.fingerprint for m in matches]
            known = state.known_fingerprints(fingerprints)
            deduped = [m for m in matches if m.listing.fingerprint not in known]
            report.suppressed_duplicates += len(matches) - len(deduped)
            matches = deduped
        scan.result.matches = matches
        pending.extend(matches)

    deliveries: list[DeliveryResult] = []
    notifiers = config.enabled_notifiers()
    if skip_notify:
        log.info("notifications skipped (--no-notify)")
    elif not notifiers:
        log.warning("no notifiers configured; matches were not delivered")
    elif pending or dry_run:
        deliveries = deliver(
            notifiers, pending, dry_run=dry_run, sleeper=sleeper, poster=poster
        )
        for delivery in deliveries:
            if delivery.ok:
                if not delivery.skipped:
                    report.notified += len(delivery.sent_fingerprints)
            else:
                message = delivery.error or delivery.skipped
                report.notification_errors.append(f"{delivery.notifier}: {message}")

    delivered_live = any(d.ok and not d.skipped for d in deliveries)

    if not dry_run:
        # Persist the ledger before cursors: a crash then re-notifies nothing
        # and simply re-examines the same commit range next run.
        if pending:
            state.record_seen([m.listing for m in pending], notified=delivered_live)
        for source_name, head, count in cursor_updates:
            state.set_cursor(source_name, head, listing_count=count, seeded=True)
        state.prune(config.dedupe_ttl_days)

    report.finished_at = utc_now_iso()
    if not dry_run:
        state.record_scan(report)
        state.trim_history(config.history_limit)
    return report, deliveries
