"""dropwatch command line.

    python -m dropwatch scan                # one scan (dry run unless --live)
    python -m dropwatch scan --live         # deliver alerts, advance state
    python -m dropwatch sources --check     # verify every repo and feed path
    python -m dropwatch health              # per-feed health and state summary
    python -m dropwatch test-notification   # send a Telegram test message
    python -m dropwatch export              # rebuild the dashboard dataset
    python -m dropwatch jobs --term fall_2027 --priority
    python -m dropwatch history             # recent scans and their metrics
    python -m dropwatch outbox --retry      # drain queued notifications
    python -m dropwatch reset --source ID   # re-seed a source's baseline

Exit codes: 0 success, 1 runtime failure, 2 configuration or usage error.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .config import ConfigError, Settings, load_settings
from .export import write_dataset
from .markdown_export import write_markdown
from .github_client import TransportError, build_client
from .http import HttpClient
from .models import Term
from .notifications import (
    ConsoleNotifier,
    TelegramNotifier,
    drain_outbox,
    render_alert,
)
from .scanner import Scanner
from .storage import LockBusy, Storage, open_storage

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2

log = logging.getLogger("dropwatch")


# ----------------------------------------------------------------- plumbing


def _configure_logging(verbosity: int, quiet: bool) -> None:
    level = logging.WARNING
    if quiet:
        level = logging.ERROR
    elif verbosity >= 2:
        level = logging.DEBUG
    elif verbosity == 1:
        level = logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _http(settings: Settings) -> HttpClient:
    return HttpClient(
        user_agent=settings.sources.user_agent,
        timeout=settings.sources.timeout_seconds,
        max_bytes=settings.sources.max_bytes,
    )


def _storage(settings: Settings) -> Storage:
    return open_storage(settings.db_path)


def _print_scan(result, settings: Settings) -> None:
    metrics = result.metrics
    mode = "DRY RUN" if metrics.dry_run else "LIVE"
    print(f"dropwatch scan [{mode}]  {metrics.started_at} → {metrics.finished_at}")
    print("")
    for feed in result.feeds:
        flag = {"ok": "ok", "unchanged": "--", "skipped": "··", "error": "!!"}.get(
            feed.status, feed.status
        )
        detail = feed.detail or ""
        print(
            f"  [{flag}] {feed.source_id:14} {feed.feed_path:46} "
            f"records={feed.records:<6} new={feed.new_records:<5} {detail}"
        )
    print("")
    print(
        f"  repos checked {metrics.repos_checked} "
        f"(skipped unchanged {metrics.repos_skipped_unchanged}) | "
        f"files parsed {metrics.files_parsed} | records {metrics.records_parsed}"
    )
    print(
        f"  new records {metrics.candidates_found} | duplicates excluded "
        f"{metrics.duplicates_excluded} | employer pages checked "
        f"{metrics.employer_pages_checked}"
    )
    print(
        f"  alerts queued {metrics.alerts_queued} | delivered "
        f"{metrics.alerts_delivered} | feed failures {metrics.feed_failures}"
    )
    print(
        f"  requests {metrics.requests_issued} | downloaded "
        f"{metrics.bytes_downloaded / 1024:.0f} KiB | {metrics.duration_seconds:.1f}s"
    )
    if result.alert_jobs:
        print("")
        print(f"  {len(result.alert_jobs)} alert(s):")
        for job in result.alert_jobs:
            print(f"    • [{job.term.label}] {job.company} — {job.title}")
    for note in result.notes[:20]:
        print(f"  note: {note}")
    for error in result.errors:
        print(f"  error: {error}")


# ----------------------------------------------------------------- commands


def cmd_scan(args: argparse.Namespace, settings: Settings) -> int:
    dry_run = not args.live
    if args.live and os.environ.get("DROPWATCH_ALLOW_LIVE", "").lower() in {
        "0",
        "false",
        "no",
    }:
        print("refusing --live: DROPWATCH_ALLOW_LIVE disables it", file=sys.stderr)
        return EXIT_CONFIG

    settings.dry_run = dry_run
    if args.no_verify:
        settings.verification_enabled = False

    http = _http(settings)
    with _storage(settings) as storage:
        if args.live and not args.force and storage.last_successful_scan() is None:
            print(
                "refusing --live: no successful scan on record. Run "
                "`python -m dropwatch scan` (dry run) first, or pass --force.",
                file=sys.stderr,
            )
            return EXIT_CONFIG

        client = build_client(
            settings.transport, http, settings.mirror_dir, settings.github_token
        )
        notifier = (
            ConsoleNotifier()
            if dry_run or not settings.telegram_configured
            else TelegramNotifier(
                http, settings.telegram_bot_token, settings.telegram_chat_id
            )
        )
        if not dry_run and not settings.telegram_configured:
            print(
                "warning: Telegram is not configured; alerts will be printed, not sent",
                file=sys.stderr,
            )

        scanner = Scanner(settings, storage, client, http, notifier, dry_run=dry_run)
        try:
            with storage.lock("scan", ttl_seconds=args.lock_ttl):
                result = scanner.run(only_sources=args.source or ())
        except LockBusy as exc:
            print(f"another scan is running: {exc}", file=sys.stderr)
            return EXIT_FAILURE
        except (ValueError, TransportError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_CONFIG if isinstance(exc, ValueError) else EXIT_FAILURE

        if not dry_run or args.export:
            dataset = write_dataset(settings, storage)
            result.notes.append(
                f"dataset written: {dataset.path} ({dataset.jobs} jobs, "
                f"{dataset.bytes_written / 1024:.0f} KiB)"
            )

    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        _print_scan(result, settings)
    if args.output:
        Path(args.output).write_text(
            json.dumps(result.to_dict(), indent=2), encoding="utf-8"
        )
        print(f"\nreport written to {args.output}")
    return EXIT_OK if result.ok else EXIT_FAILURE


def cmd_sources(args: argparse.Namespace, settings: Settings) -> int:
    rows = []
    http = _http(settings)
    client = (
        build_client(settings.transport, http, settings.mirror_dir, settings.github_token)
        if args.check
        else None
    )
    with _storage(settings) as storage:
        for source in settings.sources.sources:
            entry = {
                "id": source.id,
                "repo": source.repo,
                "adapter": source.adapter,
                "branch_hint": source.branch_hint,
                "enabled": source.enabled,
                "feeds": [],
            }
            head = branch = ""
            error = ""
            if client:
                try:
                    state = client.repo_state(source.repo, source.branch_hint)
                    head, branch = state.head_sha, state.default_branch
                except TransportError as exc:
                    error = str(exc)
            entry["default_branch"] = branch
            entry["head"] = head[:10]
            entry["error"] = error
            for feed in source.feeds:
                feed_state = storage.get_feed_state(source.id, feed.path)
                present = None
                if client and head and not error:
                    try:
                        present = client.read_file(source.repo, head, feed.path) is not None
                    except TransportError as exc:
                        error = str(exc)
                        present = False
                entry["feeds"].append(
                    {
                        "path": feed.path,
                        "kind": feed.kind,
                        "role": feed.role,
                        "present": present,
                        "last_commit": feed_state.last_commit[:10],
                        "records": feed_state.record_count,
                        "last_ok": feed_state.last_ok_at,
                        "error": feed_state.last_error,
                    }
                )
            rows.append(entry)

    if args.json:
        print(json.dumps(rows, indent=2))
        return EXIT_OK

    problems = 0
    for entry in rows:
        flag = "" if entry["enabled"] else "  (disabled)"
        print(f"{entry['id']}{flag}  {entry['repo']}")
        if entry["error"]:
            print(f"    ERROR: {entry['error']}")
            problems += 1
        elif entry["default_branch"]:
            hint = entry["branch_hint"]
            note = "" if hint == entry["default_branch"] else f"  (config hint: {hint})"
            print(f"    default branch: {entry['default_branch']} @ {entry['head']}{note}")
        for feed in entry["feeds"]:
            mark = {True: "present", False: "MISSING", None: "-"}[feed["present"]]
            if feed["present"] is False:
                problems += 1
            print(
                f"    [{feed['role']:10}] {feed['path']:46} {mark:8} "
                f"records={feed['records']:<6} commit={feed['last_commit'] or '-'}"
                + (f"  error={feed['error']}" if feed["error"] else "")
            )
    print("")
    print(
        f"{len(rows)} repositories, "
        f"{sum(len(e['feeds']) for e in rows)} feed paths configured"
    )
    if problems:
        print(f"{problems} problem(s) found")
        return EXIT_FAILURE
    return EXIT_OK


def cmd_health(args: argparse.Namespace, settings: Settings) -> int:
    with _storage(settings) as storage:
        stats = storage.stats()
        feeds = storage.all_feed_states()
        last = storage.last_successful_scan()
        pending = storage.pending_alerts(limit=100)
    payload = {
        "state": stats,
        "telegram_configured": settings.telegram_configured,
        "github_token": bool(settings.github_token),
        "transport": settings.transport,
        "dry_run_default": settings.dry_run,
        "last_scan": (last or {}).get("finished_at", ""),
        "pending_notifications": len(pending),
        "feeds": [
            {
                "source": f.source_id,
                "path": f.feed_path,
                "commit": f.last_commit[:10],
                "records": f.record_count,
                "last_ok": f.last_ok_at,
                "failures": f.failures,
                "error": f.last_error,
            }
            for f in feeds
        ],
    }
    if args.json:
        print(json.dumps(payload, indent=2))
        return EXIT_OK

    print(f"database           : {stats['database']}")
    print(f"jobs               : {stats['jobs']} ({stats['active_jobs']} active)")
    print(f"  Fall 2027        : {stats['fall_2027']}")
    print(f"  Summer 2027      : {stats['summer_2027']}")
    print(f"  cycle unknown    : {stats['unknown_term']}")
    print(f"  priority company : {stats['priority_jobs']}")
    print(f"alerts sent        : {stats['alerts_sent']}  outbox={stats['outbox']}")
    print(f"pending review     : {stats['pending_review']}")
    print(f"telegram configured: {settings.telegram_configured}")
    print(f"last scan          : {(last or {}).get('finished_at', 'never')}")
    print("")
    unhealthy = 0
    for feed in feeds:
        status = "ok " if not feed.last_error else "ERR"
        if feed.last_error:
            unhealthy += 1
        print(
            f"  [{status}] {feed.source_id:14} {feed.feed_path:46} "
            f"records={feed.record_count:<6} commit={feed.last_commit[:10] or '-':10} "
            f"{feed.last_error}"
        )
    if not feeds:
        print("  (no feeds processed yet — run a scan)")
    return EXIT_FAILURE if unhealthy else EXIT_OK


def cmd_test_notification(args: argparse.Namespace, settings: Settings) -> int:
    from .models import Eligibility, Job, JobStatus, TermEvidence, VerificationStatus

    sample = Job(
        job_id="test",
        company="Palantir",
        title="Forward Deployed Software Engineer Intern",
        locations=["New York, NY"],
        term=Term.FALL_2027,
        term_evidence=TermEvidence.EMPLOYER_DESCRIPTION,
        canonical_apply_url="https://www.palantir.com/careers/",
        status=JobStatus.ACTIVE,
        eligibility=Eligibility.ELIGIBLE,
        eligibility_reason=(
            f"undergraduates eligible; graduation requirements compatible with "
            f"{settings.graduation_year}"
        ),
        verification_status=VerificationStatus.VERIFIED_OPEN,
        source_repositories=["dropwatch/test-message"],
        priority=True,
    )
    text = render_alert(sample, dashboard_url=settings.dashboard_url, dry_run=args.dry_run)
    if args.dry_run or not settings.telegram_configured:
        if not settings.telegram_configured and not args.dry_run:
            print(
                "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set; printing instead.",
                file=sys.stderr,
            )
        print(text)
        return EXIT_OK if args.dry_run or settings.telegram_configured else EXIT_FAILURE
    notifier = TelegramNotifier(
        _http(settings), settings.telegram_bot_token, settings.telegram_chat_id
    )
    result = notifier.send(text)
    if result.ok:
        print(f"sent to Telegram chat {settings.telegram_chat_id} (message {result.message_id})")
        return EXIT_OK
    print(f"delivery failed: {result.error or result.skipped}", file=sys.stderr)
    return EXIT_FAILURE


def cmd_export(args: argparse.Namespace, settings: Settings) -> int:
    with _storage(settings) as storage:
        if args.markdown:
            export = write_markdown(
                storage,
                directory=Path(args.output) if args.output else Path("."),
                dashboard_url=settings.dashboard_url,
            )
            print(
                f"{export.jobs} listings written to {export.path} and JOBS-ALL.md "
                f"({export.bytes_written / 1024:.0f} KiB)"
            )
            return EXIT_OK
        dataset = write_dataset(
            settings, storage, directory=Path(args.output) if args.output else None
        )
    print(f"{dataset.jobs} jobs written to {dataset.path} ({dataset.bytes_written / 1024:.0f} KiB)")
    return EXIT_OK


def cmd_jobs(args: argparse.Namespace, settings: Settings) -> int:
    with _storage(settings) as storage:
        jobs = list(storage.iter_jobs())
    if args.term:
        jobs = [j for j in jobs if j.term.value == args.term]
    if args.priority:
        jobs = [j for j in jobs if j.priority]
    if args.company:
        needle = args.company.lower()
        jobs = [j for j in jobs if needle in j.company.lower()]
    if args.active:
        jobs = [j for j in jobs if j.status.value == "active"]
    jobs.sort(key=lambda j: (j.term.rank, j.first_seen_at), reverse=False)
    jobs = jobs[: args.limit]
    if args.json:
        print(json.dumps([j.to_dict() for j in jobs], indent=2))
        return EXIT_OK
    for job in jobs:
        star = "★" if job.priority else " "
        print(f"{star} [{job.term.label:11}] {job.company[:28]:30} {job.title[:52]:54}")
        print(f"    {job.location_text[:60]:62} {job.canonical_apply_url[:70]}")
    print(f"\n{len(jobs)} job(s)")
    return EXIT_OK


def cmd_history(args: argparse.Namespace, settings: Settings) -> int:
    with _storage(settings) as storage:
        scans = storage.recent_scans(limit=args.limit)
    if args.json:
        print(json.dumps(scans, indent=2))
        return EXIT_OK
    if not scans:
        print("no scans recorded yet")
        return EXIT_OK
    print(f"{'id':>5}  {'started':21}  {'mode':8} {'new':>5} {'alerts':>7} {'reqs':>5} {'sec':>6}  ok")
    for scan in scans:
        metrics = scan["metrics"]
        print(
            f"{scan['id']:>5}  {scan['started_at'][:19]:21}  "
            f"{'dry-run' if scan['dry_run'] else 'live':8} "
            f"{metrics.get('candidates_found', 0):>5} "
            f"{metrics.get('alerts_delivered', 0):>7} "
            f"{metrics.get('requests_issued', 0):>5} "
            f"{metrics.get('duration_seconds', 0):>6.1f}  "
            f"{'yes' if scan['ok'] else 'NO'}"
        )
    return EXIT_OK


def cmd_outbox(args: argparse.Namespace, settings: Settings) -> int:
    with _storage(settings) as storage:
        if args.retry:
            if not settings.telegram_configured:
                print("Telegram is not configured", file=sys.stderr)
                return EXIT_CONFIG
            notifier = TelegramNotifier(
                _http(settings), settings.telegram_bot_token, settings.telegram_chat_id
            )
            report = drain_outbox(storage, notifier)
            print(f"delivered {report.delivered}, failed {report.failed}")
            for error in report.errors:
                print(f"  {error}")
            return EXIT_OK if report.ok else EXIT_FAILURE
        rows = storage.pending_alerts(limit=args.limit)
        counts = storage.outbox_counts()
    print(f"outbox: {counts or 'empty'}")
    for row in rows:
        payload = json.loads(row["payload"] or "{}")
        print(
            f"  #{row['id']} {payload.get('company', '?')} — {payload.get('title', '?')} "
            f"attempts={row['attempts']} {row['last_error'][:60]}"
        )
    return EXIT_OK


def cmd_reset(args: argparse.Namespace, settings: Settings) -> int:
    ids = {s.id for s in settings.sources.sources}
    targets = list(ids) if args.all else [s for s in (args.source or [])]
    unknown = [t for t in targets if t not in ids]
    if not targets:
        print("pass --source ID (repeatable) or --all", file=sys.stderr)
        return EXIT_CONFIG
    if unknown:
        print(f"unknown source(s): {', '.join(unknown)}", file=sys.stderr)
        return EXIT_CONFIG
    with _storage(settings) as storage:
        for source_id in targets:
            source = settings.sources.by_id(source_id)
            assert source is not None
            for feed in source.feeds:
                state = storage.get_feed_state(source_id, feed.path)
                state.last_commit = ""
                state.seeded = False
                state.record_count = 0
                storage.save_feed_state(state)
                storage.replace_feed_snapshot(source_id, feed.path, [])
            print(f"reset: {source_id} ({len(source.feeds)} feeds)")
    return EXIT_OK


# ------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dropwatch",
        description=(
            "Deterministic monitoring of GitHub internship repositories for "
            "Summer and Fall 2027 technical internships."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--version", action="version", version=f"dropwatch {__version__}")
    parser.add_argument("--config-dir", help="directory holding the YAML config files")
    parser.add_argument("--state-dir", help="directory holding the state database")
    parser.add_argument("-v", "--verbose", action="count", default=0)
    parser.add_argument("-q", "--quiet", action="store_true")

    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="run one scan")
    mode = scan.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="(default)")
    mode.add_argument("--live", action="store_true", help="deliver alerts and persist state")
    scan.add_argument("--source", action="append", help="limit to this source id (repeatable)")
    scan.add_argument("--force", action="store_true", help="allow --live with no prior scan")
    scan.add_argument("--no-verify", action="store_true", help="skip employer verification")
    scan.add_argument("--export", action="store_true", help="write the dataset even on a dry run")
    scan.add_argument("--json", action="store_true")
    scan.add_argument("--output", help="write the JSON report to this file")
    scan.add_argument("--lock-ttl", type=int, default=3600, help="scan lock lease, seconds")
    scan.set_defaults(func=cmd_scan)

    sources = sub.add_parser("sources", help="list sources; --check validates them upstream")
    sources.add_argument("--check", action="store_true", help="contact GitHub and verify paths")
    sources.add_argument("--json", action="store_true")
    sources.set_defaults(func=cmd_sources)

    health = sub.add_parser("health", help="feed health and state summary")
    health.add_argument("--json", action="store_true")
    health.set_defaults(func=cmd_health)

    test = sub.add_parser("test-notification", help="send a Telegram test message")
    test.add_argument("--dry-run", action="store_true", help="print instead of sending")
    test.set_defaults(func=cmd_test_notification)

    export = sub.add_parser("export", help="rebuild the dashboard dataset")
    export.add_argument("--output", help="output directory (default: frontend/data)")
    export.add_argument(
        "--markdown",
        action="store_true",
        help="write JOBS.md and JOBS-ALL.md instead (readable on GitHub)",
    )
    export.set_defaults(func=cmd_export)

    jobs = sub.add_parser("jobs", help="list stored jobs")
    jobs.add_argument("--term", choices=[t.value for t in Term])
    jobs.add_argument("--priority", action="store_true")
    jobs.add_argument("--company")
    jobs.add_argument("--active", action="store_true")
    jobs.add_argument("--limit", type=int, default=50)
    jobs.add_argument("--json", action="store_true")
    jobs.set_defaults(func=cmd_jobs)

    history = sub.add_parser("history", help="recent scans")
    history.add_argument("--limit", type=int, default=20)
    history.add_argument("--json", action="store_true")
    history.set_defaults(func=cmd_history)

    outbox = sub.add_parser("outbox", help="inspect or drain queued notifications")
    outbox.add_argument("--retry", action="store_true", help="attempt delivery now")
    outbox.add_argument("--limit", type=int, default=20)
    outbox.set_defaults(func=cmd_outbox)

    reset = sub.add_parser("reset", help="clear a source's checkpoint and snapshot")
    reset.add_argument("--source", action="append")
    reset.add_argument("--all", action="store_true")
    reset.set_defaults(func=cmd_reset)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.verbose, args.quiet)
    try:
        settings = load_settings(config_dir=args.config_dir, state_dir=args.state_dir)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    try:
        return int(args.func(args, settings))
    except KeyboardInterrupt:  # pragma: no cover
        print("interrupted", file=sys.stderr)
        return EXIT_FAILURE


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
