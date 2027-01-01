"""Command line entry point for dropwatch.

    dropwatch scan --dry-run          # scan, show what would be delivered
    dropwatch scan --live             # scan and deliver for real
    dropwatch sources                 # list configured sources and cursors
    dropwatch history --limit 10      # recent scan history
    dropwatch state --stats           # ledger statistics
    dropwatch check                   # validate config and environment
    dropwatch reset --source NAME     # drop a source's cursor (re-seed)

Exit codes: 0 success, 1 runtime failure (scan/source/delivery error),
2 configuration or usage error.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Sequence

from . import __version__
from .config import Config, ConfigError, load_config
from .matching import ListingFilter
from .models import ScanReport
from .notify import DeliveryResult, render_text
from .scanner import run_scan
from .state import StateStore, open_state

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2

log = logging.getLogger("dropwatch")


# ---------------------------------------------------------------- helpers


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
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )


def _fmt_ts(value: int | None) -> str:
    if not value:
        return "never"
    return (
        datetime.fromtimestamp(int(value), tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
    )


def _print_report(report: ScanReport, deliveries: Sequence[DeliveryResult]) -> None:
    mode = "DRY RUN" if report.dry_run else "LIVE"
    print(f"dropwatch scan [{mode}]  {report.started_at} -> {report.finished_at}")
    print("")
    for source in report.sources:
        status = "ok"
        if source.error:
            status = f"ERROR: {source.error}"
        elif source.skipped:
            status = f"skipped: {source.skipped}"
        print(f"  {source.source}")
        print(
            f"    commits {source.from_commit[:10] or '(none)'} -> "
            f"{source.to_commit[:10] or '(none)'}"
            f" | examined {source.commits_examined}"
            f" | listings {source.listings_seen}"
            f" | new {source.new_listings}"
            f" | matched {len(source.matches)}"
        )
        print(f"    status: {status}")
    print("")
    print(
        f"  matched {len(report.matches)} | duplicates suppressed "
        f"{report.suppressed_duplicates} | notified {report.notified}"
    )
    for delivery in deliveries:
        state = "sent" if delivery.ok and not delivery.skipped else (
            "skipped" if delivery.skipped else "FAILED"
        )
        detail = delivery.skipped or delivery.error or (
            f"HTTP {delivery.status}" if delivery.status else ""
        )
        print(
            f"  notifier {delivery.notifier}: {state} "
            f"(attempts={delivery.attempts}) {detail}".rstrip()
        )
    if report.notification_errors:
        print("")
        for err in report.notification_errors:
            print(f"  notification error: {err}")
    if report.matches:
        print("")
        print(render_text(report.matches, dry_run=report.dry_run, limit=50))


def _open_state(config: Config) -> StateStore:
    return open_state(config.db_path)


# ---------------------------------------------------------------- commands


def cmd_scan(args: argparse.Namespace, config: Config) -> int:
    dry_run = not args.live
    suppress_console = False
    if args.json:
        # Keep stdout parseable: the console notifier would interleave its
        # digest with the JSON report.
        kept = tuple(n for n in config.notifiers if n.kind != "stdout")
        suppress_console = len(kept) != len(config.notifiers)
        config.notifiers = kept
    if args.live and os.environ.get("DROPWATCH_ALLOW_LIVE", "").lower() in {
        "0",
        "false",
        "no",
    }:
        print(
            "refusing --live: DROPWATCH_ALLOW_LIVE is set to a false value.",
            file=sys.stderr,
        )
        return EXIT_CONFIG

    with _open_state(config) as state:
        if args.live and not args.force and state.last_successful_scan() is None:
            print(
                "refusing --live: no successful scan is recorded in state. Run a "
                "dry run first (`dropwatch scan --dry-run`), or pass --force.",
                file=sys.stderr,
            )
            return EXIT_CONFIG
        try:
            report, deliveries = run_scan(
                config,
                state,
                dry_run=dry_run,
                only_sources=args.source or (),
                skip_notify=args.no_notify or (suppress_console and not config.notifiers),
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_CONFIG

        if dry_run and args.record_dry_run:
            state.record_scan(report)

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        _print_report(report, deliveries)

    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            json.dump(report.to_dict(), handle, indent=2)
        print(f"\nreport written to {args.output}")

    if not report.ok:
        return EXIT_FAILURE
    if args.fail_on_no_match and not report.matches:
        return EXIT_FAILURE
    return EXIT_OK


def cmd_sources(args: argparse.Namespace, config: Config) -> int:
    with _open_state(config) as state:
        rows = []
        for source in config.sources:
            cursor = state.get_cursor(source.name)
            rows.append(
                {
                    "name": source.name,
                    "repo": source.repo,
                    "branch": source.branch,
                    "enabled": source.enabled,
                    "listing_paths": list(source.listing_paths),
                    "last_commit": cursor.last_commit,
                    "last_scan_at": _fmt_ts(cursor.last_scan_at),
                    "seeded": cursor.seeded,
                    "listing_count": cursor.listing_count,
                }
            )
    if args.json:
        print(json.dumps(rows, indent=2))
        return EXIT_OK
    for row in rows:
        flag = "" if row["enabled"] else "  (disabled)"
        print(f"{row['name']}{flag}")
        print(f"  repo        : {row['repo']}@{row['branch']}")
        print(f"  paths       : {', '.join(row['listing_paths'])}")
        print(f"  last commit : {row['last_commit'][:12] or '(none)'}")
        print(f"  last scan   : {row['last_scan_at']}")
        print(f"  listings    : {row['listing_count']} (seeded={row['seeded']})")
    return EXIT_OK


def cmd_history(args: argparse.Namespace, config: Config) -> int:
    with _open_state(config) as state:
        rows = state.history(limit=args.limit)
    if args.json:
        print(json.dumps(rows, indent=2))
        return EXIT_OK
    if not rows:
        print("no scans recorded yet")
        return EXIT_OK
    print(f"{'id':>5}  {'started':25}  {'mode':8}  {'new':>5}  {'match':>5}  {'sent':>5}  ok")
    for row in rows:
        print(
            f"{row['id']:>5}  {row['started_at']:25}  "
            f"{'dry-run' if row['dry_run'] else 'live':8}  "
            f"{row['new_listings']:>5}  {row['matched']:>5}  {row['notified']:>5}  "
            f"{'yes' if row['ok'] else 'NO'}"
        )
    return EXIT_OK


def cmd_state(args: argparse.Namespace, config: Config) -> int:
    with _open_state(config) as state:
        stats = state.stats()
        if args.prune:
            removed = state.prune(config.dedupe_ttl_days)
            stats["pruned"] = removed
    stats["database"] = str(config.db_path)
    if args.json:
        print(json.dumps(stats, indent=2))
        return EXIT_OK
    for key, value in stats.items():
        print(f"{key:20}: {value}")
    return EXIT_OK


def cmd_reset(args: argparse.Namespace, config: Config) -> int:
    names = [s.strip() for s in (args.source or []) if s.strip()]
    if not names and not args.all:
        print("error: pass --source NAME (repeatable) or --all", file=sys.stderr)
        return EXIT_CONFIG
    targets = [s.name for s in config.sources] if args.all else names
    known = {s.name for s in config.sources}
    unknown = [t for t in targets if t not in known]
    if unknown:
        print(f"error: unknown source(s): {', '.join(unknown)}", file=sys.stderr)
        return EXIT_CONFIG
    with _open_state(config) as state:
        for name in targets:
            state.set_cursor(name, "", listing_count=0, seeded=False)
            print(f"reset cursor: {name}")
    return EXIT_OK


def cmd_check(args: argparse.Namespace, config: Config) -> int:
    problems: list[str] = []
    print(f"config            : {config.path}")
    print(f"state database    : {config.db_path}")
    print(f"repo cache        : {config.cache_dir}")
    print(f"sources enabled   : {len(config.enabled_sources())}/{len(config.sources)}")
    try:
        listing_filter = ListingFilter(config.filters)
        print(f"watchlist entries : {len(listing_filter.watchlist)}")
        if config.filters.match_all_employers:
            print("watchlist mode    : every employer (match_all_employers)")
    except ValueError as exc:
        problems.append(str(exc))

    if not config.enabled_notifiers():
        problems.append("no enabled notifiers: matches would have nowhere to go")
    for notifier in config.enabled_notifiers():
        if notifier.kind == "stdout":
            print(f"notifier {notifier.name:12}: stdout (always available)")
            continue
        value = notifier.resolved_url()
        if value:
            print(f"notifier {notifier.name:12}: {notifier.url_env} is set")
        else:
            print(f"notifier {notifier.name:12}: {notifier.url_env} is NOT set")
            problems.append(
                f"notifier {notifier.name}: environment variable "
                f"{notifier.url_env} is not set"
            )

    with _open_state(config) as state:
        stats = state.stats()
        last = state.last_successful_scan()
    print(f"ledger entries    : {stats['seen_listings']}")
    print(f"recorded scans    : {stats['scans']}")
    print(f"last good scan    : {last['started_at'] if last else 'none'}")

    if problems:
        print("")
        for problem in problems:
            print(f"problem: {problem}")
        return EXIT_FAILURE
    print("\nall checks passed")
    return EXIT_OK


# ---------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dropwatch",
        description=(
            "Watch GitHub internship-listing repositories and notify on newly "
            "posted roles from watched employers."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--version", action="version", version=f"dropwatch {__version__}")
    parser.add_argument(
        "-c",
        "--config",
        default=os.environ.get("DROPWATCH_CONFIG") or None,
        help="path to the config file (default: config/dropwatch.yml)",
    )
    parser.add_argument(
        "-v", "--verbose", action="count", default=0, help="repeat for debug logging"
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="errors only")
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("DROPWATCH_STATE_DIR") or None,
        help="override the state directory from the config",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="run one scan of every enabled source")
    mode = scan.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="default: parse and match but deliver nothing and persist nothing",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="deliver notifications and advance persistent state",
    )
    scan.add_argument(
        "--source",
        action="append",
        help="limit the scan to this source name (repeatable)",
    )
    scan.add_argument("--no-notify", action="store_true", help="skip delivery entirely")
    scan.add_argument(
        "--force",
        action="store_true",
        help="allow --live even when no successful dry run is on record",
    )
    scan.add_argument("--json", action="store_true", help="print the report as JSON")
    scan.add_argument("--output", help="also write the JSON report to this file")
    scan.add_argument(
        "--record-dry-run",
        action="store_true",
        help="record this dry run in scan history (off by default)",
    )
    scan.add_argument(
        "--fail-on-no-match",
        action="store_true",
        help="exit non-zero when the scan produced no matches (for testing)",
    )
    scan.set_defaults(func=cmd_scan)

    sources = sub.add_parser("sources", help="show configured sources and their cursors")
    sources.add_argument("--json", action="store_true")
    sources.set_defaults(func=cmd_sources)

    history = sub.add_parser("history", help="show recent scan history")
    history.add_argument("--limit", type=int, default=20)
    history.add_argument("--json", action="store_true")
    history.set_defaults(func=cmd_history)

    state_cmd = sub.add_parser("state", help="inspect or prune persistent state")
    state_cmd.add_argument("--stats", action="store_true", help="(default) show stats")
    state_cmd.add_argument(
        "--prune", action="store_true", help="drop ledger rows past dedupe_ttl_days"
    )
    state_cmd.add_argument("--json", action="store_true")
    state_cmd.set_defaults(func=cmd_state)

    reset = sub.add_parser("reset", help="clear a source cursor so it re-seeds")
    reset.add_argument("--source", action="append", help="source name (repeatable)")
    reset.add_argument("--all", action="store_true", help="reset every source")
    reset.set_defaults(func=cmd_reset)

    check = sub.add_parser("check", help="validate config, state and environment")
    check.set_defaults(func=cmd_check)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.verbose, args.quiet)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    if args.state_dir:
        from pathlib import Path

        config.state_dir = Path(args.state_dir)

    try:
        return int(args.func(args, config))
    except KeyboardInterrupt:  # pragma: no cover - interactive
        print("interrupted", file=sys.stderr)
        return EXIT_FAILURE


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
