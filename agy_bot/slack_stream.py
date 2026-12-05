"""Throttled Slack streaming responder with HTTP 429 backoff and balanced overflow splitting."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from slack_sdk.errors import SlackApiError

from agy_bot.engine import AcpUpdate
from agy_bot.slack_format import markdown_to_mrkdwn, split_mrkdwn_chunks

logger = logging.getLogger("agy_bot.slack_stream")

ACTION_CANCEL_TURN = "agy_cancel_turn"


async def slack_call_with_retry(
    fn: Callable[..., Awaitable[Any]],
    *args: Any,
    max_retries: int = 4,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    **kwargs: Any,
) -> Any:
    """Invoke a Slack Web API coroutine, honoring HTTP 429 Retry-After backoff."""
    for attempt in range(max_retries + 1):
        try:
            return await fn(*args, **kwargs)
        except SlackApiError as exc:
            resp = exc.response
            status = getattr(resp, "status_code", None)
            if status == 429 and attempt < max_retries:
                headers = getattr(resp, "headers", None) or {}
                retry_raw = headers.get("Retry-After") or headers.get("retry-after") or "1"
                try:
                    delay = max(0.1, float(retry_raw))
                except ValueError:
                    delay = 1.0
                logger.warning("Slack rate limit (429); retrying after %.2fs", delay)
                await sleep_fn(delay)
                continue
            raise


def build_streaming_blocks(text: str, *, cancel_value: str | None = None) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": text or "_Working..._"}}
    ]
    if cancel_value:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Stop"},
                        "style": "danger",
                        "action_id": ACTION_CANCEL_TURN,
                        "value": cancel_value,
                    }
                ],
            }
        )
    return blocks


class SlackStreamResponder:
    """Streams an in-flight ACP turn into Slack with throttled updates and overflow splitting."""

    def __init__(
        self,
        *,
        client: Any,
        channel: str,
        thread_ts: str = "",
        source_message_ts: str = "",
        cancel_value: str | None = None,
        update_interval_sec: float = 1.2,
        max_chunk_chars: int = 3500,
        mono_clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.client = client
        self.channel = channel
        self.thread_ts = thread_ts
        self.source_message_ts = source_message_ts
        self.cancel_value = cancel_value
        self.update_interval_sec = update_interval_sec
        self.max_chunk_chars = max_chunk_chars
        self._mono = mono_clock
        self._sleep = sleep_fn

        self._message_ts: str = ""
        self._chunks_buffer: list[str] = []
        self._status_line: str = "_Working..._"
        self._last_update_at: float = 0.0
        self._posted_prefix_chunks: int = 0
        self._reaction_added = False

    @property
    def primary_message_ts(self) -> str:
        return self._message_ts

    async def start(self) -> None:
        if self.source_message_ts:
            with contextlib.suppress(Exception):
                await slack_call_with_retry(
                    self.client.reactions_add,
                    channel=self.channel,
                    timestamp=self.source_message_ts,
                    name="hourglass_flowing_sand",
                    sleep_fn=self._sleep,
                )
                self._reaction_added = True

        post_kwargs: dict[str, Any] = {
            "channel": self.channel,
            "text": "Working...",
            "blocks": build_streaming_blocks(self._status_line, cancel_value=self.cancel_value),
        }
        if self.thread_ts:
            post_kwargs["thread_ts"] = self.thread_ts

        resp = await slack_call_with_retry(
            self.client.chat_postMessage,
            sleep_fn=self._sleep,
            **post_kwargs,
        )
        self._message_ts = str(resp.get("ts", ""))
        self._last_update_at = self._mono()

    async def on_update(self, update: AcpUpdate) -> None:
        changed = False
        if update.kind == "agent_message_chunk" and update.text:
            self._chunks_buffer.append(update.text)
            changed = True
        elif update.kind == "tool_call" and update.tool_title:
            self._status_line = f"_Running: {update.tool_title[:120]}..._"
            changed = True

        if not changed or not self._message_ts:
            return

        now = self._mono()
        if (now - self._last_update_at) < self.update_interval_sec:
            return

        await self._flush_live()
        self._last_update_at = self._mono()

    async def _flush_live(self) -> None:
        raw = "".join(self._chunks_buffer).strip()
        rendered = markdown_to_mrkdwn(raw) if raw else self._status_line
        parts = split_mrkdwn_chunks(rendered, max_chars=min(self.max_chunk_chars, 2900))
        # While streaming, show the latest active slice in the live message; finalize posts all.
        preview = parts[0] if len(parts) == 1 else f"{parts[0]}\n\n_Streaming response..._"
        await slack_call_with_retry(
            self.client.chat_update,
            channel=self.channel,
            ts=self._message_ts,
            text=preview[:3000],
            blocks=build_streaming_blocks(preview, cancel_value=self.cancel_value),
            sleep_fn=self._sleep,
        )

    async def finish(self, final_text: str, *, cancelled: bool = False) -> list[str]:
        """Finalize message(s) in Slack, splitting >max_chunk_chars cleanly into follow-ups."""
        posted_ts: list[str] = []
        try:
            body = final_text.strip() or "".join(self._chunks_buffer).strip()
            if cancelled:
                body = f"{body}\n\n_Stopped._".strip() if body else "_Stopped._"
            elif not body:
                body = "_Done._"

            mrkdwn = markdown_to_mrkdwn(body)
            chunks = split_mrkdwn_chunks(mrkdwn, max_chars=self.max_chunk_chars)

            if self._message_ts:
                await slack_call_with_retry(
                    self.client.chat_update,
                    channel=self.channel,
                    ts=self._message_ts,
                    text=chunks[0],
                    blocks=[],
                    sleep_fn=self._sleep,
                )
                posted_ts.append(self._message_ts)
                remaining = chunks[1:]
            else:
                remaining = chunks

            reply_thread = self.thread_ts or self._message_ts
            for chunk in remaining:
                kwargs: dict[str, Any] = {"channel": self.channel, "text": chunk}
                if reply_thread:
                    kwargs["thread_ts"] = reply_thread
                resp = await slack_call_with_retry(
                    self.client.chat_postMessage,
                    sleep_fn=self._sleep,
                    **kwargs,
                )
                posted_ts.append(str(resp.get("ts", "")))
            return posted_ts
        finally:
            await self._cleanup_reaction()

    async def fail(self, message: str = "Couldn't complete this request. Try again.") -> None:
        try:
            if self._message_ts:
                await slack_call_with_retry(
                    self.client.chat_update,
                    channel=self.channel,
                    ts=self._message_ts,
                    text=f"_{message}_",
                    blocks=[],
                    sleep_fn=self._sleep,
                )
        finally:
            await self._cleanup_reaction()

    async def _cleanup_reaction(self) -> None:
        if not self._reaction_added or not self.source_message_ts:
            return
        self._reaction_added = False
        with contextlib.suppress(Exception):
            await slack_call_with_retry(
                self.client.reactions_remove,
                channel=self.channel,
                timestamp=self.source_message_ts,
                name="hourglass_flowing_sand",
                sleep_fn=self._sleep,
            )
