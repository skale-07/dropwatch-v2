# dropwatch-v2

Hourly monitoring of Summer/Fall 2027 tech-internship listing repositories on
GitHub, with employer watchlists, incremental commit-diff processing,
cross-run deduplication, and retrying notification delivery.

`dropwatch` is a plain Python CLI. It makes **no LLM API calls** (no Claude, no
OpenAI, nothing) and needs **no GitHub token** for public sources: it reads
listings straight out of a git mirror of each source repository.

---

## How it works

```
source repos (git)  ──fetch──►  bare mirror in state/repos/<source>
                                      │
                      cursor..HEAD commit walk (incremental)
                                      │
                      parse listings.json / README tables
                                      │
                      diff against previous revision  ──►  new listings
                                      │
                      employer watchlist + title/term/location filters
                                      │
                      dedupe ledger (SQLite, survives runs)
                                      │
                      notifiers: slack / webhook / stdout, with retries
                                      │
                      persist cursor + ledger + scan history
```

Every run is incremental: each source has a **cursor** (the last commit
processed). The next run fetches the branch, walks the commits after the
cursor, and reports only listings that were not present at the cursor
revision. If the gap is larger than `max_commits_per_run` (or the old commit
has fallen outside the shallow mirror), the scanner falls back to a single
`cursor..HEAD` endpoint diff, which produces the same set of new listings
without per-commit attribution.

A **dedupe ledger** keyed by a stable listing fingerprint (upstream listing id
when available, otherwise a hash of company/title/url/locations) guarantees
that a role is announced once, even if a run is replayed, state is partially
restored, or upstream removes and re-adds a row.

The **first run for a source records a baseline only** and notifies nothing —
otherwise you would be paged with 19,000 historical listings.

---

## Quick start

```bash
git clone https://github.com/skale-07/dropwatch-v2.git
```

```bash
cd dropwatch-v2 && python -m pip install -e ".[dev]"
```

```bash
cp config/dropwatch.example.yml config/dropwatch.yml
```

Edit `config/dropwatch.yml` — at minimum, the `filters.employers` watchlist.
Then:

```bash
dropwatch check
```

```bash
dropwatch scan --dry-run
```

The first dry run records nothing and reports the baseline. Run it again after
upstream commits land, and it will list the new roles it *would* have sent.

Once you are happy with the output, deliver for real:

```bash
dropwatch scan --live
```

`--live` is refused until a successful scan exists in the state database — run
a dry run first (or pass `--force` if you really mean it).

---

## CLI reference

`dropwatch [global options] <command> [command options]`

Global options:

| Option | Meaning |
| --- | --- |
| `-c, --config PATH` | Config file. Default: `$DROPWATCH_CONFIG`, then `config/dropwatch.yml`, `.yaml`, `.json`. |
| `--state-dir PATH` | Override the state directory (also `$DROPWATCH_STATE_DIR`). |
| `-v, --verbose` | Info logging; repeat (`-vv`) for debug. |
| `-q, --quiet` | Errors only. |
| `--version` | Print the version. |

### `dropwatch scan`

Runs one scan of every enabled source.

| Option | Meaning |
| --- | --- |
| `--dry-run` | **Default.** Fetch, diff, match and render, but deliver nothing and persist nothing. Repeatable and side-effect free. |
| `--live` | Deliver notifications, then advance cursors, ledger and history. |
| `--source NAME` | Limit to one source (repeatable). |
| `--no-notify` | Run the scan but skip delivery entirely. |
| `--force` | Allow `--live` with no prior successful scan on record. |
| `--json` | Print the scan report as JSON (suppresses the `stdout` notifier so the output stays parseable). |
| `--output FILE` | Also write the JSON report to a file. |
| `--record-dry-run` | Record this dry run in scan history (off by default). |
| `--fail-on-no-match` | Exit non-zero when nothing matched (useful in tests). |

### Other commands

| Command | Purpose |
| --- | --- |
| `dropwatch check` | Validate config, watchlist, notifier environment variables and state. Exit 1 if anything is missing. |
| `dropwatch sources [--json]` | List configured sources with their cursors and last scan time. |
| `dropwatch history [--limit N] [--json]` | Recent scan history from the state database. |
| `dropwatch state [--prune] [--json]` | Ledger statistics; `--prune` drops rows past `dedupe_ttl_days`. |
| `dropwatch reset --source NAME \| --all` | Clear a source cursor so the next run re-seeds a baseline. |

