"""Unit tests for T11: Slack manifest, mrkdwn formatting, SlackEventGateway & watchdog."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from agy_bot.config import SlackConfig
from agy_bot.db import Database
from agy_bot.events import BotEvent, EventKind, EventPriority
from agy_bot.secrets import InMemorySecretStore, SecretKey
from agy_bot.slack_format import markdown_to_mrkdwn, split_mrkdwn_chunks
from agy_bot.slack_gateway import SlackConfigError, SlackEventGateway, SleepWakeWatchdog


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[BotEvent] = []

    async def publish(self, event: BotEvent) -> bool:
        self.events.append(event)
        return True


def test_slack_app_manifest_has_socket_mode_and_app_home() -> None:
    manifest_path = Path(__file__).resolve().parent.parent / "slack-app-manifest.yaml"
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert data["settings"]["socket_mode_enabled"] is True
    assert data["settings"]["interactivity"]["is_enabled"] is True
    assert data["features"]["app_home"]["home_tab_enabled"] is True
    bot_events = set(data["settings"]["event_subscriptions"]["bot_events"])
    assert {"app_mention", "message.im", "app_home_opened"}.issubset(bot_events)


def test_markdown_to_mrkdwn_preserves_code_and_chunks_balanced_fences() -> None:
    md = (
        "### Heading\n"
        "Here is **bold**, ~~old~~, and [Docs](https://example.com), plus `**keep**`.\n"
        "```python\n"
        "x = '**not_bold**'\n"
        "```\n"
    )
    mrkdwn = markdown_to_mrkdwn(md)
    assert "*Heading*" in mrkdwn
    assert "*bold*" in mrkdwn
    assert "~old~" in mrkdwn
    assert "<https://example.com|Docs>" in mrkdwn
    assert "`**keep**`" in mrkdwn
    assert "x = '**not_bold**'" in mrkdwn

    # Chunking a large code block must keep fences balanced in every chunk.
    long_code = "```\n" + "\n".join(f"line_{i} = {'x' * 60}" for i in range(60)) + "\n```"
    chunks = split_mrkdwn_chunks(long_code, max_chars=800)
    assert len(chunks) > 2
    for chunk in chunks:
        assert len(chunk) <= 800
        assert chunk.count("```") % 2 == 0


async def test_gateway_allowlist_subtypes_routing_and_dedup_ids(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    sink = _RecordingSink()
    cfg = SlackConfig(enabled=True, allowed_user_ids=["U_IAN"])
    store = InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-test",
            SecretKey.SLACK_APP_TOKEN: "xapp-test",
        }
    )
    gw = SlackEventGateway(config=cfg, secrets=store, db=db)
    gw._sink = sink

    # Unauthorized user rejected.
    assert (
        await gw.handle_incoming_slack_event(
            {"user": "U_STRANGER", "channel": "D1", "channel_type": "im", "ts": "1.0", "text": "hi"}
        )
        is False
    )

    # Bot message & message_changed rejected.
    assert (
        await gw.handle_incoming_slack_event(
            {
                "user": "U_IAN",
                "bot_id": "B1",
                "channel": "D1",
                "channel_type": "im",
                "ts": "1.1",
                "text": "hi",
            }
        )
        is False
    )
    assert (
        await gw.handle_incoming_slack_event(
            {
                "user": "U_IAN",
                "subtype": "message_changed",
                "channel": "D1",
                "channel_type": "im",
                "ts": "1.2",
                "text": "edited",
            }
        )
        is False
    )

    # Normal DM accepted -> dm:D1.
    assert (
        await gw.handle_incoming_slack_event(
            {"user": "U_IAN", "channel": "D1", "channel_type": "im", "ts": "2.0", "text": "hello"},
            envelope_event_id="Ev001",
        )
        is True
    )
    assert sink.events[-1].event_id == "slack:msg:D1:2.0"
    assert sink.events[-1].kind == EventKind.MESSAGE_RECEIVED
    assert sink.events[-1].priority == EventPriority.INTERACTIVE
    assert sink.events[-1].context_key == "dm:D1"

    # file_share subtype in DM accepted even with empty text.
    assert (
        await gw.handle_incoming_slack_event(
            {
                "user": "U_IAN",
                "subtype": "file_share",
                "channel": "D1",
                "channel_type": "im",
                "ts": "2.1",
                "text": "",
                "files": [{"id": "F1", "name": "shot.png"}],
            },
            envelope_event_id="Ev002",
        )
        is True
    )
    assert len(sink.events[-1].payload["files"]) == 1

    # Channel @mention routes to isolated thread session and strips <@BOT>.
    assert (
        await gw.handle_incoming_slack_event(
            {
                "user": "U_IAN",
                "channel": "C99",
                "ts": "3.0",
                "text": "<@U_BOT> summarize this",
            },
            is_mention=True,
            envelope_event_id="Ev003",
        )
        is True
    )
    assert sink.events[-1].context_key == "thread:C99:3.0"
    assert sink.events[-1].payload["text"] == "summarize this"

    # DM reply in a registered proactive alert thread routes to that alert thread.
    await db.upsert_session("thread:D1:100.0", "sess_alert", channel_id="D1", thread_ts="100.0")
    assert (
        await gw.handle_incoming_slack_event(
            {
                "user": "U_IAN",
                "channel": "D1",
                "channel_type": "im",
                "ts": "100.5",
                "thread_ts": "100.0",
                "text": "draft a reply",
            },
            envelope_event_id="Ev004",
        )
        is True
    )
    assert sink.events[-1].context_key == "thread:D1:100.0"


async def test_gateway_fails_fast_without_allowlist_or_tokens(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    sink = _RecordingSink()

    gw_no_user = SlackEventGateway(
        config=SlackConfig(allowed_user_ids=[]),
        secrets=InMemorySecretStore(),
        db=db,
    )
    with pytest.raises(SlackConfigError, match="allowed_user_ids"):
        await gw_no_user.start(sink)

    gw_no_tokens = SlackEventGateway(
        config=SlackConfig(allowed_user_ids=["U_IAN"]),
        secrets=InMemorySecretStore(),
        db=db,
    )
    with pytest.raises(SlackConfigError, match="Keychain"):
        await gw_no_tokens.start(sink)


async def test_sleep_wake_watchdog_triggers_reconnect_on_sleep_and_disconnect() -> None:
    wall = [1000.0]
    mono = [100.0]
    connected = [True]
    reconnect = AsyncMock()

    async def check_conn() -> bool:
        return connected[0]

    wd = SleepWakeWatchdog(
        interval_sec=10.0,
        is_connected=check_conn,
        reconnect=reconnect,
        sleep_drift_threshold_sec=15.0,
        wall_clock=lambda: wall[0],
        mono_clock=lambda: mono[0],
    )

    # Normal 10s tick -> no reconnect.
    wall[0] += 10.0
    mono[0] += 10.0
    assert await wd.check_once() is False
    assert reconnect.call_count == 0

    # Laptop slept for 120s (wall jumps 120s, monotonic advances 1s) -> reconnect!
    wall[0] += 120.0
    mono[0] += 1.0
    assert await wd.check_once() is True
    assert reconnect.call_count == 1

    # Socket reports disconnected -> reconnect!
    connected[0] = False
    wall[0] += 10.0
    mono[0] += 10.0
    assert await wd.check_once() is True
    assert reconnect.call_count == 2
