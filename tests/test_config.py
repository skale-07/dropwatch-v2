from __future__ import annotations

from pathlib import Path

import pytest

from dropwatch.config import ConfigError, load_config

MINIMAL = """
sources:
  - name: s1
    repo: owner/name
    branch: dev
filters:
  employers: [Stripe]
notifiers:
  - kind: slack
    url_env: DROPWATCH_SLACK_WEBHOOK_URL
state:
  dir: statedir
"""


def write(tmp_path: Path, text: str, name: str = "dropwatch.yml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_load_minimal_config(tmp_path: Path):
    config = load_config(write(tmp_path, MINIMAL))
    assert len(config.sources) == 1
    source = config.sources[0]
    assert source.repo == "owner/name"
    assert source.branch == "dev"
    assert source.url == "https://github.com/owner/name.git"
    assert source.listing_paths[0].endswith("listings.json")
    assert config.state_dir == Path("statedir")
    assert config.db_path == Path("statedir/dropwatch.sqlite3")
    assert config.notifiers[0].kind == "slack"


def test_json_config_is_accepted(tmp_path: Path):
    path = write(
        tmp_path,
        '{"sources": [{"repo": "o/n"}], "filters": {"employers": ["A"]}}',
        name="dropwatch.json",
    )
    config = load_config(path)
    assert config.sources[0].name == "o/n"


def test_missing_config_is_an_error(tmp_path: Path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yml")


def test_sources_are_required(tmp_path: Path):
    with pytest.raises(ConfigError, match="sources"):
        load_config(write(tmp_path, "filters:\n  employers: [A]\n"))


def test_repo_must_be_owner_slash_name(tmp_path: Path):
    with pytest.raises(ConfigError, match="owner/name"):
        load_config(write(tmp_path, "sources:\n  - repo: justaname\n"))


def test_duplicate_source_names_rejected(tmp_path: Path):
    text = "sources:\n  - {name: dup, repo: a/b}\n  - {name: dup, repo: c/d}\n"
    with pytest.raises(ConfigError, match="duplicate source"):
        load_config(write(tmp_path, text))


def test_inline_secret_is_refused(tmp_path: Path):
    text = (
        "sources:\n  - repo: o/n\n"
        "notifiers:\n  - kind: slack\n    url: https://hooks.slack.com/services/XXX\n"
    )
    with pytest.raises(ConfigError, match="not allowed"):
        load_config(write(tmp_path, text))


def test_token_key_is_refused(tmp_path: Path):
    text = "sources:\n  - repo: o/n\nnotifiers:\n  - kind: webhook\n    token: abc\n"
    with pytest.raises(ConfigError, match="not allowed"):
        load_config(write(tmp_path, text))


def test_url_env_required_for_http_notifiers(tmp_path: Path):
    text = "sources:\n  - repo: o/n\nnotifiers:\n  - kind: webhook\n"
    with pytest.raises(ConfigError, match="url_env is required"):
        load_config(write(tmp_path, text))


def test_url_env_must_look_like_env_var(tmp_path: Path):
    text = (
        "sources:\n  - repo: o/n\n"
        "notifiers:\n  - kind: slack\n    url_env: https://hooks.slack.com/x\n"
    )
    with pytest.raises(ConfigError, match="environment variable name"):
        load_config(write(tmp_path, text))


def test_unknown_notifier_kind(tmp_path: Path):
    text = "sources:\n  - repo: o/n\nnotifiers:\n  - kind: carrier-pigeon\n"
    with pytest.raises(ConfigError, match="kind must be one of"):
        load_config(write(tmp_path, text))


def test_stdout_notifier_needs_no_env(tmp_path: Path):
    text = "sources:\n  - repo: o/n\nnotifiers:\n  - kind: stdout\n"
    config = load_config(write(tmp_path, text))
    assert config.notifiers[0].resolved_url() == ""


def test_notifier_url_and_headers_come_from_environment(tmp_path: Path, monkeypatch):
    text = (
        "sources:\n  - repo: o/n\n"
        "notifiers:\n  - kind: webhook\n    url_env: MY_HOOK\n"
        "    header_env: {Authorization: MY_TOKEN}\n"
    )
    config = load_config(write(tmp_path, text))
    monkeypatch.setenv("MY_HOOK", "https://example.invalid/hook")
    monkeypatch.setenv("MY_TOKEN", "Bearer s3cret")
    notifier = config.notifiers[0]
    assert notifier.resolved_url() == "https://example.invalid/hook"
    assert notifier.resolved_headers() == {"Authorization": "Bearer s3cret"}


def test_shipped_example_config_is_valid():
    config = load_config(Path(__file__).resolve().parents[1] / "config" / "dropwatch.example.yml")
    assert config.enabled_sources()
    assert any(n.kind == "slack" for n in config.notifiers)
    # No notifier may carry a literal URL.
    for notifier in config.notifiers:
        assert "http" not in notifier.url_env.lower()


def test_shipped_default_config_is_valid():
    config = load_config(Path(__file__).resolve().parents[1] / "config" / "dropwatch.yml")
    assert config.enabled_sources()
