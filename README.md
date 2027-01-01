# dropwatch

Hourly, deterministic monitoring of public GitHub internship repositories for
**Fall 2027** and **Summer 2027** technical internships in the United States,
with Telegram alerts for newly posted roles at priority employers and a static
dashboard over everything it has found.

No language model is called anywhere in the pipeline. A scan is plain Python:
git/GitHub reads, rule-based parsing and classification, SQLite state, and one
HTTPS POST per alert.

```
python -m dropwatch scan            # one scan, dry run (default)
python -m dropwatch scan --live     # deliver alerts and advance state
python -m dropwatch sources --check # verify every repository and feed path
python -m dropwatch health          # per-feed health and state summary
```

---

## What it watches

Ten repositories, twenty primary feed paths, plus two enrichment feeds and one
fallback. Default branches are discovered at runtime — several of these
publish to `dev` or `master`, not `main`.

| Source | Repository | Feeds |
| --- | --- | --- |
| `simplify` | SimplifyJobs/Summer2027-Internships | `README.md`, `README-Off-Season.md` (+ `listings.json` enrichment) |
| `vansh` | vanshb03/Summer2027-Internships | `README.md`, `OFFSEASON_README.md` (+ `listings.json` enrichment) |
| `speedyapply` | speedyapply/2027-SWE-College-Jobs | `README.md` |
| `faang_tracker` | Emjumaev/FAANG-2027-Internships-Tracker | `README.md` |
| `zshah` | zshah101/Automated-List-Of-Summer-2027-and-Fall-2026-Tech-Internships | `README.md` |
| `applyguy` | ApplyGuy/2027-Internships | `data/internships.json` (+ `README.md` fallback) |
| `dreamwork` | dreamworkhq/Open-Tech-Internships-2027 | `README.md` |
| `headcount` | HeadcountLabs/internships | `README.md` |
| `surya` | SuryaHarikrishnan/2027-internship-tracker | `listings/software-engineering.md`, `listings/data-science-ai-machine-learning.md` |
| `startups` | Hendrikc4/startup-internships-2027 | `regions/*.md` — 8 region files |

Each source has its own adapter behind a common interface
(`dropwatch/adapters/`). Upstream content is treated strictly as data: nothing
from a watched repository is ever executed or interpreted as an instruction.

## What it keeps and what it drops

**Kept:** Summer 2027, Fall 2027 (including co-ops and "Autumn"), August–December
2027 off-cycle programmes, and multi-term postings that include either.
**Dropped:** Summer/Fall 2026, Spring and Winter 2027 (unless the same posting
also covers Summer or Fall 2027), Summer 2028, full-time and new-grad roles,
and listings located entirely outside the United States.

Cycle evidence is ranked: employer description > structured metadata > job
title > the section or table a listing sits in > the repository's overall
cycle. A listing whose cycle cannot be established is **kept for review and
never alerted**.

**Roles kept:** software engineering, forward-deployed engineering,
infrastructure and platform, AI/ML engineering, data engineering.
**Roles dropped:** quantitative trading/research/development, investment
banking and financial analysis, product/program management without
engineering, marketing analytics, business intelligence without engineering,
sales engineering, hardware-only and EE/ME roles, and anything restricted to
master's or PhD candidates. A title containing "AI", "data", "technology" or
"engineering" never qualifies on its own. The rules live in
`config/classification.yaml`; every rule has a keep-case and a drop-case test
in `tests/test_classification.py`.

## Install

Requires Python 3.11+ and `git`. The only runtime dependency is PyYAML.

```bash
git clone https://github.com/skale-07/dropwatch-v2
cd dropwatch-v2
pip install -e ".[dev]"
python -m pytest -q
```

## Configure

Copy `.env.example` to `.env` (it is git-ignored) or set the same variables in
your environment. Every value is optional except the Telegram pair, which is
needed only for live delivery.

