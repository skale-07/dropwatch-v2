"""Configuration loading and validation.

Configuration is a YAML (or JSON) document. Secrets are NEVER stored in the
config file: every notifier reads its endpoint/token from an environment
variable named in the config (``url_env``, ``token_env``, ...).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATHS = (
    "config/dropwatch.yml",
    "config/dropwatch.yaml",
    "config/dropwatch.json",
)

DEFAULT_LISTING_PATHS = (
    ".github/scripts/listings.json",
    "README.md",
)

_ENV_VAR_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")


class ConfigError(ValueError):
    """Raised when the configuration file is missing or malformed."""


@dataclass
class SourceConfig:
    """A GitHub repository to watch."""

    name: str
    repo: str
    branch: str = "main"
    listing_paths: tuple[str, ...] = DEFAULT_LISTING_PATHS
    enabled: bool = True
    max_commits_per_run: int = 200
    clone_url: str = ""
    # On the very first run there is no baseline commit. Notifying on the
    # entire backlog would be useless noise, so by default the first run only
    # records the baseline.
    seed_without_notifying: bool = True

    @property
    def url(self) -> str:
        if self.clone_url:
            return self.clone_url
        return f"https://github.com/{self.repo}.git"

    @property
    def slug(self) -> str:
        return re.sub(r"[^a-z0-9._-]+", "-", self.name.lower()).strip("-")


@dataclass
class NotifierConfig:
    """One notification destination.

    ``kind`` is one of ``slack``, ``webhook`` or ``stdout``. Slack and webhook
    read their URL from ``url_env``; nothing secret lives in this object.
    """

    kind: str
    name: str = ""
    url_env: str = ""
    enabled: bool = True
    headers: dict[str, str] = field(default_factory=dict)
    header_env: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float = 15.0
    max_attempts: int = 4
    backoff_seconds: float = 2.0
    backoff_max_seconds: float = 30.0
    max_listings_per_message: int = 25

    def resolved_url(self) -> str:
        if not self.url_env:
            return ""
        return os.environ.get(self.url_env, "").strip()

    def resolved_headers(self) -> dict[str, str]:
        headers = dict(self.headers)
        for header, env_name in self.header_env.items():
            value = os.environ.get(env_name, "").strip()
            if value:
                headers[header] = value
        return headers


@dataclass
class FilterConfig:
    """Employer watchlist and listing filters."""

    employers: tuple[str, ...] = ()
    employer_patterns: tuple[str, ...] = ()
    match_all_employers: bool = False
    title_keywords: tuple[str, ...] = ()
    title_exclude: tuple[str, ...] = ()
    location_keywords: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    require_active: bool = True
    require_sponsorship: bool = False


@dataclass
class Config:
    """Top-level configuration."""

    sources: tuple[SourceConfig, ...]
    notifiers: tuple[NotifierConfig, ...]
    filters: FilterConfig
    state_dir: Path = Path("state")
    state_db: str = "dropwatch.sqlite3"
    history_limit: int = 500
    dedupe_ttl_days: int = 120
    path: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.state_dir / self.state_db

    @property
    def cache_dir(self) -> Path:
        return self.state_dir / "repos"

    def enabled_sources(self) -> list[SourceConfig]:
        return [s for s in self.sources if s.enabled]

    def enabled_notifiers(self) -> list[NotifierConfig]:
        return [n for n in self.notifiers if n.enabled]


def _load_document(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        return json.loads(text)
    try:
        import yaml  # type: ignore[import-untyped]
    except ModuleNotFoundError as exc:  # pragma: no cover - env dependent
        raise ConfigError(
            f"PyYAML is required to read {path}. Install it (pip install -e .) "
            "or use a .json config file."
        ) from exc
    loaded = yaml.safe_load(text)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ConfigError(f"{path}: top level of the config must be a mapping")
    return loaded


def _str_tuple(value: Any, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if not isinstance(value, list):
        raise ConfigError(f"{where} must be a list of strings")
    out = []
    for item in value:
        if not isinstance(item, (str, int, float)):
            raise ConfigError(f"{where} must be a list of strings")
        out.append(str(item))
    return tuple(out)


def _check_env_name(name: str, where: str) -> None:
    if not _ENV_VAR_NAME.match(name):
        raise ConfigError(
            f"{where}: {name!r} does not look like an environment variable name "
            "(expected UPPER_SNAKE_CASE). Credentials must never be inlined in "
            "the config file."
        )


def _parse_source(raw: Any, index: int) -> SourceConfig:
    where = f"sources[{index}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a mapping")
    repo = raw.get("repo")
    if not repo or not isinstance(repo, str) or repo.count("/") != 1:
        raise ConfigError(f"{where}.repo must be given as 'owner/name'")
    listing_paths = _str_tuple(raw.get("listing_paths"), f"{where}.listing_paths")
    return SourceConfig(
        name=str(raw.get("name") or repo),
        repo=repo,
        branch=str(raw.get("branch") or "main"),
        listing_paths=listing_paths or DEFAULT_LISTING_PATHS,
        enabled=bool(raw.get("enabled", True)),
        max_commits_per_run=int(raw.get("max_commits_per_run", 200)),
        clone_url=str(raw.get("clone_url") or ""),
        seed_without_notifying=bool(raw.get("seed_without_notifying", True)),
    )


def _parse_notifier(raw: Any, index: int) -> NotifierConfig:
    where = f"notifiers[{index}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a mapping")
    kind = str(raw.get("kind") or "").lower()
    if kind not in {"slack", "webhook", "stdout"}:
        raise ConfigError(f"{where}.kind must be one of slack, webhook, stdout")
    for forbidden in ("url", "token", "webhook_url", "secret", "password"):
        if forbidden in raw:
            raise ConfigError(
                f"{where}.{forbidden} is not allowed: point at an environment "
                f"variable with '{where}.url_env' instead of inlining a secret."
            )
    url_env = str(raw.get("url_env") or "")
    if kind in {"slack", "webhook"}:
        if not url_env:
            raise ConfigError(f"{where}.url_env is required for kind={kind}")
        _check_env_name(url_env, where)
    header_env_raw = raw.get("header_env") or {}
    if not isinstance(header_env_raw, dict):
        raise ConfigError(f"{where}.header_env must be a mapping")
    header_env = {}
    for header, env_name in header_env_raw.items():
        _check_env_name(str(env_name), f"{where}.header_env.{header}")
        header_env[str(header)] = str(env_name)
    headers_raw = raw.get("headers") or {}
    if not isinstance(headers_raw, dict):
        raise ConfigError(f"{where}.headers must be a mapping")
    return NotifierConfig(
        kind=kind,
        name=str(raw.get("name") or kind),
        url_env=url_env,
        enabled=bool(raw.get("enabled", True)),
        headers={str(k): str(v) for k, v in headers_raw.items()},
        header_env=header_env,
        timeout_seconds=float(raw.get("timeout_seconds", 15.0)),
        max_attempts=max(1, int(raw.get("max_attempts", 4))),
        backoff_seconds=float(raw.get("backoff_seconds", 2.0)),
        backoff_max_seconds=float(raw.get("backoff_max_seconds", 30.0)),
        max_listings_per_message=max(1, int(raw.get("max_listings_per_message", 25))),
    )


def _parse_filters(raw: Any) -> FilterConfig:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("filters must be a mapping")
    return FilterConfig(
        employers=_str_tuple(raw.get("employers"), "filters.employers"),
        employer_patterns=_str_tuple(
            raw.get("employer_patterns"), "filters.employer_patterns"
        ),
        match_all_employers=bool(raw.get("match_all_employers", False)),
        title_keywords=_str_tuple(raw.get("title_keywords"), "filters.title_keywords"),
        title_exclude=_str_tuple(raw.get("title_exclude"), "filters.title_exclude"),
        location_keywords=_str_tuple(
            raw.get("location_keywords"), "filters.location_keywords"
        ),
        terms=_str_tuple(raw.get("terms"), "filters.terms"),
        categories=_str_tuple(raw.get("categories"), "filters.categories"),
        require_active=bool(raw.get("require_active", True)),
        require_sponsorship=bool(raw.get("require_sponsorship", False)),
    )


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    """Load and validate the configuration document.

    With no path, the first existing entry of :data:`DEFAULT_CONFIG_PATHS`
    (relative to the working directory) is used.
    """
    if path is None:
        for candidate in DEFAULT_CONFIG_PATHS:
            if Path(candidate).is_file():
                path = candidate
                break
        else:
            raise ConfigError(
                "No config file found. Looked for: "
                + ", ".join(DEFAULT_CONFIG_PATHS)
                + ". Copy config/dropwatch.example.yml to config/dropwatch.yml."
            )
    config_path = Path(path)
    if not config_path.is_file():
        raise ConfigError(f"Config file not found: {config_path}")

    doc = _load_document(config_path)

    sources_raw = doc.get("sources")
    if not sources_raw:
        raise ConfigError(f"{config_path}: at least one entry in 'sources' is required")
    if not isinstance(sources_raw, list):
        raise ConfigError(f"{config_path}: 'sources' must be a list")
    sources = tuple(_parse_source(raw, i) for i, raw in enumerate(sources_raw))

    seen: set[str] = set()
    for source in sources:
        if source.slug in seen:
            raise ConfigError(f"duplicate source name: {source.name}")
        seen.add(source.slug)

    notifiers_raw = doc.get("notifiers") or []
    if not isinstance(notifiers_raw, list):
        raise ConfigError(f"{config_path}: 'notifiers' must be a list")
    notifiers = tuple(_parse_notifier(raw, i) for i, raw in enumerate(notifiers_raw))

    state_raw = doc.get("state") or {}
    if not isinstance(state_raw, dict):
        raise ConfigError(f"{config_path}: 'state' must be a mapping")

    return Config(
        sources=sources,
        notifiers=notifiers,
        filters=_parse_filters(doc.get("filters")),
        state_dir=Path(str(state_raw.get("dir") or "state")),
        state_db=str(state_raw.get("database") or "dropwatch.sqlite3"),
        history_limit=int(state_raw.get("history_limit", 500)),
        dedupe_ttl_days=int(state_raw.get("dedupe_ttl_days", 120)),
        path=config_path,
    )
