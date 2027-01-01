"""Shared fixtures: real git repositories built on disk, and config factories."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from dropwatch.config import Config, FilterConfig, NotifierConfig, SourceConfig


def git(args: list[str], cwd: Path) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "dropwatch-test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "dropwatch-test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "HOME": str(cwd),
            "PATH": "/usr/bin:/bin:/usr/local/bin",
        },
    )


def listing_record(company: str, title: str, **overrides) -> dict:
    record = {
        "id": overrides.pop("id", f"{company}-{title}".lower().replace(" ", "-")),
        "company_name": company,
        "title": title,
        "url": overrides.pop("url", f"https://jobs.example.com/{company}".lower()),
        "locations": overrides.pop("locations", ["New York, NY"]),
        "terms": overrides.pop("terms", ["Summer 2027"]),
        "category": overrides.pop("category", "Software"),
        "active": overrides.pop("active", True),
        "is_visible": overrides.pop("is_visible", True),
        "sponsorship": overrides.pop("sponsorship", "Other"),
        "degrees": overrides.pop("degrees", []),
        "date_posted": overrides.pop("date_posted", 1800000000),
    }
    record.update(overrides)
    return record


class FakeUpstream:
    """A real git repository standing in for a listings source."""

    LISTING_PATH = ".github/scripts/listings.json"

    def __init__(self, path: Path, branch: str = "main"):
        self.path = path
        self.branch = branch
        path.mkdir(parents=True, exist_ok=True)
        git(["init", "-q", "-b", branch], cwd=path)
        (path / "README.md").write_text("# fake upstream\n", encoding="utf-8")
        git(["add", "-A"], cwd=path)
        git(["commit", "-q", "-m", "init"], cwd=path)

    @property
    def url(self) -> str:
        return str(self.path)

    def write_listings(self, records: list[dict], message: str) -> str:
        target = self.path / self.LISTING_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(records, indent=1), encoding="utf-8")
        git(["add", "-A"], cwd=self.path)
        git(["commit", "-q", "-m", message], cwd=self.path)
        return self.head

    def write_readme_table(self, rows: list[tuple[str, str, str, str]], message: str) -> str:
        lines = [
            "# roles",
            "",
            "<table>",
            "<thead><tr><th>Company</th><th>Role</th><th>Location</th>"
            "<th>Application</th></tr></thead>",
            "<tbody>",
        ]
        for company, role, location, url in rows:
            lines.append(
                f"<tr><td>{company}</td><td>{role}</td><td>{location}</td>"
                f'<td><a href="{url}">Apply</a></td></tr>'
            )
        lines += ["</tbody>", "</table>", ""]
        (self.path / "README.md").write_text("\n".join(lines), encoding="utf-8")
        git(["add", "-A"], cwd=self.path)
        git(["commit", "-q", "-m", message], cwd=self.path)
        return self.head

    def touch_unrelated(self, message: str = "unrelated change") -> str:
        target = self.path / "NOTES.md"
        target.write_text((target.read_text() if target.exists() else "") + "x\n")
        git(["add", "-A"], cwd=self.path)
        git(["commit", "-q", "-m", message], cwd=self.path)
        return self.head

    @property
    def head(self) -> str:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(self.path),
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()


@pytest.fixture
def upstream(tmp_path: Path) -> FakeUpstream:
    return FakeUpstream(tmp_path / "upstream")


@pytest.fixture
def make_config(tmp_path: Path):
    def _make(
        upstream: FakeUpstream,
        employers: tuple[str, ...] = ("Stripe",),
        notifiers: tuple[NotifierConfig, ...] = (),
        **source_kwargs,
    ) -> Config:
        source = SourceConfig(
            name=source_kwargs.pop("name", "test-source"),
            repo="example/fake",
            branch=upstream.branch,
            clone_url=upstream.url,
            listing_paths=source_kwargs.pop(
                "listing_paths", (FakeUpstream.LISTING_PATH, "README.md")
            ),
            **source_kwargs,
        )
        return Config(
            sources=(source,),
            notifiers=notifiers,
            filters=FilterConfig(employers=employers, require_active=True),
            state_dir=tmp_path / "state",
            path=tmp_path / "dropwatch.yml",
        )

    return _make
