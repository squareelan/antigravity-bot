"""Unit tests for T12: throttled Slack streaming, HTTP 429 backoff & code-block overflow."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

from slack_sdk.errors import SlackApiError

from agy_bot.engine import AcpUpdate
from agy_bot.slack_stream import SlackStreamResponder


class _FakeResponse:
    def __init__(self, status_code: int, headers: dict[str, str]) -> None:
        self.status_code = status_code
        self.headers = headers

    def get(self, key: str, default: Any = None) -> Any:
        return default


async def test_streaming_throttling_429_retry_and_overflow_split() -> None:
    clock = [10.0]
    sleeps: list[float] = []
    post_calls: list[dict[str, Any]] = []
    update_calls: list[dict[str, Any]] = []

    client = AsyncMock()
    call_counter = [0]

    async def fake_post(**kwargs: Any) -> dict[str, Any]:
        call_counter[0] += 1
        post_calls.append(kwargs)
        return {"ok": True, "ts": f"100.{call_counter[0]}"}

    rate_limited_once = [False]

    async def fake_update(**kwargs: Any) -> dict[str, Any]:
        if not rate_limited_once[0]:
            rate_limited_once[0] = True
            raise SlackApiError(
                "ratelimited",
                _FakeResponse(429, {"Retry-After": "2"}),
            )
        update_calls.append(kwargs)
        return {"ok": True}

    client.chat_postMessage.side_effect = fake_post
    client.chat_update.side_effect = fake_update
    client.reactions_add.return_value = {"ok": True}
    client.reactions_remove.return_value = {"ok": True}

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    responder = SlackStreamResponder(
        client=client,
        channel="D1",
        thread_ts="50.0",
        source_message_ts="50.1",
        update_interval_sec=1.0,
        max_chunk_chars=600,
        mono_clock=lambda: clock[0],
        sleep_fn=fake_sleep,
    )

    await responder.start()
    assert responder.primary_message_ts == "100.1"
    assert client.reactions_add.call_count == 1
    # Plain mrkdwn only — no Stop button or action blocks attached!
    assert "blocks" not in post_calls[0]

    # First text chunk flushes immediately (hits 429 once -> sleeps 2s -> succeeds).
    await responder.on_update(AcpUpdate(session_id="s1", kind="agent_message_chunk", text="Hello "))
    assert sleeps == [2.0]
    assert len(update_calls) == 1
    assert "blocks" not in update_calls[0]

    # Subsequent rapid chunk within 1.0s throttle window should NOT trigger chat_update.
    clock[0] += 0.3
    await responder.on_update(AcpUpdate(session_id="s1", kind="agent_message_chunk", text="world"))
    assert len(update_calls) == 1

    # Advancing past throttle triggers next chat_update.
    clock[0] += 1.0
    await responder.on_update(AcpUpdate(session_id="s1", kind="agent_message_chunk", text="!"))
    assert len(update_calls) == 2

    # Finalize a >1500-char fenced code block -> splits across primary update + follow-up posts.
    big_code = "```python\n" + "\n".join(f"val_{i} = '{'z' * 50}'" for i in range(30)) + "\n```"
    ts_list = await responder.finish(big_code)
    assert len(ts_list) >= 3
    assert client.reactions_remove.call_count == 1
    # Verify every chunk has balanced code fences.
    final_texts = [update_calls[-1]["text"]] + [c["text"] for c in post_calls[1:]]
    for text in final_texts:
        assert text.count("```") % 2 == 0


async def test_streaming_error_cleans_up_reaction() -> None:
    client = AsyncMock()
    client.chat_postMessage.return_value = {"ok": True, "ts": "200.1"}
    responder = SlackStreamResponder(
        client=client,
        channel="D1",
        source_message_ts="199.0",
    )
    await responder.start()
    await responder.fail("Couldn't reach agent.")
    assert client.reactions_remove.call_count == 1
    assert client.chat_update.call_args.kwargs["text"] == "_Couldn't reach agent._"