Exit codes: `0` success · `1` runtime failure (source or delivery error) ·
`2` configuration or usage error.

`python -m dropwatch ...` is equivalent to the `dropwatch` command.

---

## Configuration

Full annotated example: [`config/dropwatch.example.yml`](config/dropwatch.example.yml).
YAML or JSON both work.

### Sources

```yaml
sources:
  - name: simplify-summer-2027          # unique label, used as the state key
    repo: SimplifyJobs/Summer2027-Internships
    branch: dev                         # the branch upstream actually updates
    listing_paths:                      # first path that exists wins
      - .github/scripts/listings.json
      - README.md
    enabled: true
    max_commits_per_run: 200
    seed_without_notifying: true
```

Two listing formats are understood:

* **`listings.json`** — the machine-readable feed published by the Pitt CSC /
  Simplify repositories and their forks. Preferred: it carries stable ids,
  terms, categories and sponsorship flags.
* **`README.md`** — HTML `<table>` or pipe-table role tables, including `↳`
  continuation rows. Used when a source publishes no JSON.

Add any fork by pointing at its repo and branch. `branch` matters: several of
these repositories commit to `dev`, not `main`.

### Employer watchlist and filters

```yaml
filters:
  employers: [Stripe, Databricks, "Goldman Sachs*", "/^two sigma/"]
  employer_patterns: []          # extra regexes against the raw company name
  match_all_employers: false     # true = watch every company
  title_keywords: [intern, co-op]
  title_exclude: [PhD, MBA]
  location_keywords: []          # substring match on locations
  terms: ["Summer 2027"]
  categories: []
  require_active: true           # skip listings upstream marked closed
  require_sponsorship: false     # skip "does NOT offer sponsorship" listings
```

Employer matching normalizes case, punctuation and corporate suffixes, so
`Stripe`, `stripe` and `Stripe, Inc.` are the same employer. Entries ending in
`*` are prefix matches; entries written `/regex/` are regular expressions.

### Notifications

```yaml
notifiers:
  - name: console
    kind: stdout
    enabled: true

  - name: slack
    kind: slack
    url_env: DROPWATCH_SLACK_WEBHOOK_URL   # env var NAME, never the URL
    enabled: false
    max_attempts: 4
    backoff_seconds: 2
    backoff_max_seconds: 30
    timeout_seconds: 15
    max_listings_per_message: 25
```

**No credential ever goes in the config file.** Endpoints and auth headers are
named as environment variables (`url_env`, `header_env`); the loader rejects a
config containing `url`, `token`, `secret`, `password` or `webhook_url` keys.

Delivery retries on timeouts, connection errors and transient HTTP statuses
(408, 425, 429, 5xx) with exponential backoff and full jitter, capped at
`backoff_max_seconds`. Permanent errors (e.g. 404, 403) fail immediately
without retrying. A notifier whose environment variable is unset is reported
as unconfigured rather than crashing the scan.

### State

```yaml
state:
  dir: state
  database: dropwatch.sqlite3
  history_limit: 500
  dedupe_ttl_days: 120
```

`state/` holds everything that must survive between runs:

| Path | Contents |
| --- | --- |
| `state/dropwatch.sqlite3` | source cursors, dedupe ledger, scan history |
| `state/repos/<source>/` | bare git mirror of each source repository |

It is git-ignored; in CI it lives in the Actions cache (below).

---

## Deployment: GitHub Actions

[`.github/workflows/dropwatch.yml`](.github/workflows/dropwatch.yml) runs the
scanner hourly (`17 * * * *`) and on demand via **Actions → dropwatch → Run
workflow**, where you choose `dry-run` or `live` and optionally a single
source.

### 1. Enable the workflow

Push this repository to GitHub. Scheduled workflows run from the **default
branch** only, so the workflow must be merged into `main` before the hourly
schedule starts firing. (GitHub also disables schedules in repositories with
no activity for 60 days.)

### 2. Add the notification secret

