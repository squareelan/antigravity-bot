"""Structured rotating logging with mandatory secret redaction."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

REDACTED = "[REDACTED]"

_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"xox[a-zA-Z]-[A-Za-z0-9-]+"),
    re.compile(r"xapp-[A-Za-z0-9-]+"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+"),
)


class SecretRedactingFilter(logging.Filter):
    """Scrubs Slack tokens, Bearer tokens, and dynamically registered secrets from logs."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._literals: list[str] = []
        for secret in secrets:
            self.register_secret(secret)

    def register_secret(self, value: str | None) -> None:
        if not value:
            return
        cleaned = value.strip()
        if len(cleaned) >= 4 and cleaned not in self._literals:
            self._literals.append(cleaned)
            # Redact longer secrets first to avoid partial matches.
            self._literals.sort(key=len, reverse=True)

    def redact_text(self, text: str) -> str:
        result = text
        for literal in self._literals:
            if literal in result:
                result = result.replace(literal, REDACTED)
        for pattern in _TOKEN_PATTERNS:
            if pattern.groups:
                result = pattern.sub(rf"\1{REDACTED}", result)
            else:
                result = pattern.sub(REDACTED, result)
        return result

    def _redact_obj(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.redact_text(obj)
        if isinstance(obj, tuple):
            return tuple(self._redact_obj(item) for item in obj)
        if isinstance(obj, dict):
            return {k: self._redact_obj(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self._redact_obj(item) for item in obj]
        return obj

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self.redact_text(record.msg)
        else:
            record.msg = self._redact_obj(record.msg)

        if record.args:
            record.args = self._redact_obj(record.args)
        return True


def setup_logging(
    log_dir: Path,
    *,
    level: int = logging.INFO,
    secret_values: Iterable[str] = (),
    logger_name: str = "agy_bot",
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
    console: bool = True,
) -> tuple[logging.Logger, SecretRedactingFilter]:
    """Configure rotating file + optional console logging with secret redaction."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "bot.log"

    logger = logging.getLogger(logger_name)
    logger.setLevel(level)
    logger.propagate = False

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    redactor = SecretRedactingFilter(secret_values)
    formatter = logging.Formatter(
        fmt="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redactor)
    logger.addHandler(file_handler)

    if console:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(redactor)
        logger.addHandler(stream_handler)

    return logger, redactor
