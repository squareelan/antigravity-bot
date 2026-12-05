"""Unit tests for T14: secure Slack attachment downloads, redirect auth strip, cap & TTL."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agy_bot.attachments import (
    AttachmentError,
    cleanup_expired_attachments,
    download_slack_file,
    sanitize_filename,
    touch_mtime,
)


class _FakeContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def iter_chunked(self, _size: int):
        for chunk in self._chunks:
            yield chunk


class _FakeResp:
    def __init__(
        self,
        status: int,
        *,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self.content = _FakeContent(chunks or [])

    async def __aenter__(self) -> _FakeResp:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class _FakeHttpSession:
    def __init__(self, responses: list[_FakeResp]) -> None:
        self._responses = list(responses)
        self.requests: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, *, headers: dict[str, str], allow_redirects: bool) -> _FakeResp:
        assert allow_redirects is False
        self.requests.append((url, dict(headers)))
        return self._responses.pop(0)


def test_sanitize_filename_blocks_traversal() -> None:
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("my report (2026)!.pdf") == "my_report_2026_.pdf"
    assert sanitize_filename("...") == "attachment.bin"


async def test_download_strips_auth_on_cross_origin_redirect(tmp_path: Path) -> None:
    http = _FakeHttpSession(
        [
            _FakeResp(302, headers={"Location": "https://cdn.example-storage.net/file.png"}),
            _FakeResp(200, headers={"Content-Length": "11"}, chunks=[b"hello ", b"world"]),
        ]
    )
    staged = await download_slack_file(
        file_info={
            "name": "../../screenshot.png",
            "mimetype": "image/png",
            "url_private_download": "https://files.slack.com/files-pri/T1/screenshot.png",
        },
        bot_token="xoxb-secret-token",
        workspace_dir=tmp_path / "workspace",
        session=http,  # type: ignore[arg-type]
    )

    assert staged.size_bytes == 11
    assert staged.local_path.read_bytes() == b"hello world"
    assert staged.relative_path.startswith(".attachments/")
    assert "screenshot.png" in staged.local_path.name
    # First request to files.slack.com includes Authorization; redirect to third-party strips it!
    assert http.requests[0][1]["Authorization"] == "Bearer xoxb-secret-token"
    assert "Authorization" not in http.requests[1][1]


async def test_download_enforces_byte_cap_and_removes_partial(tmp_path: Path) -> None:
    http = _FakeHttpSession([_FakeResp(200, chunks=[b"A" * 600, b"B" * 600])])
    with pytest.raises(AttachmentError, match="size limit"):
        await download_slack_file(
            file_info={
                "name": "huge.bin",
                "url_private_download": "https://files.slack.com/files-pri/T1/huge.bin",
            },
            bot_token="xoxb-secret",
            workspace_dir=tmp_path / "workspace",
            max_bytes=1000,
            session=http,  # type: ignore[arg-type]
        )
    # No partial file left behind.
    assert list((tmp_path / "workspace" / ".attachments").iterdir()) == []


def test_cleanup_expired_attachments_prunes_old_files_only(tmp_path: Path) -> None:
    att_dir = tmp_path / "workspace" / ".attachments"
    att_dir.mkdir(parents=True)
    old_file = att_dir / "old.txt"
    new_file = att_dir / "new.txt"
    old_file.write_text("old", encoding="utf-8")
    new_file.write_text("new", encoding="utf-8")

    now = 1_700_000_000.0
    touch_mtime(old_file, now - 10 * 86400)
    touch_mtime(new_file, now - 2 * 86400)

    deleted = cleanup_expired_attachments(tmp_path / "workspace", ttl_days=7, now_epoch=now)
    assert deleted == 1
    assert not old_file.exists()
    assert new_file.exists()