**Settings → Secrets and variables → Actions → New repository secret**

| Secret | Used by |
| --- | --- |
| `DROPWATCH_SLACK_WEBHOOK_URL` | the `slack` notifier |
| `DROPWATCH_WEBHOOK_URL` | the generic `webhook` notifier (optional) |
| `DROPWATCH_WEBHOOK_AUTH` | `Authorization` header for that webhook (optional) |

### 3. Dry run first

Run the workflow manually with `mode: dry-run` (the default) at least twice:
the first run seeds baselines, the second shows real diffs. Inspect the job
summary and the `dropwatch-report-*` artifact.

### 4. Turn on live delivery

Only after a dry run looks right:

1. Set `enabled: true` on the `slack` notifier in `config/dropwatch.yml`
   (it ships disabled on purpose).
2. Add the secret from step 2.
3. **Settings → Secrets and variables → Actions → Variables** → add
   `DROPWATCH_LIVE` = `true`. Scheduled runs stay in dry-run mode until this
   variable is set, whatever the schedule does.

A manual run with `mode: live` also delivers, and the workflow refuses live
delivery if `dropwatch check` fails (for example, a missing secret).

### State persistence between runs

Each container is fresh, so `state/` is restored and saved around the scan
with `actions/cache`:

* restore key `dropwatch-state-` (prefix) picks up the newest saved state;
* the run saves under `dropwatch-state-<run_id>-<attempt>` — cache keys are
  immutable, so every run writes a new entry;
* the state database is also uploaded as an artifact on live runs, because
  caches are evicted after 7 days without a hit.

Concurrency is pinned to one scan at a time (`concurrency: dropwatch-scan`) so
two runs cannot race on the state.

**If state is ever lost**, the next run re-seeds baselines and notifies
nothing; normal operation resumes from the run after. To restore a backup
instead, download a `dropwatch-state-*` artifact and commit/restore it into
the cache by placing it at `state/dropwatch.sqlite3` in a manual run.

### Running it somewhere else

Nothing is Actions-specific. On a VM or container, schedule:

```bash
cd /srv/dropwatch && DROPWATCH_SLACK_WEBHOOK_URL=... dropwatch scan --live
```

from cron (`17 * * * *`), keeping `state/` on persistent disk. The run takes
roughly 10 s on first mirror, ~1–2 s afterwards, for a 19,000-listing source.

---

## Development

```bash
python -m pytest
```

The suite (92 tests) builds **real local git repositories** as fixtures and
exercises the full path: parsing, incremental diffs, seeding, dedupe across
runs, dry-run isolation, retrying delivery, and the CLI end to end. No network
access and no API keys are required.

Project layout:

| Module | Responsibility |
| --- | --- |
| `dropwatch/cli.py` | argument parsing, commands, output, exit codes |
| `dropwatch/config.py` | config loading, validation, credential hygiene |
| `dropwatch/gitsource.py` | bare git mirrors, commit walks, blob reads |
| `dropwatch/parsers.py` | `listings.json` and README table parsers |
| `dropwatch/models.py` | `Listing`, `Match`, `ScanReport`, fingerprints |
| `dropwatch/matching.py` | employer watchlist and listing filters |
| `dropwatch/state.py` | SQLite cursors, dedupe ledger, scan history |
| `dropwatch/notify.py` | rendering and retrying delivery |
| `dropwatch/scanner.py` | orchestration of one scan |

See [CLAUDE.md](CLAUDE.md) for architecture invariants and maintenance rules.

---

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `none of the configured listing paths exist at <sha>` | Wrong `branch` (many sources use `dev`) or the source moved its file. Check `listing_paths`. |
| Scan reports `baseline recorded ...` every run | State is not being persisted — check the cache restore/save steps, or `--state-dir`. |
| Every listing announced again | The dedupe ledger was lost. Expected once after state loss; it self-corrects. |
| `environment variable X is not set` | Add the secret and expose it in the workflow `env:` block. |
| Nothing ever matches | Watchlist too narrow, or `terms`/`categories` filters exclude everything. Try `match_all_employers: true` in a scratch config to confirm the pipeline works. |
| `refusing --live` | No successful scan on record. Do a dry run first, or pass `--force`. |

## License

MIT.
