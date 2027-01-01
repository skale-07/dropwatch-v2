"""Shared fixtures: an in-memory GitHub transport, config and storage."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from dropwatch.config import Settings, load_settings
from dropwatch.github_client import Commit, GitHubClient, RepoState, TransportError
from dropwatch.http import HttpClient, HttpStats
from dropwatch.models import Job, JobStatus, Term, TermEvidence
from dropwatch.normalization import normalize_company, normalize_title
from dropwatch.notifications import ConsoleNotifier
from dropwatch.scanner import Scanner
from dropwatch.storage import open_storage

FIXTURES = Path(__file__).parent / "fixtures"
CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# --------------------------------------------------------------- transport


@dataclass
class FakeRepo:
    default_branch: str = "main"
    # ordered oldest -> newest
    commits: list[str] = field(default_factory=list)
    trees: dict[str, dict[str, str]] = field(default_factory=dict)
    timestamps: dict[str, int] = field(default_factory=dict)
    compare_unavailable: bool = False
    fail_with: str = ""

    def commit(self, sha: str, files: dict[str, str], timestamp: int = 0) -> str:
        tree = dict(self.trees[self.commits[-1]]) if self.commits else {}
        tree.update(files)
        self.trees[sha] = tree
        self.timestamps[sha] = timestamp or (1800000000 + len(self.commits) * 3600)
        self.commits.append(sha)
        return sha

    @property
    def head(self) -> str:
        return self.commits[-1] if self.commits else ""


class FakeTransport:
    """In-memory stand-in for the GitHub API / git transports."""

    name = "fake"

    def __init__(self, repos: dict[str, FakeRepo] | None = None):
        self.repos: dict[str, FakeRepo] = repos or {}
        self.reads: list[tuple[str, str, str]] = []
        self.state_calls = 0

    def add(self, repo: str, fake: FakeRepo) -> FakeRepo:
        self.repos[repo] = fake
        return fake

    def _repo(self, repo: str) -> FakeRepo:
        try:
            fake = self.repos[repo]
        except KeyError:
            raise TransportError(f"{repo}: unknown repository") from None
        if fake.fail_with:
            raise TransportError(fake.fail_with)
        return fake

    def repo_state(self, repo: str, branch_hint: str, etag: str = "") -> RepoState:
        self.state_calls += 1
        fake = self._repo(repo)
        return RepoState(repo, fake.default_branch, fake.head, etag=f"W/{fake.head}")

    def commits_between(self, repo, branch, base, head, paths, limit):
        fake = self._repo(repo)
        if base not in fake.commits:
            return []
        start = fake.commits.index(base) + 1
        out = []
        for sha in fake.commits[start : start + limit]:
            touched = tuple(
                path
                for path, text in fake.trees[sha].items()
                if text != fake.trees[fake.commits[fake.commits.index(sha) - 1]].get(path)
            )
            out.append(Commit(sha=sha, timestamp=fake.timestamps[sha], paths=touched))
        return out

    def changed_paths(self, repo, base, head):
        fake = self._repo(repo)
        if fake.compare_unavailable or base not in fake.trees:
            return None  # truncated / unavailable diff -> snapshot fallback
        before, after = fake.trees[base], fake.trees[head]
        return {
            path
            for path in set(before) | set(after)
            if before.get(path) != after.get(path)
        }

    def read_file(self, repo, ref, path):
        fake = self._repo(repo)
        return fake.trees.get(ref, {}).get(path)

    def commit_before(self, repo, branch, when_iso):
        fake = self._repo(repo)
        from datetime import datetime

        cutoff = datetime.fromisoformat(when_iso).timestamp()
        chosen = ""
        for sha in fake.commits:
            if fake.timestamps[sha] <= cutoff:
                chosen = sha
        return chosen


# ------------------------------------------------------------------ config


SOURCES_YAML = """
defaults:
  timeout_seconds: 5
sources:
  - id: testsrc
    name: Test Source
    repo: example/test-internships
    adapter: simplify
    branch_hint: main
    cycle_hint: "Summer 2027"
    feeds:
      - path: README.md
        kind: markdown
        role: primary
      - path: .github/scripts/listings.json
        kind: json
        role: enrichment
"""


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    directory.mkdir()
    (directory / "sources.yaml").write_text(SOURCES_YAML, encoding="utf-8")
    for name in ("companies.yaml", "classification.yaml"):
        (directory / name).write_text(
            (CONFIG_DIR / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    return directory


@pytest.fixture
def settings(config_dir: Path, tmp_path: Path, monkeypatch) -> Settings:
    for name in (
        "GITHUB_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "DASHBOARD_URL",
        "ALERT_ALL_FALL_ROLES",
        "DRY_RUN",
    ):
        monkeypatch.delenv(name, raising=False)
    loaded = load_settings(config_dir=config_dir, state_dir=tmp_path / "state")
    loaded.data_dir = tmp_path / "data"
    loaded.first_run_lookback_hours = 2
    loaded.verification_enabled = False
    return loaded


@pytest.fixture
def storage(settings: Settings):
    with open_storage(settings.db_path) as store:
        yield store


@pytest.fixture
def http() -> HttpClient:
    client = HttpClient(stats=HttpStats())

    def refuse(*args, **kwargs):  # tests must never touch the network
        raise AssertionError("unexpected network access in a test")

    client.request = refuse  # type: ignore[assignment]
    return client


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def make_scanner(settings, storage, http, transport):
    def _make(dry_run: bool = False, notifier=None) -> Scanner:
        client = GitHubClient(transport=transport)
        return Scanner(
            settings,
            storage,
            client,
            http,
            notifier or ConsoleNotifier(printer=lambda _text: None),
            dry_run=dry_run,
        )

    return _make


# ------------------------------------------------------------- job helpers


def make_job(**kwargs) -> Job:
    base = dict(
        company="Stripe",
        normalized_company="stripe",
        title="Software Engineer Intern",
        normalized_title="software engineer intern",
        category="Software Engineering",
        locations=["New York, NY"],
        country="US",
        term=Term.SUMMER_2027,
        term_evidence=TermEvidence.TITLE,
        status=JobStatus.ACTIVE,
        first_seen_at="2027-01-01T00:00:00+00:00",
        last_seen_at="2027-01-01T00:00:00+00:00",
    )
    base.update(kwargs)
    if "normalized_company" not in kwargs:
        base["normalized_company"] = normalize_company(base["company"])
    if "normalized_title" not in kwargs:
        base["normalized_title"] = normalize_title(base["title"])
    job = Job(**base)
    if not job.job_id:
        job.job_id = job.compute_job_id()
    return job


def listings_json(records: list[dict]) -> str:
    return json.dumps(records, indent=1)
