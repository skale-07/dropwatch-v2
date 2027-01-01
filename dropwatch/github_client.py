"""Incremental repository access, over the GitHub API or plain git.

Two interchangeable transports implement the same small interface:

``ApiTransport``
    GitHub REST with conditional requests (ETag) and cached default branches.
    Cheapest in CI, where a token is available; one request per repository
    answers "has anything changed?".

``GitTransport``
    A bare single-branch mirror per repository, refreshed with ``git fetch``.
    Needs no token and no API quota; used when the API is unreachable or when
    ``DROPWATCH_TRANSPORT=git``.

Both report the same things: the default branch, the head commit, which of
the configured paths changed between two commits, and the contents of a path
at a commit. Everything above this module is transport-agnostic.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .http import HttpClient, HttpError

log = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"


class TransportError(RuntimeError):
    """The repository could not be reached or read."""


@dataclass
class Commit:
    sha: str
    timestamp: int
    message: str = ""
    paths: tuple[str, ...] = ()


@dataclass
class RepoState:
    repo: str
    default_branch: str
    head_sha: str
    etag: str = ""
    unchanged: bool = False


class Transport(Protocol):
    name: str

    def repo_state(self, repo: str, branch_hint: str, etag: str = "") -> RepoState: ...

    def commits_between(
        self, repo: str, branch: str, base: str, head: str, paths: list[str], limit: int
    ) -> list[Commit]: ...

    def changed_paths(self, repo: str, base: str, head: str) -> set[str] | None: ...

    def read_file(self, repo: str, ref: str, path: str) -> str | None: ...

    def commit_before(self, repo: str, branch: str, when_iso: str) -> str: ...


# ------------------------------------------------------------------ the API


class ApiTransport:
    """GitHub REST transport with conditional requests."""

    name = "api"

    def __init__(self, http: HttpClient, token: str = ""):
        self.http = http
        self.token = token

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        headers.update(extra or {})
        return headers

    def _get_json(self, path: str, etag: str = "") -> tuple[object | None, str, bool]:
        headers = self._headers({"If-None-Match": etag} if etag else None)
        try:
            response = self.http.get(f"{GITHUB_API}{path}", headers=headers)
        except HttpError as exc:
            raise TransportError(f"GitHub API {path}: {exc}") from exc
        if response.status == 304:
            return None, etag, True
        try:
            return json.loads(response.text), response.header("ETag"), False
        except json.JSONDecodeError as exc:
            raise TransportError(f"GitHub API {path}: invalid JSON ({exc})") from exc

    def repo_state(self, repo: str, branch_hint: str, etag: str = "") -> RepoState:
        data, _, _ = self._get_json(f"/repos/{repo}")
        if not isinstance(data, dict) or not data.get("default_branch"):
            raise TransportError(f"{repo}: could not read repository metadata")
        branch = str(data["default_branch"])
        payload, new_etag, unchanged = self._get_json(
            f"/repos/{repo}/commits/{branch}", etag=etag
        )
        if unchanged:
            return RepoState(repo, branch, "", etag=etag, unchanged=True)
        if not isinstance(payload, dict) or not payload.get("sha"):
            raise TransportError(f"{repo}: could not read head commit of {branch}")
        return RepoState(repo, branch, str(payload["sha"]), etag=new_etag)

    def commits_between(
        self, repo: str, branch: str, base: str, head: str, paths: list[str], limit: int
    ) -> list[Commit]:
        if not base:
            return []
        data, _, _ = self._get_json(f"/repos/{repo}/compare/{base}...{head}")
        if not isinstance(data, dict):
            return []
        commits = []
        for raw in (data.get("commits") or [])[-limit:]:
            commit = raw.get("commit") or {}
            date = (commit.get("committer") or {}).get("date") or ""
            commits.append(
                Commit(
                    sha=str(raw.get("sha") or ""),
                    timestamp=_iso_to_epoch(date),
                    message=str(commit.get("message") or "").splitlines()[:1][0]
                    if commit.get("message")
                    else "",
                )
            )
        return [c for c in commits if c.sha]

    def changed_paths(self, repo: str, base: str, head: str) -> set[str] | None:
        if not base:
            return None
        data, _, _ = self._get_json(f"/repos/{repo}/compare/{base}...{head}")
        if not isinstance(data, dict):
            return None
        files = data.get("files")
        if not isinstance(files, list):
            return None
        # GitHub caps the files array at 300 entries; past that the list is
        # incomplete and callers must fall back to snapshot comparison.
        if len(files) >= 300:
            return None
        return {str(f.get("filename")) for f in files if f.get("filename")}

    def commit_before(self, repo: str, branch: str, when_iso: str) -> str:
        data, _, _ = self._get_json(
            f"/repos/{repo}/commits?sha={branch}&until={when_iso}&per_page=1"
        )
        if isinstance(data, list) and data:
            return str(data[0].get("sha") or "")
        return ""

    def read_file(self, repo: str, ref: str, path: str) -> str | None:
        url = f"https://raw.githubusercontent.com/{repo}/{ref}/{path}"
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            response = self.http.get(url, headers=headers)
        except HttpError as exc:
            if exc.status == 404:
                return None
            raise TransportError(f"raw {repo}@{ref[:10]}:{path}: {exc}") from exc
        return response.text


def _iso_to_epoch(value: str) -> int:
    from datetime import datetime, timezone

    if not value:
        return 0
    try:
        return int(
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            .astimezone(timezone.utc)
            .timestamp()
        )
    except ValueError:
        return 0


# ------------------------------------------------------------------ via git


class GitTransport:
    """Bare-mirror transport. No token, no API quota."""

    name = "git"

    def __init__(self, cache_dir: Path, depth: int = 400, timeout: int = 900):
        self.cache_dir = Path(cache_dir)
        self.depth = depth
        self.timeout = timeout
        self._branches: dict[str, str] = {}

    # -- helpers -----------------------------------------------------------

    def _run(self, args: list[str], cwd: Path | None = None, check: bool = True):
        proc = subprocess.run(  # noqa: S603 - fixed argv, never a shell
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=self.timeout,
        )
        if check and proc.returncode != 0:
            raise TransportError(
                f"git {' '.join(args[:3])} failed: "
                f"{(proc.stderr or proc.stdout).strip()[:400]}"
            )
        return proc

    def _slug(self, repo: str) -> str:
        return repo.replace("/", "__").lower()

    def mirror_path(self, repo: str) -> Path:
        return self.cache_dir / self._slug(repo)

    def default_branch(self, repo: str) -> str:
        if repo in self._branches:
            return self._branches[repo]
        url = f"https://github.com/{repo}.git"
        proc = self._run(["ls-remote", "--symref", url, "HEAD"])
        branch = ""
        for line in proc.stdout.splitlines():
            if line.startswith("ref:"):
                branch = line.split()[1].removeprefix("refs/heads/")
                break
        if not branch:
            raise TransportError(f"{repo}: could not discover the default branch")
        self._branches[repo] = branch
        return branch

    def _ensure(self, repo: str, branch: str) -> Path:
        path = self.mirror_path(repo)
        url = f"https://github.com/{repo}.git"
        if not (path / "HEAD").is_file():
            if path.exists():
                shutil.rmtree(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._run(
                [
                    "clone",
                    "--bare",
                    "--single-branch",
                    "--branch",
                    branch,
                    "--depth",
                    str(self.depth),
                    url,
                    str(path),
                ]
            )
        self._run(
            [
                "fetch",
                "--depth",
                str(self.depth),
                url,
                f"+refs/heads/{branch}:refs/heads/{branch}",
            ],
            cwd=path,
        )
        return path

    # -- interface ---------------------------------------------------------

    def repo_state(self, repo: str, branch_hint: str, etag: str = "") -> RepoState:
        branch = self.default_branch(repo)
        if branch_hint and branch != branch_hint:
            log.info("%s: default branch is %s (config hint said %s)", repo, branch, branch_hint)
        path = self._ensure(repo, branch)
        head = self._run(["rev-parse", f"refs/heads/{branch}"], cwd=path).stdout.strip()
        return RepoState(repo, branch, head)

    def has_commit(self, repo: str, sha: str) -> bool:
        if not sha:
            return False
        path = self.mirror_path(repo)
        if not (path / "HEAD").is_file():
            return False
        return self._run(
            ["cat-file", "-e", f"{sha}^{{commit}}"], cwd=path, check=False
        ).returncode == 0

    def commits_between(
        self, repo: str, branch: str, base: str, head: str, paths: list[str], limit: int
    ) -> list[Commit]:
        if not base or not self.has_commit(repo, base):
            return []
        path = self.mirror_path(repo)
        args = [
            "log",
            "--reverse",
            f"--max-count={max(1, limit)}",
            "--name-only",
            "--format=%x1e%H%x1f%ct%x1f%s",
            f"{base}..{head}",
        ]
        if paths:
            args += ["--", *paths]
        proc = self._run(args, cwd=path, check=False)
        if proc.returncode != 0:
            return []
        commits: list[Commit] = []
        for block in proc.stdout.split("\x1e"):
            block = block.strip("\n")
            if not block:
                continue
            header, _, rest = block.partition("\n")
            parts = header.split("\x1f")
            if len(parts) != 3:
                continue
            touched = tuple(line for line in rest.splitlines() if line.strip())
            commits.append(
                Commit(
                    sha=parts[0],
                    timestamp=int(parts[1] or 0),
                    message=parts[2],
                    paths=touched,
                )
            )
        return commits

    def changed_paths(self, repo: str, base: str, head: str) -> set[str] | None:
        if not base or not self.has_commit(repo, base):
            return None
        proc = self._run(
            ["diff", "--name-only", base, head], cwd=self.mirror_path(repo), check=False
        )
        if proc.returncode != 0:
            return None
        return {line.strip() for line in proc.stdout.splitlines() if line.strip()}

    def commit_before(self, repo: str, branch: str, when_iso: str) -> str:
        proc = self._run(
            ["rev-list", "-1", f"--before={when_iso}", f"refs/heads/{branch}"],
            cwd=self.mirror_path(repo),
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def read_file(self, repo: str, ref: str, path: str) -> str | None:
        proc = self._run(
            ["show", f"{ref}:{path}"], cwd=self.mirror_path(repo), check=False
        )
        if proc.returncode != 0:
            return None
        return proc.stdout


# ---------------------------------------------------------------- front end


@dataclass
class GitHubClient:
    """Transport-agnostic repository access used by the scanner."""

    transport: Transport
    fallback: Transport | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def transport_name(self) -> str:
        return self.transport.name

    def _with_fallback(self, call, *args, **kwargs):
        try:
            return call(self.transport, *args, **kwargs)
        except TransportError as exc:
            if not self.fallback:
                raise
            note = f"{self.transport.name} transport failed ({exc}); using {self.fallback.name}"
            log.warning(note)
            if note not in self.notes:
                self.notes.append(note)
            self.transport, self.fallback = self.fallback, None
            return call(self.transport, *args, **kwargs)

    def repo_state(self, repo: str, branch_hint: str, etag: str = "") -> RepoState:
        return self._with_fallback(
            lambda t: t.repo_state(repo, branch_hint, etag)
        )

    def commits_between(
        self, repo: str, branch: str, base: str, head: str, paths: list[str], limit: int
    ) -> list[Commit]:
        return self._with_fallback(
            lambda t: t.commits_between(repo, branch, base, head, paths, limit)
        )

    def changed_paths(self, repo: str, base: str, head: str) -> set[str] | None:
        return self._with_fallback(lambda t: t.changed_paths(repo, base, head))

    def read_file(self, repo: str, ref: str, path: str) -> str | None:
        return self._with_fallback(lambda t: t.read_file(repo, ref, path))

    def commit_before(self, repo: str, branch: str, when_iso: str) -> str:
        return self._with_fallback(lambda t: t.commit_before(repo, branch, when_iso))


def build_client(
    transport: str,
    http: HttpClient,
    cache_dir: Path,
    token: str = "",
) -> GitHubClient:
    """Build a client for the requested transport.

    ``auto`` prefers the API (cheap, no local storage) and falls back to git
    the first time the API refuses — which is what happens in sandboxes where
    api.github.com is not reachable.
    """
    api = ApiTransport(http, token)
    git = GitTransport(cache_dir)
    if transport == "api":
        return GitHubClient(transport=api)
    if transport == "git":
        return GitHubClient(transport=git)
    return GitHubClient(transport=api, fallback=git)
