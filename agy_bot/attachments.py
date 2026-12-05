"""Secure Slack file attachment download bridge and TTL cleanup (ADR-009)."""

from __future__ import annotations

import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp

logger = logging.getLogger("agy_bot.attachments")

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ALLOWED_AUTH_HOSTS = ("slack.com", "files.slack.com")


class AttachmentError(RuntimeError):
    """Raised when an attachment fails validation or download limits."""


@dataclass(frozen=True)
class StagedAttachment:
    original_name: str
    local_path: Path
    relative_path: str
    size_bytes: int
    mimetype: str


def sanitize_filename(raw_name: str) -> str:
    """Strip path traversal components and non-safe characters, returning a safe filename."""
    base = Path(raw_name).name.strip()
    if not base or base in (".", ".."):
        base = "attachment.bin"
    cleaned = _SAFE_NAME_RE.sub("_", base).lstrip(".")
    if not cleaned:
        cleaned = "attachment.bin"
    return cleaned[:120]


def _is_slack_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == dom or host.endswith(f".{dom}") for dom in _ALLOWED_AUTH_HOSTS)


async def download_slack_file(
    *,
    file_info: dict[str, Any],
    bot_token: str,
    workspace_dir: Path,
    max_bytes: int = 25 * 1024 * 1024,
    session: aiohttp.ClientSession | None = None,
    max_redirects: int = 3,
) -> StagedAttachment:
    """Stream-download a Slack file into workspace/.attachments/ without redirect token leaks."""
    url = str(file_info.get("url_private_download") or file_info.get("url_private") or "").strip()
    if not url:
        raise AttachmentError("Slack file metadata has no download URL")

    declared_size = file_info.get("size")
    if isinstance(declared_size, int) and declared_size > max_bytes:
        raise AttachmentError(
            f"File exceeds size limit ({declared_size} bytes > {max_bytes} bytes)"
        )

    attachments_dir = (workspace_dir.resolve() / ".attachments").resolve()
    attachments_dir.mkdir(parents=True, exist_ok=True)

    original_name = str(file_info.get("name") or "attachment.bin")
    safe_name = f"{uuid.uuid4().hex[:8]}_{sanitize_filename(original_name)}"
    dest = (attachments_dir / safe_name).resolve()
    if not dest.is_relative_to(attachments_dir):
        raise AttachmentError("Resolved attachment path escapes attachments directory")

    owns_session = session is None
    client = session or aiohttp.ClientSession()
    try:
        current_url = url
        send_auth = _is_slack_host(current_url)

        for _ in range(max_redirects + 1):
            headers = {"Authorization": f"Bearer {bot_token}"} if send_auth else {}
            async with client.get(current_url, headers=headers, allow_redirects=False) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location")
                    if not location:
                        raise AttachmentError(f"Redirect ({resp.status}) missing Location header")
                    current_url = location
                    # Never forward Slack Bearer token across redirects to non-Slack hosts.
                    send_auth = send_auth and _is_slack_host(current_url)
                    continue

                if resp.status != 200:
                    raise AttachmentError(f"Download failed with HTTP {resp.status}")

                content_len = resp.headers.get("Content-Length")
                if content_len and content_len.isdigit() and int(content_len) > max_bytes:
                    raise AttachmentError(
                        f"File exceeds size limit ({content_len} bytes > {max_bytes} bytes)"
                    )

                written = 0
                try:
                    with dest.open("wb") as handle:
                        async for chunk in resp.content.iter_chunked(64 * 1024):
                            written += len(chunk)
                            if written > max_bytes:
                                raise AttachmentError(
                                    f"File exceeded size limit ({max_bytes} bytes) during download"
                                )
                            handle.write(chunk)
                except Exception:
                    dest.unlink(missing_ok=True)
                    raise

                rel = dest.relative_to(workspace_dir.resolve()).as_posix()
                return StagedAttachment(
                    original_name=original_name,
                    local_path=dest,
                    relative_path=rel,
                    size_bytes=written,
                    mimetype=str(file_info.get("mimetype") or "application/octet-stream"),
                )

        raise AttachmentError("Too many redirects while downloading Slack file")
    finally:
        if owns_session:
            await client.close()


def cleanup_expired_attachments(
    workspace_dir: Path,
    *,
    ttl_days: int = 7,
    now_epoch: float | None = None,
) -> int:
    """Delete staged attachments older than `ttl_days`. Returns number of files deleted."""
    attachments_dir = workspace_dir.resolve() / ".attachments"
    if not attachments_dir.is_dir():
        return 0
    cutoff = (now_epoch if now_epoch is not None else time.time()) - (ttl_days * 86400)
    removed = 0
    for entry in attachments_dir.iterdir():
        if not entry.is_file():
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError:
            logger.debug("Skipping attachment cleanup for %s", entry)
    return removed


def format_attachment_prompt_note(attachments: list[StagedAttachment]) -> str:
    if not attachments:
        return ""
    lines = ["Attached files staged inside your workspace:"]
    for att in attachments:
        lines.append(
            f"- `{att.relative_path}` ({att.original_name}, {att.mimetype}, {att.size_bytes} bytes)"
        )
    return "\n".join(lines)


def touch_mtime(path: Path, epoch: float) -> None:
    """Helper to set mtime/atime on a file."""
    os.utime(path, (epoch, epoch))