| Variable | Default | Purpose |
| --- | --- | --- |
| `GITHUB_TOKEN` | — | Optional. Higher rate limits and conditional requests. Read-only, public repositories. |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | — | Where alerts go. |
| `DASHBOARD_URL` | — | Link included in alerts. |
| `DROPWATCH_STATE_DIR` | `state` | SQLite database and git mirrors. |
| `DROPWATCH_DATA_DIR` | `frontend/data` | Where the dashboard dataset is written. |
| `DROPWATCH_TRANSPORT` | `auto` | `api`, `git`, or `auto` (API first, git on failure). |
| `SCAN_INTERVAL_MINUTES` | `60` | Advertised on the dashboard. |
| `FIRST_RUN_LOOKBACK_HOURS` | `2` | Alert window on a first run. |
| `GRADUATION_YEAR` | `2029` | Rejects postings requiring another graduating class. |
| `ALERT_ALL_FALL_ROLES` | `false` | Alert on every qualifying Fall 2027 role, not just priority employers. |
| `DRY_RUN` | `true` | Default mode; `--live` overrides. |

Employers are configured in `config/companies.yaml` (aliases and the priority
list), sources in `config/sources.yaml`, role rules in
`config/classification.yaml`. **No credential or endpoint may appear in any
configuration file** — the loader rejects files containing `url`, `token`,
`secret`, `password`, `api_key`, `bot_token`, `chat_id` and similar keys.

### Telegram

