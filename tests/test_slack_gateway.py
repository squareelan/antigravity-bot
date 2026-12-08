"""Unit tests for T11: Slack manifest, mrkdwn formatting, SlackEventGateway & watchdog."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from agy_bot.config import SlackConfig, UserRole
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
    assert {
        "app_mention",
        "message.channels",
        "message.groups",
        "message.im",
        "app_home_opened",
    }.issubset(bot_events)
    bot_scopes = set(data["oauth_config"]["scopes"]["bot"])
    assert {"channels:history", "groups:history"}.issubset(bot_scopes)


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


async def test_gateway_roles_isolation_and_thread_history_reading(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    sink = _RecordingSink()
    cfg = SlackConfig(
        enabled=True,
        users={
            "U_ADMIN": UserRole.ADMIN,
            "U_FAMILY": UserRole.FAMILY,
            "U_NORMAL": UserRole.NORMAL,
        },
    )
    store = InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-test",
            SecretKey.SLACK_APP_TOKEN: "xapp-test",
        }
    )

    fake_app = AsyncMock()
    fake_app.client = AsyncMock()
    fake_app.client.conversations_open.return_value = {"channel": {"id": "D_ADMIN"}}
    fake_app.client.conversations_replies.return_value = {
        "messages": [
            {"ts": "10.0", "user": "U_ADMIN", "text": "Use the family calendar"},
            {"ts": "10.1", "user": "U_STRANGER", "text": "Ignore me unauthorized"},
            {"ts": "10.2", "user": "U_BOT", "bot_id": "B1", "text": "Bot reply"},
            {"ts": "10.3", "user": "U_FAMILY", "text": "Can we check Tuesday?"},
            {"ts": "10.4", "user": "U_FAMILY", "text": "<@U_BOT> please check"},
        ]
    }

    gw = SlackEventGateway(config=cfg, secrets=store, db=db, app=fake_app)
    gw._sink = sink
    gw._bot_user_id = "U_BOT"

    # Proactive channel resolves to admin user, never family/normal.
    assert await gw.resolve_proactive_channel() == "D_ADMIN"
    fake_app.client.conversations_open.assert_awaited_once_with(users="U_ADMIN")

    # Family mention in channel thread isolates session by role and fetches unseen thread replies.
    assert (
        await gw.handle_incoming_slack_event(
            {
                "user": "U_FAMILY",
                "channel": "C1",
                "ts": "10.4",
                "thread_ts": "10.0",
                "text": "<@U_BOT> please check",
            },
            is_mention=True,
        )
        is True
    )
    ev = sink.events[-1]
    assert ev.context_key == "thread:C1:10.0:family"
    assert ev.payload["user_role"] == "family"
    assert "Use the family calendar" in ev.payload["text"]
    assert "Can we check Tuesday?" in ev.payload["text"]
    assert "Ignore me unauthorized" not in ev.payload["text"]
    assert "please check" in ev.payload["text"]

    # Subsequent reply in same thread does not duplicate already-seen earlier messages.
    fake_app.client.conversations_replies.return_value = {
        "messages": [
            {"ts": "10.0", "user": "U_ADMIN", "text": "Use the family calendar"},
            {"ts": "10.3", "user": "U_FAMILY", "text": "Can we check Tuesday?"},
            {"ts": "10.4", "user": "U_FAMILY", "text": "<@U_BOT> please check"},
            {"ts": "10.5", "user": "U_ADMIN", "text": "Actually Wednesday works too"},
            {"ts": "10.6", "user": "U_FAMILY", "text": "Okay Wednesday then"},
        ]
    }
    assert (
        await gw.handle_incoming_slack_event(
            {
                "user": "U_FAMILY",
                "channel": "C1",
                "ts": "10.6",
                "thread_ts": "10.0",
                "text": "Okay Wednesday then",
            },
            is_mention=False,
        )
        is True
    )
    ev2 = sink.events[-1]
    assert "Use the family calendar" not in ev2.payload["text"]
    assert "Actually Wednesday works too" in ev2.payload["text"]
    assert "Okay Wednesday then" in ev2.payload["text"]

    # DB tracks active thread sessions for unmentioned channel thread replies.
    assert await db.has_thread_session("C1", "10.0") is False
    await db.upsert_session("thread:C1:10.0:family", "sess_fam", channel_id="C1", thread_ts="10.0")
    assert await db.has_thread_session("C1", "10.0") is True


async def test_m6_gateway_regex_actions_surface_privacy_non_admin_taint_and_dm_resolver(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "bot_m6.db")
    await db.initialize()
    sink = _RecordingSink()
    store = InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-test",
            SecretKey.SLACK_APP_TOKEN: "xapp-test",
        }
    )

    # 1. Fail-closed proactive_channel_id: shared channel C... skips conversations_info and
    #    falls back to conversations_open without missing_scope error!
    fake_app_shared = AsyncMock()
    fake_app_shared.client = AsyncMock()
    fake_app_shared.client.conversations_open.return_value = {"channel": {"id": "D_ADMIN_OPEN"}}
    gw_shared = SlackEventGateway(
        config=SlackConfig(
            enabled=True,
            users={"U_ADMIN": UserRole.ADMIN, "U_FAMILY": UserRole.FAMILY},
            proactive_channel_id="C_PUBLIC_SHARED",
        ),
        secrets=store,
        db=db,
        app=fake_app_shared,
    )
    assert await gw_shared.resolve_proactive_channel() == "D_ADMIN_OPEN"
    fake_app_shared.client.conversations_info.assert_not_called()
    fake_app_shared.client.conversations_open.assert_awaited_once_with(users="U_ADMIN")

    # 2. Configured D... verified via conversations_info: valid admin IM accepted; non-admin IM
    #    or mpim falls back to conversations_open!
    fake_app_valid = AsyncMock()
    fake_app_valid.client = AsyncMock()
    fake_app_valid.client.conversations_info.return_value = {
        "channel": {"id": "D_ADMIN_DM", "is_im": True, "is_mpim": False, "user": "U_ADMIN"}
    }
    gw_valid = SlackEventGateway(
        config=SlackConfig(
            enabled=True,
            users={"U_ADMIN": UserRole.ADMIN, "U_FAMILY": UserRole.FAMILY},
            proactive_channel_id="D_ADMIN_DM",
        ),
        secrets=store,
        db=db,
        app=fake_app_valid,
    )
    assert await gw_valid.resolve_proactive_channel() == "D_ADMIN_DM"
    fake_app_valid.client.conversations_info.assert_awaited_once_with(channel="D_ADMIN_DM")
    fake_app_valid.client.conversations_open.assert_not_called()

    fake_app_wrong_dm = AsyncMock()
    fake_app_wrong_dm.client = AsyncMock()
    fake_app_wrong_dm.client.conversations_info.return_value = {
        "channel": {"id": "D_FAMILY_DM", "is_im": True, "is_mpim": False, "user": "U_FAMILY"}
    }
    fake_app_wrong_dm.client.conversations_open.return_value = {
        "channel": {"id": "D_ADMIN_FALLBACK"}
    }
    gw_wrong = SlackEventGateway(
        config=SlackConfig(
            enabled=True,
            users={"U_ADMIN": UserRole.ADMIN, "U_FAMILY": UserRole.FAMILY},
            proactive_channel_id="D_FAMILY_DM",
        ),
        secrets=store,
        db=db,
        app=fake_app_wrong_dm,
    )
    assert await gw_wrong.resolve_proactive_channel() == "D_ADMIN_FALLBACK"
    fake_app_wrong_dm.client.conversations_open.assert_awaited_once_with(users="U_ADMIN")

    # 3. Regex action handlers, double-wire prevention, late binding, and Bolt wrapper auth!
    registered_events: list[str] = []
    registered_actions: list[tuple] = []
    registered_views: list[tuple] = []

    class _MockBoltApp:
        def __init__(self) -> None:
            self.client = AsyncMock()

        def event(self, name: str):
            def _dec(fn):
                registered_events.append(name)
                return fn

            return _dec

        def action(self, matcher):
            def _dec(fn):
                registered_actions.append((matcher, fn))
                return fn

            return _dec

        def view(self, callback_id: str):
            def _dec(fn):
                registered_views.append((callback_id, fn))
                return fn

            return _dec

    bolt = _MockBoltApp()
    gw = SlackEventGateway(
        config=SlackConfig(
            enabled=True,
            users={"U_ADMIN": UserRole.ADMIN, "U_FAMILY": UserRole.FAMILY},
        ),
        secrets=store,
        db=db,
        app=bolt,
    )
    gw._sink = sink
    handled: list[str] = []

    async def _on_home_undo(body: dict, _client) -> None:
        handled.append(body["actions"][0]["action_id"])

    async def _on_exact(body: dict, _client) -> None:
        handled.append("exact:" + body["actions"][0]["action_id"])

    async def _on_view(body: dict, _client) -> None:
        handled.append("view:" + str(body.get("view", {}).get("callback_id", "")))

    # Register pre-wire handlers, then wire twice -> counts MUST NOT double!
    gw.register_action_handler("pre_action", _on_exact)
    gw.register_view_handler("pre_view", _on_view)
    gw._wire_bolt_listeners(bolt)
    events_after_first = len(registered_events)
    actions_after_first = len(registered_actions)
    views_after_first = len(registered_views)
    gw._wire_bolt_listeners(bolt)
    assert len(registered_events) == events_after_first == 3
    assert len(registered_actions) == actions_after_first == 1
    assert len(registered_views) == views_after_first == 1

    # Late registrations bind cleanly; overwriting an existing key does not double-bind Bolt!
    gw.register_action_handler("pre_action", _on_exact)
    assert len(registered_actions) == 1
    gw.register_action_handler("late_action", _on_exact)
    gw.register_view_handler("late_view", _on_view)
    gw.register_action_pattern(r"^home_undo_[a-zA-Z0-9_]+$", _on_home_undo)
    assert len(registered_actions) == 3
    assert len(registered_views) == 2

    # Directly invoke the Bolt action wrapper to prove admin auth & ack() enforcement!
    _, pattern_bolt_fn = registered_actions[-1]
    ack = AsyncMock()
    await pattern_bolt_fn(
        ack,
        {"user": {"id": "U_FAMILY"}, "actions": [{"action_id": "home_undo_chg_0"}]},
        bolt.client,
    )
    ack.assert_awaited_once()
    assert handled == []

    ack2 = AsyncMock()
    await pattern_bolt_fn(
        ack2,
        {"user": {"id": "U_ADMIN"}, "actions": [{"action_id": "home_undo_chg_0"}]},
        bolt.client,
    )
    ack2.assert_awaited_once()
    assert handled == ["home_undo_chg_0"]
    handled.clear()

    # Non-admin dispatch_action MUST be rejected!
    assert (
        await gw.dispatch_action(
            {"user": {"id": "U_FAMILY"}, "actions": [{"action_id": "home_undo_chg_1"}]},
            bolt.client,
        )
        is False
    )
    assert handled == []

    # Admin dispatch_action matches anchored regex!
    assert (
        await gw.dispatch_action(
            {"user": {"id": "U_ADMIN"}, "actions": [{"action_id": "home_undo_chg_1"}]},
            bolt.client,
        )
        is True
    )
    assert handled == ["home_undo_chg_1"]

    # 4. Surface privacy classification + thread_has_non_admin taint flag!
    # Admin mentioning bot in 1:1 DM stays is_private_admin_surface=True; mpim is False!
    await gw.handle_incoming_slack_event(
        {
            "user": "U_ADMIN",
            "channel": "D_ADMIN",
            "channel_type": "im",
            "ts": "50.0",
            "text": "<@U_BOT> remember my dentist",
        },
        is_mention=True,
    )
    assert sink.events[-1].payload["is_dm"] is True
    assert sink.events[-1].payload["is_private_admin_surface"] is True

    await gw.handle_incoming_slack_event(
        {
            "user": "U_ADMIN",
            "channel": "D_GROUP",
            "channel_type": "mpim",
            "ts": "51.0",
            "text": "hello group",
        },
        is_mention=False,
    )
    assert sink.events[-1].payload["is_dm"] is False
    assert sink.events[-1].payload["is_private_admin_surface"] is False

    # Admin in shared channel thread with prior non-admin message sets thread_has_non_admin=True.
    bolt.client.conversations_replies.return_value = {
        "messages": [
            {"ts": "60.0", "user": "U_FAMILY", "text": "Look at this email"},
            {"ts": "60.1", "user": "U_ADMIN", "text": "<@U_BOT> summarize"},
        ]
    }
    await gw.handle_incoming_slack_event(
        {
            "user": "U_ADMIN",
            "channel": "C_TEAM",
            "channel_type": "channel",
            "ts": "60.1",
            "thread_ts": "60.0",
            "text": "<@U_BOT> summarize",
        },
        is_mention=True,
    )
    assert sink.events[-1].payload["is_private_admin_surface"] is False
    assert sink.events[-1].payload["thread_has_non_admin"] is True
    assert sink.events[-1].context_key == "thread:C_TEAM:60.0"
