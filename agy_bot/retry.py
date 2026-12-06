"""Shared jittered backoff and transient-vs-permanent error classification helpers."""

from __future__ import annotations

import random

import aiohttp
from slack_sdk.errors import SlackApiError

_PERMANENT_SLACK_AUTH_ERRORS = frozenset(
    {
        "invalid_auth",
        "not_authed",
        "account_inactive",
        "token_revoked",
        "token_expired",
        "missing_scope",
    }
)


def compute_backoff(
    attempt: int,
    *,
    base_sec: float = 1.0,
    max_sec: float = 60.0,
    jitter_ratio: float = 0.25,
) -> float:
    """Return exponential backoff delay in seconds with positive bounded jitter."""
    exp = max(0, min(attempt, 10))
    raw = min(base_sec * (2**exp), max_sec)
    if jitter_ratio <= 0:
        return raw
    return raw + random.uniform(0.0, raw * jitter_ratio)


def is_transient_network_error(exc: BaseException) -> bool:
    """Return True for transient socket, DNS, timeout, or aiohttp transport failures."""
    return isinstance(exc, (TimeoutError, ConnectionError, OSError, aiohttp.ClientError))


def is_permanent_slack_auth_error(exc: BaseException) -> bool:
    """Return True when Slack explicitly rejects tokens or scopes (do not retry)."""
    if not isinstance(exc, SlackApiError):
        return False
    resp = exc.response
    err_code = ""
    if resp is not None:
        try:
            err_code = str(resp.get("error", "") or "")
        except Exception:
            err_code = ""
    return err_code in _PERMANENT_SLACK_AUTH_ERRORS


def is_retryable_slack_error(exc: BaseException) -> tuple[bool, float | None]:
    """Classify a Slack Web API exception as (retryable, retry_after_seconds_or_None)."""
    if isinstance(exc, SlackApiError):
        resp = exc.response
        status = getattr(resp, "status_code", None)
        if status == 429:
            headers = getattr(resp, "headers", None) or {}
            retry_raw = headers.get("Retry-After") or headers.get("retry-after") or "1"
            try:
                delay = max(0.1, float(retry_raw))
            except ValueError:
                delay = 1.0
            return True, delay
        if isinstance(status, int) and status >= 500:
            return True, None
        return False, None

    if is_transient_network_error(exc):
        return True, None
    return False, None