1. Message [@BotFather](https://t.me/BotFather), `/newbot`, copy the token.
2. Send your new bot any message.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy
   `result[].message.chat.id`.
4. Export `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, then:

```bash
python -m dropwatch test-notification
```

Add both as **repository secrets** for the scheduled workflow. They are never
written to state, to the dataset, or to logs.

## Run

```bash
python -m dropwatch sources --check     # every repo reachable, every path present
python -m dropwatch scan                # dry run: parses, reports, changes nothing
python -m dropwatch scan --live --force # first live run (seeds the baseline)
python -m dropwatch scan --live         # every run after that
```

A dry run delivers nothing, writes no state and records no history; two
consecutive dry runs produce the same report. `--live` is refused until a
successful scan exists in the database, unless you pass `--force`.

Other commands: `jobs` (query what is stored), `history` (past scans and their
metrics), `export` (rebuild the dashboard dataset), `outbox [--retry]` (inspect
or drain queued notifications), `reset --source <id>` (re-seed one source).
Exit codes: `0` success, `1` runtime failure, `2` configuration or usage error.

## Schedule

`.github/workflows/scan.yml` runs at `:07`, `:22`, `:37` and `:52`, and on
demand. It is
**the only recurring scheduler in this project** — do not add a second cron
workflow or a Claude Code Cloud schedule as well, or every commit would be
processed twice.

Four attempts an hour are one scheduler, not four. GitHub delays and silently
drops scheduled runs: on the first day it honoured one slot in twelve, and
doubling the attempts changed nothing, so attempting more often is the only
lever left. The `dropwatch-scan` concurrency group and the SQLite run lock
keep two runs from overlapping, and a run whose sources are all unchanged
costs ten API calls and finishes in seconds.

Actions minutes are free while this repository is public. **If you make it
private again, lower the cadence first** — at one billed minute a run, four an
hour would exhaust GitHub Free's 2,000 monthly minutes in about nine days, and
then nothing runs at all.

A missed slot delays alerts but never loses a listing: the scanner is
checkpoint-based, so the next run that does fire picks up everything since the
last successful one.

Scheduled runs stay in dry-run mode until you set the repository variable
`DROPWATCH_LIVE=true`. A manual run can request live delivery from the
workflow dispatch form.

Every run writes its mode to the run summary: **LIVE** or **DRY RUN**, and a
dry run prints the value `DROPWATCH_LIVE` actually held, so a missing or
misplaced setting is visible in the run itself rather than inferred from a
missing alert. The value is read case-insensitively and may be `true`, `1`,
`yes` or `on`.

### Settings this repository reads

| Where | Name | Value |
| --- | --- | --- |
| Secrets | `TELEGRAM_BOT_TOKEN` | from [@BotFather](https://t.me/BotFather) |
| Secrets | `TELEGRAM_CHAT_ID` | your numeric chat id |
| Secrets | `NETLIFY_AUTH_TOKEN` | optional; see below |
| Variables | `DROPWATCH_LIVE` | `true` to deliver alerts on schedule |
| Variables | `NETLIFY_SITE_ID` | optional; overrides the site id in the workflow |

Both tabs live under **Settings → Secrets and variables → Actions**.
`DROPWATCH_LIVE` and `NETLIFY_SITE_ID` are read from either tab, so putting
one in Secrets by mistake still works; the names must match exactly. The run
summary names anything it found empty. The Netlify site id is committed in the
workflow as a default — it identifies a site and authorises nothing, so the
token is the only Netlify setting that has to be configured.

To create a Netlify token: open <https://app.netlify.com>, click your avatar
(top right) → **User settings** → **Applications** → **Personal access
tokens** → **New access token**, name it (for example `dropwatch-ci`), choose
an expiry, then copy the value — Netlify shows it once. The site's API ID is
on the site's **Project configuration** page, under **Site information**. The workflow holds a `dropwatch-scan` concurrency
group, so two runs never overlap; the scanner additionally takes a lease-based
lock in SQLite, so a second process on the same database exits rather than
double-processing.

State is persisted twice: an `actions/cache` entry (database plus git
mirrors, fast path) and a `dropwatch-state` branch carrying the compacted,
gzipped database and a ready-to-serve copy of the dashboard (durable path,
survives cache eviction). That branch is rewritten as a single commit on every
run — an hourly job that appended would add a multi-megabyte blob to the
repository 24 times a day. It holds generated state only.
If both are lost, the next run re-seeds: it repopulates the dashboard and
alerts on nothing.

## The job lists

`JOBS.md` is the aggregator: every active listing from all ten sources,
deduplicated, grouped by cycle, newest first, with priority employers in bold.
`JOBS-ALL.md` holds everything active, for searching. Both are rewritten by
each live run and committed only when the listings actually change, so the
history records drops rather than timestamps. GitHub renders them, so no host
and no browser build step is involved.

## Dashboard

`frontend/` is a static page — no build step, no framework, no CDN. It reads
`data/jobs.json`, which the scanner writes; the browser never contacts GitHub
or an employer site.

```bash
python -m dropwatch export
cd frontend && python3 -m http.server 8011   # then open http://localhost:8011
```

The hourly live run publishes the page and the dataset to the
`dropwatch-state` branch, under `docs/`; the state database stays at the
branch root, so a host that serves `docs/` never serves the database.

To publish it:

* **Netlify, pushed by the workflow** (no repository link needed): create a
  personal access token in Netlify → User settings → Applications, add it as
  the repository secret `NETLIFY_AUTH_TOKEN`, and add the site's API ID as the
  repository variable `NETLIFY_SITE_ID`. Each live run then deploys
  `frontend/` to that site. Without both, the step is skipped.
* **Netlify, linked to the branch**: New site → import from GitHub → pick this
  repository → production branch `dropwatch-state`. The generated
  `netlify.toml` already sets `publish = "docs"` with no build command.
* **GitHub Pages**: Settings → Pages → branch `dropwatch-state`, folder
  `/docs`. Pages on a private repository requires a paid plan.

Either way, set `DASHBOARD_URL` to the resulting URL so alerts link to it.
Anyone with the URL can read the page, so treat it as public; it contains
public job listings only.

It offers counters (active, Fall 2027, Summer 2027, priority employers, new in
24h, last successful collection, feed health), filters (term, employer,
category, location, priority, eligibility, discovery window, status, source
repository), full-text search, sortable columns, and per-job tracking
(saved / applied / interested / dismissed) kept in `localStorage`, so it
survives dataset refreshes. It re-fetches the dataset every 15 minutes.

## How a scan works

1. For each repository, discover the default branch and head commit. If the
   head matches the stored checkpoint (or the API returns `304`), skip it —
   nothing else runs for that source.
2. Ask which paths changed between the checkpoint and the head; parse only the
   feeds that did. When that list is unavailable or truncated, fall back to
   comparing the whole file.
3. Parse each feed into records and compare **normalized records**, not text.
   Age changes, row reordering, formatting, counts, continuation arrows and
   tracking parameters therefore produce no alert.
4. Build jobs: classify the role, resolve the cycle and its evidence, infer the
   country, read degree and graduation requirements, canonicalize the apply
   URL and extract the employer requisition id.
5. Deduplicate: normalized employer + requisition id, then canonical URL, then
   known URL aliases, then a conservative company/title/cycle/location
   comparison. Distinct requisition ids are never collapsed.
6. For a new priority candidate in a target cycle, verify the employer posting
   (Greenhouse and Lever structured endpoints, HTML otherwise) — bounded per
   run and cached. Results are `verified_open`, `verified_closed`,
   `unreachable`, `skipped` or `unverified`, and an alert never claims a
   verification that did not happen.
7. Queue alerts in a durable outbox, deliver, record delivery in the same
   transaction that retires the outbox row.
8. Only then advance the feed snapshots and checkpoints, each pair in one
   transaction.

Step 8 runs last on purpose: a run that dies earlier re-examines the same
commits next time and finds the same candidates, while the alert ledger stops
a second notification. The reverse order could lose a listing silently.

Every scan records: requests issued, bytes downloaded, repositories skipped as
unchanged, files parsed, records parsed, candidates found, duplicates
excluded, employer pages checked, alerts queued and delivered, feed failures
and duration. `python -m dropwatch history` prints them.

## State

`state/dropwatch.sqlite3`, WAL, `synchronous=FULL`:

| Table | Holds |
| --- | --- |
| `repo_state` | per-repository default branch, head, ETag |
| `feed_state` | per-feed checkpoint, record count, health |
| `feed_record` | the normalized snapshot of each feed |
| `job` | every job, with its full payload |
| `job_key` | dedupe keys pointing at jobs |
| `url_alias` | resolved aggregator redirects |
| `verification_cache` | employer-page results with a TTL |
| `alert`, `outbox` | what was sent, and what is queued |
| `pending_review` | qualifying listings with no established cycle |
| `scan` | one row per scan, with its metrics |
| `run_lock` | the lease that prevents overlapping runs |

`state/repos/` holds bare single-branch mirrors used when the GitHub API is
unavailable.

## Cost

One scan with no upstream changes: ten conditional requests, no downloads,
about five seconds. A scan that re-parses everything: roughly 25 MB of reads
and 70–80 seconds. Employer verification is bounded (25 pages per run by
default) and cached for 72 hours. There is no LLM usage, no paid API, no
database server, no browser automation and no always-on process: GitHub
Actions' free tier covers hourly runs comfortably.

## Limitations

- **Verified delivery has not been demonstrated in this repository.** No
  Telegram credentials were available, so `test-notification` has only been
  exercised in its dry-run form. Delivery, the hourly schedule and the state
  branch are implemented and unit-tested but not proven against the live
  services.
- Duplicate delivery is possible in one narrow case: if delivery succeeds but
  the process dies before the transaction commits, the alert is re-sent on the
  next run. The window is a single transaction wide, and the design prefers a
  rare duplicate over a lost listing.
- Cycle detection depends on what upstream publishes. Listings with no cycle
  evidence are held in `pending_review` rather than guessed at, so some real
  Fall 2027 roles will sit there until a source states the cycle.
- Two postings at the same employer with the same title, location and cycle
  but different requisition ids are deliberately kept apart; conversely, the
  same opening listed with no requisition id in two repositories merges only
  when company, title, cycle and location agree.
- Verification covers Greenhouse and Lever through their public endpoints;
  other systems fall back to HTML, and sites with bot protection report
  `unreachable` rather than a guess.
- The dashboard's mobile layout scrolls the table horizontally rather than
  reflowing into cards, and renders 100 rows at a time.
- `new_24h` equals the active total until the scanner has more than a day of
  history.

## Safety

The scanner never applies for a job and never contacts an employer, a
recruiter or an employee. It only reads public pages. Upstream repositories,
job descriptions and web pages are untrusted input; no third-party script is
executed and no content from them is treated as an instruction. Requests carry
timeouts, size caps and redirect limits.

## Licence

MIT.
