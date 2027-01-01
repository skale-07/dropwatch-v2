"""Config hygiene, state durability, dataset export and the CLI surface."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dropwatch import cli
from dropwatch.config import (
    ConfigError,
    load_classification,
    load_companies,
    load_sources,
)
from dropwatch.export import build_dataset, write_dataset
from dropwatch.models import Job, Term
from dropwatch.storage import SCHEMA_VERSION, open_storage

from .conftest import CONFIG_DIR, make_job

# ------------------------------------------------------------------ config


def test_the_shipped_configuration_loads():
    sources = load_sources(CONFIG_DIR / "sources.yaml")
    companies = load_companies(CONFIG_DIR / "companies.yaml")
    classification = load_classification(CONFIG_DIR / "classification.yaml")

    assert len(sources.sources) == 10
    primary = [f for s in sources.sources for f in s.feeds if f.is_primary]
    assert len(primary) == 20
    assert companies.priority
    assert classification.categories


def test_every_source_declares_a_known_adapter():
    from dropwatch.adapters import ADAPTERS

    for source in load_sources(CONFIG_DIR / "sources.yaml").sources:
        assert source.adapter in ADAPTERS, source.id
        assert source.repo.count("/") == 1
        assert source.feeds


def test_source_ids_are_unique():
    ids = [s.id for s in load_sources(CONFIG_DIR / "sources.yaml").sources]
    assert len(ids) == len(set(ids))


def test_configuration_may_not_contain_credentials(tmp_path: Path):
    bad = tmp_path / "sources.yaml"
    bad.write_text(
        "sources:\n  - id: x\n    repo: a/b\n    adapter: simplify\n"
        "    token: secret-value\n    feeds:\n      - path: README.md\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc:
        load_sources(bad)
    assert "token" in str(exc.value).lower()


@pytest.mark.parametrize("key", ["url", "token", "secret", "password", "webhook_url", "api_key"])
def test_credential_like_keys_are_rejected(tmp_path: Path, key: str):
    bad = tmp_path / "sources.yaml"
    bad.write_text(
        f"sources:\n  - id: x\n    repo: a/b\n    adapter: simplify\n"
        f"    {key}: value\n    feeds:\n      - path: README.md\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_sources(bad)


def test_settings_read_the_documented_environment_variables(settings, monkeypatch, tmp_path):
    from dropwatch.config import load_settings

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100999")
    monkeypatch.setenv("GRADUATION_YEAR", "2029")
    monkeypatch.setenv("ALERT_ALL_FALL_ROLES", "false")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("FIRST_RUN_LOOKBACK_HOURS", "2")

    loaded = load_settings(config_dir=settings.config_dir, state_dir=tmp_path / "s")
    assert loaded.telegram_configured
    assert loaded.graduation_year == 2029
    assert loaded.alert_all_fall_roles is False
    assert loaded.dry_run is True
    assert loaded.first_run_lookback_hours == 2


def test_alert_all_fall_roles_is_off_by_default(settings):
    assert settings.alert_all_fall_roles is False


def test_no_configuration_file_contains_a_token_like_value():
    for name in ("sources.yaml", "companies.yaml", "classification.yaml"):
        text = (CONFIG_DIR / name).read_text(encoding="utf-8").lower()
        for needle in ("bot_token", "api_key", "secret", "password", "ghp_"):
            assert needle not in text, f"{name} mentions {needle}"


# ----------------------------------------------------------------- storage


def test_schema_version_is_recorded(settings):
    with open_storage(settings.db_path) as store:
        assert store.schema_version() == SCHEMA_VERSION


def test_state_survives_reopening(settings):
    job = make_job()
    with open_storage(settings.db_path) as store:
        store.save_job(job, keys=["ats:stripe:1"])
        store.set_alias("https://short/1", "https://long/1")

    with open_storage(settings.db_path) as store:
        assert store.get_job(job.job_id) is not None
        assert store.find_job_by_key("ats:stripe:1") is not None
        assert store.get_alias("https://short/1") == "https://long/1"


def test_migrations_run_on_every_open(settings):
    with open_storage(settings.db_path) as store:
        store.conn.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
        store.conn.commit()
    with open_storage(settings.db_path) as store:
        assert store.schema_version() == SCHEMA_VERSION


def test_jobs_round_trip_through_json(settings, storage):
    job = make_job(
        locations=["New York, NY", "Seattle, WA"],
        source_repositories=["a/b", "c/d"],
        notes=["merged"],
    )
    storage.save_job(job)
    restored = storage.get_job(job.job_id)
    assert restored is not None
    assert restored.to_dict() == job.to_dict()
    assert Job.from_dict(json.loads(job.to_json())).to_dict() == job.to_dict()


def test_scan_history_is_trimmed(settings, storage):
    for index in range(12):
        storage.record_scan({"n": index}, ok=True, dry_run=False)
    storage.trim_scans(5)
    assert len(storage.recent_scans(limit=50)) == 5


# ------------------------------------------------------------------ export


def test_dataset_has_the_fields_the_dashboard_needs(settings, storage):
    storage.save_job(make_job(term=Term.FALL_2027, priority=True))
    storage.save_job(make_job(company="Other Co", title="Data Engineer Intern"))

    dataset = build_dataset(settings, storage)
    assert dataset["summary"]["total_active"] == 2
    assert dataset["summary"]["fall_2027"] == 1
    assert dataset["summary"]["priority"] == 1
    assert {"company", "title", "term", "url", "priority", "sources"} <= set(
        dataset["jobs"][0]
    )
    # Fall 2027 sorts first.
    assert dataset["jobs"][0]["term"] == "fall_2027"


def test_dataset_is_written_atomically(settings, storage, tmp_path):
    storage.save_job(make_job())
    result = write_dataset(settings, storage, directory=tmp_path / "data")
    written = json.loads((tmp_path / "data" / "jobs.json").read_text(encoding="utf-8"))
    assert written["jobs"]
    assert result.jobs == 1
    assert not list((tmp_path / "data").glob("*.tmp"))


def test_dataset_contains_no_credentials(settings, storage, tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:SECRET")
    storage.save_job(make_job())
    write_dataset(settings, storage, directory=tmp_path / "data")
    text = (tmp_path / "data" / "jobs.json").read_text(encoding="utf-8")
    assert "SECRET" not in text
    assert "TELEGRAM" not in text.upper()


# --------------------------------------------------------------------- cli


def test_cli_help_lists_the_documented_commands(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = capsys.readouterr().out
    for command in ("scan", "sources", "health", "test-notification", "export", "history"):
        assert command in out


def test_scan_defaults_to_dry_run():
    args = cli.build_parser().parse_args(["scan"])
    assert args.live is False
    assert args.dry_run is True


def test_live_requires_a_successful_scan_first(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda **kwargs: settings)
    code = cli.main(["--state-dir", str(settings.state_dir), "scan", "--live"])
    assert code == cli.EXIT_CONFIG
    assert "dry run" in capsys.readouterr().err.lower()


def test_test_notification_dry_run_prints_without_credentials(
    settings, monkeypatch, capsys
):
    monkeypatch.setattr(cli, "load_settings", lambda **kwargs: settings)
    code = cli.main(["test-notification", "--dry-run"])
    assert code == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "DRY RUN" in out.upper()


def test_test_notification_fails_loudly_without_credentials(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda **kwargs: settings)
    code = cli.main(["test-notification"])
    assert code == cli.EXIT_FAILURE
    assert "TELEGRAM" in capsys.readouterr().err.upper()


def test_health_reports_state(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda **kwargs: settings)
    assert cli.main(["health", "--json"]) == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"]["jobs"] == 0
    assert payload["telegram_configured"] is False


def test_sources_lists_every_configured_feed(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda **kwargs: settings)
    assert cli.main(["sources", "--json"]) == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["repo"] == "example/test-internships"
    assert len(payload[0]["feeds"]) == 2


def test_reset_requires_a_target(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda **kwargs: settings)
    assert cli.main(["reset"]) == cli.EXIT_CONFIG


def test_unknown_source_is_rejected(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda **kwargs: settings)
    assert cli.main(["reset", "--source", "nope"]) == cli.EXIT_CONFIG
    assert "unknown" in capsys.readouterr().err.lower()
