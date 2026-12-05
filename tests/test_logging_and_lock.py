"""Unit tests for secret-redacted rotating logging and single-instance locking."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from agy_bot.lock import InstanceLockError, SingleInstanceLock
from agy_bot.logging_setup import REDACTED, setup_logging


def test_logging_redacts_pattern_and_registered_secrets(tmp_path: Path) -> None:
    app_pw = "abcd-efgh-ijkl-mnop"
    logger, redactor = setup_logging(
        tmp_path / "logs",
        level=logging.INFO,
        secret_values=[app_pw],
        logger_name="agy_bot.test_redact",
        console=False,
    )
    redactor.register_secret("custom-dynamic-secret-99")

    logger.info(
        "Tokens: %s %s header=%s pw=%s dyn=%s",
        "xoxb-1111-2222-secret",
        "xapp-1-A000-secret",
        "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
        app_pw,
        "custom-dynamic-secret-99",
    )
    logger.info("Inline secret xoxb-9999-inline and %s", {"pw": app_pw})

    for handler in logger.handlers:
        handler.flush()

    log_text = (tmp_path / "logs" / "bot.log").read_text(encoding="utf-8")
    assert "xoxb-" not in log_text
    assert "xapp-" not in log_text
    assert "eyJhbGci" not in log_text
    assert app_pw not in log_text
    assert "custom-dynamic-secret-99" not in log_text
    assert REDACTED in log_text


def test_single_instance_lock_blocks_second_holder_and_releases(tmp_path: Path) -> None:
    lock_path = tmp_path / "data" / "bot.lock"
    first = SingleInstanceLock(lock_path)
    second = SingleInstanceLock(lock_path)

    with first:
        assert lock_path.exists()
        assert lock_path.read_text(encoding="utf-8").strip().isdigit()
        with pytest.raises(InstanceLockError, match="already running"):
            second.acquire()

    # Once first releases, second can acquire cleanly.
    with second:
        assert lock_path.exists()
