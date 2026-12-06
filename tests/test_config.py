"""Unit tests for typed YAML configuration loading and validation."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from agy_bot.config import load_app_config


def test_load_default_repo_configs() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    cfg = load_app_config(repo_root, require_slack_allowlist=False)

    assert cfg.bot.agy.sandbox is True
    assert cfg.bot.workspace_dir == (repo_root / "workspace").resolve()
    assert cfg.bot.data_dir == (repo_root / "data").resolve()
    assert cfg.bot.permissions.mode == "sandboxed_confirm"
    assert cfg.schedules.heartbeat.interval_minutes == 30
    assert cfg.schedules.jobs[0].id == "morning_briefing"
    assert "email.received" in cfg.events.routes


def test_require_slack_allowlist_fails_fast_when_empty(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("slack:\n  enabled: true\n  allowed_user_ids: []\n")
    with pytest.raises(ValueError, match="allowed_user_ids"):
        load_app_config(tmp_path, require_slack_allowlist=True)


def test_require_slack_allowlist_passes_and_dedups_ids(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        'slack:\n  enabled: true\n  allowed_user_ids: [" U123 ", "U123", "U456", ""]\n'
    )
    cfg = load_app_config(tmp_path, require_slack_allowlist=True)
    assert cfg.bot.slack.allowed_user_ids == ["U123", "U456"]


def test_rejects_unknown_config_keys(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("unknown_top_level: true\n")
    with pytest.raises(ValidationError):
        load_app_config(tmp_path)


def test_email_enabled_requires_imap_user(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("email:\n  enabled: true\n  imap_user: ''\n")
    with pytest.raises(ValidationError, match="imap_user"):
        load_app_config(tmp_path)


def test_invalid_quiet_hours_and_cron_rejected(tmp_path: Path) -> None:
    (tmp_path / "schedules.yaml").write_text('quiet_hours:\n  start: "25:99"\n  end: "08:00"\n')
    with pytest.raises(ValidationError, match="HH:MM"):
        load_app_config(tmp_path)

    (tmp_path / "schedules.yaml").write_text(
        'jobs:\n  - id: bad_cron\n    cron: "not a cron"\n    prompt: "hi"\n'
    )
    with pytest.raises(ValidationError, match="Invalid cron"):
        load_app_config(tmp_path)


def test_duplicate_job_ids_rejected(tmp_path: Path) -> None:
    (tmp_path / "schedules.yaml").write_text(
        "jobs:\n"
        "  - id: daily\n    cron: '0 8 * * *'\n    prompt: 'a'\n"
        "  - id: daily\n    cron: '0 9 * * *'\n    prompt: 'b'\n"
    )
    with pytest.raises(ValidationError, match="Duplicate scheduled job id"):
        load_app_config(tmp_path)


def test_non_mapping_yaml_rejected(tmp_path: Path) -> None:
    (tmp_path / "events.yaml").write_text("- not-a-dict\n")
    with pytest.raises(ValueError, match="Expected YAML mapping"):
        load_app_config(tmp_path)


def test_config_local_yaml_deep_merge(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        "slack:\n  enabled: true\n  allowed_user_ids: []\n  stream_update_interval_sec: 0.6\n",
        encoding="utf-8",
    )
    (tmp_path / "config.local.yaml").write_text(
        'slack:\n  allowed_user_ids: ["U_LOCAL"]\n',
        encoding="utf-8",
    )
    cfg = load_app_config(tmp_path, require_slack_allowlist=True)
    assert cfg.bot.slack.allowed_user_ids == ["U_LOCAL"]
    assert cfg.bot.slack.stream_update_interval_sec == 0.6
