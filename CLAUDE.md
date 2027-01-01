# CLAUDE.md — dropwatch-v2

Guidance for Claude Code (and humans) working in this repository.

## What this project is

`dropwatch` watches GitHub internship-listing repositories and notifies on
newly posted roles from watched employers. It runs hourly in GitHub Actions
and as a standalone CLI.

**It is a deterministic Python program. It must stay that way.**

## Hard rules

1. **No LLM calls in the scanner.** Nothing under `dropwatch/` may call
   Claude, OpenAI or any other model API, at runtime or at install time. The
   hourly job must work with no API keys beyond the notification webhook.
2. **No credentials in the repository.** Endpoints and tokens are read from
   environment variables named in the config (`url_env`, `header_env`).
   `config.py` actively rejects configs containing `url`, `token`, `secret`,
   `password` or `webhook_url` keys — do not relax that check.
3. **Dry run is side-effect free.** `run_scan(dry_run=True)` must never
   deliver a notification, advance a cursor, or write the dedupe ledger. Two
   consecutive dry runs must produce identical reports.
4. **Live delivery is gated.** The CLI refuses `--live` without a successful
   scan in history (`--force` overrides). Scheduled workflow runs stay in
   dry-run mode until the repository variable `DROPWATCH_LIVE=true`. Never
   remove a gate to make a run "just work".
5. **Never announce the same listing twice.** Every change to fingerprinting,
   diffing or ledger writes must keep that invariant, and must be covered by a
   test in `tests/test_scanner.py`.
6. **Keep the dependency surface tiny.** Runtime dependencies: PyYAML only.
   HTTP uses `urllib`; git access shells out to `git`. Adding a runtime
   dependency needs a real reason.
7. **Tests must not touch the network.** Fixtures build real local git
   repositories (`tests/conftest.py`); HTTP is injected as a `poster`
   callable. Keep it that way — CI has no secrets.

## Architecture

```
cli.py        argument parsing, commands, human/JSON output, exit codes
config.py     load + validate YAML/JSON; credential hygiene
gitsource.py  bare git mirrors: clone/fetch, commit walk, read blob at revision
parsers.py    listings.json parser; README HTML/pipe table parser
models.py     Listing / Match / SourceResult / ScanReport; fingerprints
matching.py   Watchlist (exact / prefix / regex) + listing filters
state.py      SQLite: source cursors, dedupe ledger, scan history
notify.py     render digests; deliver with bounded retry + jittered backoff
scanner.py    orchestration: fetch -> diff -> parse -> filter -> dedupe -> notify -> persist
```

Data flow for one source, per run:

1. `GitMirror.ensure()` clones (first run) or fetches the configured branch
   into `state/repos/<slug>`.
2. `HEAD == cursor.last_commit` → `skipped: no new commits`, nothing else runs.
3. Parse the first existing `listing_paths` entry at `HEAD`.
4. If the source has never been seeded → record the baseline, notify nothing.
5. Walk `cursor..HEAD` (bounded by `max_commits_per_run`), parsing only at
   commits that touched the listing path, attributing each new fingerprint to
   the commit that introduced it. If the walk is capped or the cursor commit
   is outside the mirror, fall back to a single endpoint diff against `HEAD`.
6. Filter through the watchlist, then drop fingerprints already in the ledger.
7. Deliver to every enabled notifier.
8. On a live run only: write the ledger, advance cursors, prune, record
   history.

Ordering in step 8 is deliberate: **ledger before cursors**. A crash between
them re-examines the same commit range next run and finds nothing new, which
is safe. The reverse order would lose listings.

## State model (`state/dropwatch.sqlite3`)

| Table | Purpose |
| --- | --- |
| `source_cursor` | per-source `last_commit`, `seeded`, `listing_count`, `last_scan_at` |
| `seen_listing` | dedupe ledger keyed by fingerprint; `notified_at` records delivery |
| `scan_history` | one row per recorded scan, with the full JSON report |
| `meta` | schema version |

`SCHEMA_VERSION` is in `state.py`. **Schema changes must be additive** (new
tables, or columns with defaults) and applied in `StateStore._migrate`, which
runs on every open. Deployed state databases are restored from an Actions
cache and cannot be migrated by hand — a destructive change means everyone
re-seeds and loses dedupe history.

Fingerprint rules (`Listing.fingerprint`):
* upstream `id` present → `sha256(source|id:<id>)`
* otherwise → hash of source, normalized company, lowercased title, url,
  sorted locations

Changing either rule invalidates every stored fingerprint and causes a
one-time re-announcement storm. Don't, unless you also bump the schema and
say so in the PR.

## Maintenance rules

* **Adding a source**: add an entry to `config/dropwatch.yml` and
  `config/dropwatch.example.yml`. Verify the branch with
  `git ls-remote --heads https://github.com/<owner>/<repo>` — several of these
  repositories publish to `dev`, not `main`. Then `dropwatch scan --dry-run
  --source <name>` twice before enabling.
* **Upstream changes its format**: extend `parsers.py` and add a fixture-based
  test in `tests/test_parsers.py`. Never "fix" parsing by loosening filters.
* **Adding a notifier kind**: extend `NotifierConfig`/`Notifier`, keep the
  retry semantics (`RETRY_STATUS`, jittered backoff), and read the endpoint
  from an environment variable.
* **Changing the filters**: every new filter needs a test in
  `tests/test_matching.py` asserting both the keep and the drop case.
* **Before any commit**: `python -m pytest` and `dropwatch scan --dry-run`
  must both pass. Do not commit `state/` (it is git-ignored).
* **Workflow edits**: keep `concurrency: dropwatch-scan`, the cache
  restore/save pair, and the "refuse live when check failed" step. Scheduled
  runs must remain dry-run-by-default.

## Known limits

* The mirror is shallow (`fetch_depth=400`). A source silent for longer than
  that window, or a force-push upstream, drops to the endpoint-diff path —
  correct, but without per-commit attribution.
* Actions caches are evicted after 7 days without a hit and capped at 10 GB
  per repository; the `state/repos` mirrors dominate that size. If the cache
  is lost, the next run re-seeds and notifies nothing.
* README parsing is best-effort; `listings.json` is authoritative wherever a
  source publishes one, and is listed first in `listing_paths` for that reason.
* `scan --json` suppresses the `stdout` notifier so its output stays
  parseable. Keep that behaviour if you add output formats.
