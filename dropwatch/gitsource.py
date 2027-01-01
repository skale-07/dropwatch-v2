"""Incremental access to a GitHub source repository via plain git.

A bare mirror of each source lives under the state directory. Runs fetch only
the configured branch, then read file blobs at specific revisions, so a scan
costs one shallow-ish fetch regardless of how large the repository's history
is. No GitHub API token is needed for public repositories, and no API rate
limit applies.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

# git returns 128 for "path does not exist at this revision", which is an
# expected, non-fatal condition when a source gains/loses a listings file.
_MISSING_PATH_RC = 128


class GitError(RuntimeError):
    """A git invocation failed in a way the scan cannot recover from."""


@dataclass
class Commit:
    sha: str
    timestamp: int
    subject: str


def run_git(
    args: list[str],
    cwd: Path | None = None,
    timeout: int = 600,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a git command, returning the completed process."""
    cmd = ["git", *args]
    log.debug("running: %s (cwd=%s)", " ".join(cmd), cwd)
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise GitError(
            f"git {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc


class GitMirror:
    """A bare mirror of one source repository, refreshed in place."""

    def __init__(self, repo_url: str, branch: str, path: Path, fetch_depth: int = 400):
        self.repo_url = repo_url
        self.branch = branch
        self.path = path
        self.fetch_depth = fetch_depth

    # -- lifecycle ---------------------------------------------------------

    def exists(self) -> bool:
        return (self.path / "HEAD").is_file() or (self.path / ".git").exists()

    def ensure(self) -> None:
        """Create the mirror if absent, then fetch the configured branch."""
        if not self.exists():
            if self.path.exists():
                shutil.rmtree(self.path)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            run_git(
                [
                    "clone",
                    "--bare",
                    "--single-branch",
                    "--branch",
                    self.branch,
                    "--depth",
                    str(self.fetch_depth),
                    self.repo_url,
                    str(self.path),
                ]
            )
            run_git(["config", "remote.origin.url", self.repo_url], cwd=self.path)
        self.fetch()

    def fetch(self) -> None:
        """Fetch the branch, deepening history enough to diff against state."""
        run_git(
            [
                "fetch",
                "--depth",
                str(self.fetch_depth),
                "origin",
                f"+refs/heads/{self.branch}:refs/heads/{self.branch}",
            ],
            cwd=self.path,
        )

    def destroy(self) -> None:
        if self.path.exists():
            shutil.rmtree(self.path)

    # -- reads -------------------------------------------------------------

    def head(self) -> str:
        proc = run_git(["rev-parse", f"refs/heads/{self.branch}"], cwd=self.path)
        return proc.stdout.strip()

    def has_commit(self, sha: str) -> bool:
        if not sha:
            return False
        proc = run_git(
            ["cat-file", "-e", f"{sha}^{{commit}}"], cwd=self.path, check=False
        )
        return proc.returncode == 0

    def commits_between(self, from_sha: str, to_sha: str, limit: int) -> list[Commit]:
        """Commits in ``(from_sha, to_sha]``, oldest first.

        If ``from_sha`` is empty or unknown to the mirror, returns just the
        tip commit, and the caller falls back to an endpoint diff.
        """
        if not to_sha:
            return []
        if from_sha and self.has_commit(from_sha):
            rev = f"{from_sha}..{to_sha}"
        else:
            rev = f"{to_sha}~1..{to_sha}" if self.has_commit(f"{to_sha}~1") else to_sha
        proc = run_git(
            [
                "log",
                "--reverse",
                f"--max-count={max(1, limit)}",
                "--format=%H%x1f%ct%x1f%s",
                rev,
            ],
            cwd=self.path,
            check=False,
        )
        if proc.returncode != 0:
            raise GitError(f"git log {rev} failed: {proc.stderr.strip()}")
        commits: list[Commit] = []
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("\x1f")
            if len(parts) != 3:
                continue
            sha, ts, subject = parts
            commits.append(Commit(sha=sha, timestamp=int(ts), subject=subject))
        return commits

    def changed_paths(self, from_sha: str, to_sha: str) -> set[str]:
        """Paths touched between two revisions (inclusive of ``to_sha``)."""
        args = ["diff", "--name-only", f"{from_sha}", f"{to_sha}"]
        proc = run_git(args, cwd=self.path, check=False)
        if proc.returncode != 0:
            return set()
        return {line.strip() for line in proc.stdout.splitlines() if line.strip()}

    def read_file(self, revision: str, path: str) -> str | None:
        """File contents at a revision, or None if it does not exist there."""
        proc = run_git(
            ["show", f"{revision}:{path}"], cwd=self.path, check=False, timeout=600
        )
        if proc.returncode == _MISSING_PATH_RC:
            return None
        if proc.returncode != 0:
            raise GitError(
                f"git show {revision}:{path} failed: {proc.stderr.strip()}"
            )
        return proc.stdout
