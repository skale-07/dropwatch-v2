"""Configuration: YAML files plus environment settings.

Three YAML files under ``config/`` (overridable) describe sources, priority
companies and role classification. Secrets never live in them — every
credential is read from the environment.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .normalization import normalize_company

DEFAULT_CONFIG_DIR = Path("config")


class ConfigError(ValueError):
    """Raised for a missing or malformed configuration file."""


# Keys that would put a credential or an endpoint in version control. The
# scanner reads every secret from the environment instead (see .env.example),
# so a configuration file has no legitimate use for any of these.
FORBIDDEN_KEYS = frozenset(
    {
        "url",
        "token",
        "secret",
        "password",
        "passwd",
        "webhook_url",
        "api_key",
        "apikey",
        "access_key",
        "private_key",
        "bot_token",
        "chat_id",
        "authorization",
        "credentials",
    }
)


def _reject_credentials(node: Any, path: Path, where: str = "") -> None:
    """Refuse any configuration that carries a credential-shaped key."""
    if isinstance(node, dict):
        for key, value in node.items():
            name = str(key).strip().lower()
            if name in FORBIDDEN_KEYS:
                raise ConfigError(
                    f"{path}: {where or 'top level'} contains the key {key!r}. "
                    "Credentials and endpoints belong in environment variables, "
                    "never in a configuration file."
                )
            _reject_credentials(value, path, f"{where}.{key}" if where else str(key))
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _reject_credentials(item, path, f"{where}[{index}]")


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(f"configuration file not found: {path}")
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    _reject_credentials(loaded, path)
    return loaded


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


# ------------------------------------------------------------------ sources


@dataclass
class FeedConfig:
    path: str
    kind: str = "markdown"
    role: str = "primary"
    section_terms: bool = False
    company_from_heading: bool = False
    category_from_heading: bool = False
    category: str = ""
    region: str = ""
    cycle_hint: str | None = None
    country_unknown: bool = False

    @property
    def is_primary(self) -> bool:
        return self.role == "primary"

    @property
    def is_enrichment(self) -> bool:
        return self.role == "enrichment"

    @property
    def is_fallback(self) -> bool:
        return self.role == "fallback"


@dataclass
class SourceConfig:
    id: str
    name: str
    repo: str
    adapter: str
    feeds: tuple[FeedConfig, ...]
    branch_hint: str = "main"
    cycle_hint: str = ""
    resolve_short_urls: bool = False
    enabled: bool = True

    @property
    def owner(self) -> str:
        return self.repo.split("/")[0]

    @property
    def name_only(self) -> str:
        return self.repo.split("/")[1]

    def feed(self, path: str) -> FeedConfig | None:
        for feed in self.feeds:
            if feed.path == path:
                return feed
        return None


@dataclass
class SourcesConfig:
    sources: tuple[SourceConfig, ...]
    timeout_seconds: int = 30
    max_bytes: int = 25 * 1024 * 1024
    user_agent: str = "dropwatch/2.0"

    def enabled(self) -> list[SourceConfig]:
        return [s for s in self.sources if s.enabled]

    def by_id(self, source_id: str) -> SourceConfig | None:
        for source in self.sources:
            if source.id == source_id:
                return source
        return None

    @property
    def feed_count(self) -> int:
        return sum(len(s.feeds) for s in self.sources)


def load_sources(path: Path) -> SourcesConfig:
    doc = _read_yaml(path)
    defaults = doc.get("defaults") or {}
    raw_sources = doc.get("sources")
    if not raw_sources or not isinstance(raw_sources, list):
        raise ConfigError(f"{path}: 'sources' must be a non-empty list")

    sources: list[SourceConfig] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_sources):
        where = f"{path}: sources[{index}]"
        if not isinstance(raw, dict):
            raise ConfigError(f"{where} must be a mapping")
        source_id = str(raw.get("id") or "").strip()
        repo = str(raw.get("repo") or "").strip()
        if not source_id:
            raise ConfigError(f"{where}.id is required")
        if repo.count("/") != 1:
            raise ConfigError(f"{where}.repo must be 'owner/name', got {repo!r}")
        if source_id in seen:
            raise ConfigError(f"{where}: duplicate source id {source_id!r}")
        seen.add(source_id)
        raw_feeds = raw.get("feeds") or []
        if not isinstance(raw_feeds, list) or not raw_feeds:
            raise ConfigError(f"{where}.feeds must be a non-empty list")
        feeds = []
        for feed_index, raw_feed in enumerate(raw_feeds):
            if not isinstance(raw_feed, dict) or not raw_feed.get("path"):
                raise ConfigError(f"{where}.feeds[{feed_index}] needs a path")
            kind = str(raw_feed.get("kind") or "markdown")
            if kind not in {"markdown", "json"}:
                raise ConfigError(
                    f"{where}.feeds[{feed_index}].kind must be markdown or json"
                )
            role = str(raw_feed.get("role") or "primary")
            if role not in {"primary", "enrichment", "fallback"}:
                raise ConfigError(
                    f"{where}.feeds[{feed_index}].role must be primary, "
                    "enrichment or fallback"
                )
            feeds.append(
                FeedConfig(
                    path=str(raw_feed["path"]),
                    kind=kind,
                    role=role,
                    section_terms=bool(raw_feed.get("section_terms", False)),
                    company_from_heading=bool(raw_feed.get("company_from_heading", False)),
                    category_from_heading=bool(raw_feed.get("category_from_heading", False)),
                    category=str(raw_feed.get("category") or ""),
                    region=str(raw_feed.get("region") or ""),
                    cycle_hint=raw_feed.get("cycle_hint"),
                    country_unknown=bool(raw_feed.get("country_unknown", False)),
                )
            )
        sources.append(
            SourceConfig(
                id=source_id,
                name=str(raw.get("name") or repo),
                repo=repo,
                adapter=str(raw.get("adapter") or source_id),
                feeds=tuple(feeds),
                branch_hint=str(raw.get("branch_hint") or "main"),
                cycle_hint=str(raw.get("cycle_hint") or ""),
                resolve_short_urls=bool(raw.get("resolve_short_urls", False)),
                enabled=bool(raw.get("enabled", True)),
            )
        )
    return SourcesConfig(
        sources=tuple(sources),
        timeout_seconds=int(defaults.get("timeout_seconds", 30)),
        max_bytes=int(defaults.get("max_bytes", 25 * 1024 * 1024)),
        user_agent=str(defaults.get("user_agent", "dropwatch/2.0")),
    )


# ---------------------------------------------------------------- companies


@dataclass
class CompanyConfig:
    """Priority employers plus alias resolution."""

    # normalized alias -> canonical display name
    alias_map: dict[str, str] = field(default_factory=dict)
    # normalized canonical -> display name
    priority: dict[str, str] = field(default_factory=dict)
    groups: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def canonical_name(self, company: str) -> str:
        """Display name after alias resolution (original text if unknown)."""
        key = normalize_company(company)
        if not key:
            return company.strip()
        canonical = self.alias_map.get(key)
        if canonical:
            return canonical
        if key in self.priority:
            return self.priority[key]
        return company.strip()

    def canonical_key(self, company: str) -> str:
        """Normalized key after alias resolution."""
        return normalize_company(self.canonical_name(company))

    def is_priority(self, company: str) -> bool:
        """Exact match on the canonical key — never a substring match."""
        key = self.canonical_key(company)
        return bool(key) and key in self.priority

    @property
    def priority_count(self) -> int:
        return len(self.priority)


def load_companies(path: Path) -> CompanyConfig:
    doc = _read_yaml(path)
    aliases_raw = doc.get("aliases") or {}
    if not isinstance(aliases_raw, dict):
        raise ConfigError(f"{path}: 'aliases' must be a mapping")
    alias_map: dict[str, str] = {}
    for canonical, alternatives in aliases_raw.items():
        canonical_name = str(canonical).strip()
        alias_map[normalize_company(canonical_name)] = canonical_name
        for alternative in alternatives or []:
            alias_map[normalize_company(str(alternative))] = canonical_name

    priority_raw = doc.get("priority_companies") or {}
    if not isinstance(priority_raw, dict):
        raise ConfigError(f"{path}: 'priority_companies' must be a mapping of groups")
    priority: dict[str, str] = {}
    groups: dict[str, tuple[str, ...]] = {}
    for group, members in priority_raw.items():
        names = tuple(str(m).strip() for m in (members or []))
        groups[str(group)] = names
        for name in names:
            canonical = alias_map.get(normalize_company(name), name)
            priority[normalize_company(canonical)] = canonical
            # An alias listed directly as a priority company (e.g. "Cursor")
            # must also resolve when it appears verbatim.
            priority.setdefault(normalize_company(name), canonical)
    if not priority:
        raise ConfigError(f"{path}: no priority companies configured")
    return CompanyConfig(alias_map=alias_map, priority=priority, groups=groups)


# ----------------------------------------------------------- classification


@dataclass
class CategoryRules:
    key: str
    label: str
    include: tuple[re.Pattern[str], ...]
    requires_engineering_context: bool = False


@dataclass
class ClassificationConfig:
    internship_markers: tuple[re.Pattern[str], ...]
    not_internship: tuple[re.Pattern[str], ...]
    categories: tuple[CategoryRules, ...]
    exclude: dict[str, tuple[re.Pattern[str], ...]]
    engineering_context: tuple[re.Pattern[str], ...]
    excluded_category_hints: tuple[str, ...]


def _compile_all(patterns: Any, where: str) -> tuple[re.Pattern[str], ...]:
    if patterns is None:
        return ()
    if not isinstance(patterns, list):
        raise ConfigError(f"{where} must be a list of regular expressions")
    compiled = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(str(pattern), re.IGNORECASE))
        except re.error as exc:
            raise ConfigError(f"{where}: invalid pattern {pattern!r}: {exc}") from exc
    return tuple(compiled)


def load_classification(path: Path) -> ClassificationConfig:
    doc = _read_yaml(path)
    categories_raw = doc.get("categories") or {}
    if not isinstance(categories_raw, dict) or not categories_raw:
        raise ConfigError(f"{path}: 'categories' must be a non-empty mapping")
    categories = []
    for key, raw in categories_raw.items():
        if not isinstance(raw, dict):
            raise ConfigError(f"{path}: categories.{key} must be a mapping")
        categories.append(
            CategoryRules(
                key=str(key),
                label=str(raw.get("label") or key),
                include=_compile_all(raw.get("include"), f"{path}: categories.{key}.include"),
                requires_engineering_context=bool(
                    raw.get("requires_engineering_context", False)
                ),
            )
        )
    exclude_raw = doc.get("exclude") or {}
    if not isinstance(exclude_raw, dict):
        raise ConfigError(f"{path}: 'exclude' must be a mapping of groups")
    exclude = {
        str(group): _compile_all(patterns, f"{path}: exclude.{group}")
        for group, patterns in exclude_raw.items()
    }
    return ClassificationConfig(
        internship_markers=_compile_all(
            doc.get("internship_markers"), f"{path}: internship_markers"
        ),
        not_internship=_compile_all(doc.get("not_internship"), f"{path}: not_internship"),
        categories=tuple(categories),
        exclude=exclude,
        engineering_context=_compile_all(
            doc.get("engineering_context"), f"{path}: engineering_context"
        ),
        excluded_category_hints=tuple(
            str(hint).lower() for hint in (doc.get("excluded_category_hints") or [])
        ),
    )


# ------------------------------------------------------------------ runtime


@dataclass
class Settings:
    """Everything the scanner needs, assembled from YAML plus environment."""

    config_dir: Path
    sources: SourcesConfig
    companies: CompanyConfig
    classification: ClassificationConfig

    state_dir: Path = Path("state")
    data_dir: Path = Path("frontend/data")
    github_token: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    dashboard_url: str = ""
    scan_interval_minutes: int = 60
    first_run_lookback_hours: int = 2
    graduation_year: int = 2029
    alert_all_fall_roles: bool = False
    dry_run: bool = True
    transport: str = "auto"
    max_commits_per_feed: int = 200
    verification_enabled: bool = True
    verification_budget: int = 25
    verification_ttl_hours: int = 72
    http_concurrency: int = 4

    @property
    def db_path(self) -> Path:
        return self.state_dir / "dropwatch.sqlite3"

    @property
    def mirror_dir(self) -> Path:
        return self.state_dir / "repos"

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)


def load_settings(
    config_dir: str | os.PathLike[str] | None = None,
    state_dir: str | os.PathLike[str] | None = None,
    dry_run: bool | None = None,
) -> Settings:
    """Load all configuration, applying environment overrides."""
    directory = Path(config_dir or os.environ.get("DROPWATCH_CONFIG_DIR") or DEFAULT_CONFIG_DIR)
    sources = load_sources(directory / "sources.yaml")
    companies = load_companies(directory / "companies.yaml")
    classification = load_classification(directory / "classification.yaml")

    resolved_state = Path(
        state_dir or os.environ.get("DROPWATCH_STATE_DIR") or "state"
    )
    settings = Settings(
        config_dir=directory,
        sources=sources,
        companies=companies,
        classification=classification,
        state_dir=resolved_state,
        data_dir=Path(os.environ.get("DROPWATCH_DATA_DIR") or "frontend/data"),
        github_token=os.environ.get("GITHUB_TOKEN", "").strip(),
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
        dashboard_url=os.environ.get("DASHBOARD_URL", "").strip(),
        scan_interval_minutes=env_int("SCAN_INTERVAL_MINUTES", 60),
        first_run_lookback_hours=env_int("FIRST_RUN_LOOKBACK_HOURS", 2),
        graduation_year=env_int("GRADUATION_YEAR", 2029),
        alert_all_fall_roles=env_flag("ALERT_ALL_FALL_ROLES", False),
        dry_run=env_flag("DRY_RUN", True) if dry_run is None else dry_run,
        transport=os.environ.get("DROPWATCH_TRANSPORT", "auto").strip().lower() or "auto",
        max_commits_per_feed=env_int("DROPWATCH_MAX_COMMITS", 200),
        verification_enabled=env_flag("DROPWATCH_VERIFY", True),
        verification_budget=env_int("DROPWATCH_VERIFY_BUDGET", 25),
        verification_ttl_hours=env_int("DROPWATCH_VERIFY_TTL_HOURS", 72),
        http_concurrency=env_int("DROPWATCH_HTTP_CONCURRENCY", 4),
    )
    return settings
