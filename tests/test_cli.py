from __future__ import annotations

import json
from pathlib import Path

import pytest

from dropwatch.cli import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK, main

from .conftest import FakeUpstream, listing_record


@pytest.fixture
def project(tmp_path: Path, upstream: FakeUpstream, monkeypatch):
    """A working config file pointed at a local fake upstream."""
    upstream.write_listings([listing_record("Stripe", "SWE Intern")], "seed")
    config_path = tmp_path / "dropwatch.yml"
    config_path.write_text(
        f"""
sources:
  - name: test-source
    repo: example/fake
    branch: {upstream.branch}
    clone_url: {upstream.path}
    listing_paths:
      - {FakeUpstream.LISTING_PATH}
      - README.md
filters:
  employers: [Stripe]
  title_keywords: [intern]
notifiers:
  - name: console
    kind: stdout
state:
  dir: {tmp_path / "state"}
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    return config_path, upstream


def run(config_path: Path, *args: str) -> int:
    return main(["--config", str(config_path), *args])


def test_check_passes_for_valid_config(project, capsys):
    config_path, _ = project
    assert run(config_path, "check") == EXIT_OK
    out = capsys.readouterr().out
    assert "all checks passed" in out
    assert "watchlist entries : 1" in out


def test_check_fails_when_webhook_env_missing(tmp_path, project, capsys, monkeypatch):
    config_path, _ = project
    config_path.write_text(
        config_path.read_text().replace(
            "  - name: console\n    kind: stdout\n",
            "  - name: console\n    kind: stdout\n  - name: slack\n"
            "    kind: slack\n    url_env: MISSING_HOOK_URL\n",
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("MISSING_HOOK_URL", raising=False)
    assert run(config_path, "check") == EXIT_FAILURE
    assert "MISSING_HOOK_URL is not set" in capsys.readouterr().out


def test_scan_defaults_to_dry_run(project, capsys):
    config_path, _ = project
    assert run(config_path, "scan") == EXIT_OK
    out = capsys.readouterr().out
    assert "[DRY RUN]" in out


def test_live_requires_a_prior_successful_scan(project, capsys):
    config_path, _ = project
    assert run(config_path, "scan", "--live") == EXIT_CONFIG
    assert "Run a dry run first" in capsys.readouterr().err


def test_live_allowed_after_recorded_dry_run(project, capsys):
    config_path, upstream = project
    assert run(config_path, "scan", "--record-dry-run") == EXIT_OK
    capsys.readouterr()
    assert run(config_path, "scan", "--live") == EXIT_OK
    out = capsys.readouterr().out
    assert "[LIVE]" in out
    assert "baseline recorded" in out


def test_live_refused_when_env_disables_it(project, monkeypatch, capsys):
    config_path, _ = project
    monkeypatch.setenv("DROPWATCH_ALLOW_LIVE", "false")
    assert run(config_path, "scan", "--live", "--force") == EXIT_CONFIG
    assert "DROPWATCH_ALLOW_LIVE" in capsys.readouterr().err


def test_scan_json_output_and_report_file(project, tmp_path, capsys):
    config_path, _ = project
    out_file = tmp_path / "report.json"
    assert run(config_path, "scan", "--json", "--output", str(out_file)) == EXIT_OK
    payload = json.loads(capsys.readouterr().out.split("\nreport written")[0])
    assert payload["dry_run"] is True
    assert payload["sources"][0]["source"] == "test-source"
    assert json.loads(out_file.read_text())["dry_run"] is True


def test_full_lifecycle_through_the_cli(project, capsys):
    config_path, upstream = project
    # Seed baseline.
    assert run(config_path, "scan", "--live", "--force") == EXIT_OK
    capsys.readouterr()

    upstream.write_listings(
        [
            listing_record("Stripe", "SWE Intern"),
            listing_record("Stripe", "Compiler Intern"),
        ],
        "add compiler role",
    )
    # Dry run sees the new role and changes nothing.
    assert run(config_path, "scan") == EXIT_OK
    assert "Compiler Intern" in capsys.readouterr().out
    assert run(config_path, "scan", "--live") == EXIT_OK
    assert "Compiler Intern" in capsys.readouterr().out
    # Now deduplicated.
    assert run(config_path, "scan", "--live") == EXIT_OK
    out = capsys.readouterr().out
    assert "no new commits" in out

    assert run(config_path, "history", "--json") == EXIT_OK
    history = json.loads(capsys.readouterr().out)
    assert len(history) >= 3
    assert history[0]["dry_run"] == 0

    assert run(config_path, "state", "--json") == EXIT_OK
    stats = json.loads(capsys.readouterr().out)
    assert stats["seen_listings"] == 1
    assert stats["notified_listings"] == 1


def test_sources_command(project, capsys):
    config_path, upstream = project
    assert run(config_path, "scan", "--live", "--force") == EXIT_OK
    capsys.readouterr()
    assert run(config_path, "sources", "--json") == EXIT_OK
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["name"] == "test-source"
    assert rows[0]["last_commit"] == upstream.head
    assert rows[0]["seeded"] is True


def test_reset_clears_the_cursor(project, capsys):
    config_path, _ = project
    assert run(config_path, "scan", "--live", "--force") == EXIT_OK
    capsys.readouterr()
    assert run(config_path, "reset", "--source", "test-source") == EXIT_OK
    capsys.readouterr()
    assert run(config_path, "sources", "--json") == EXIT_OK
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["last_commit"] == ""
    assert rows[0]["seeded"] is False


def test_reset_rejects_unknown_source(project, capsys):
    config_path, _ = project
    assert run(config_path, "reset", "--source", "nope") == EXIT_CONFIG
    assert "unknown source" in capsys.readouterr().err


def test_reset_requires_a_target(project, capsys):
    config_path, _ = project
    assert run(config_path, "reset") == EXIT_CONFIG
    assert "--source" in capsys.readouterr().err


def test_missing_config_exits_two(tmp_path, capsys):
    assert main(["--config", str(tmp_path / "absent.yml"), "check"]) == EXIT_CONFIG
    assert "config error" in capsys.readouterr().err


def test_unknown_source_filter_exits_two(project, capsys):
    config_path, _ = project
    assert run(config_path, "scan", "--source", "ghost") == EXIT_CONFIG
    assert "no enabled source matched" in capsys.readouterr().err


def test_state_dir_override(project, tmp_path, capsys):
    config_path, _ = project
    override = tmp_path / "elsewhere"
    assert run(config_path, "--state-dir", str(override), "scan", "--live", "--force") == EXIT_OK
    capsys.readouterr()
    assert (override / "dropwatch.sqlite3").exists()


def test_no_notify_skips_delivery(project, capsys):
    config_path, upstream = project
    assert run(config_path, "scan", "--live", "--force") == EXIT_OK
    upstream.write_listings(
        [listing_record("Stripe", "SWE Intern"), listing_record("Stripe", "New Role")],
        "add",
    )
    capsys.readouterr()
    assert run(config_path, "scan", "--no-notify") == EXIT_OK
    out = capsys.readouterr().out
    assert "notifier console" not in out


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    assert "dropwatch" in capsys.readouterr().out
