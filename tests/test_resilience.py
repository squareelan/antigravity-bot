"""Fault-injection tests for reconnection, retry, disconnect catch-up & crash recovery."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from slack_sdk.errors import SlackApiError

from agy_bot.config import (
    EmailGatewayConfig,
    EventsConfig,
    QuietHoursConfig,
    SlackConfig,
    load_app_config,
)
from agy_bot.core import BotCore
from agy_bot.db import Database
from agy_bot.email_gateway import EmailEventGateway, ImapAuthError
from agy_bot.engine import EngineCrashedError, TurnResult
from agy_bot.events import BotEvent, EventBus
from agy_bot.memory import MemoryStore
from agy_bot.permissions import PermissionGate
from agy_bot.router import EventRouter
from agy_bot.secrets import InMemorySecretStore, SecretKey
from agy_bot.slack_gateway import SlackEventGateway
from agy_bot.slack_stream import slack_call_with_retry


class _FakeSlackResp:
    def __init__(
        self,
        status_code: int,
        *,
        headers: dict[str, str] | None = None,
        error: str = "",
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._error = error

    def get(self, key: str, default: Any = None) -> Any:
        if key == "error":
            return self._error
        return default


async def test_slack_call_with_retry_handles_5xx_and_network_errors_but_fails_fast_on_4xx() -> None:
    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    # 1. Transient 503 + ClientError + TimeoutError -> retries and succeeds.
    attempts = [0]

    async def flaky_ok() -> dict[str, bool]:
        attempts[0] += 1
        if attempts[0] == 1:
            raise SlackApiError("503", _FakeSlackResp(503))
        if attempts[0] == 2:
            raise aiohttp.ClientConnectionError("wifi blip")
        if attempts[0] == 3:
            raise TimeoutError("socket read timeout")
        return {"ok": True}

    res = await slack_call_with_retry(flaky_ok, max_retries=4, sleep_fn=fake_sleep)
    assert res == {"ok": True}
    assert attempts[0] == 4
    assert len(sleeps) == 3

    # 2. Permanent 4xx (invalid_auth / channel_not_found) -> fails fast with ZERO retries!
    sleeps.clear()
    bad_attempts = [0]

    async def permanent_4xx() -> None:
        bad_attempts[0] += 1
        raise SlackApiError("invalid_auth", _FakeSlackResp(200, error="invalid_auth"))

    with pytest.raises(SlackApiError):
        await slack_call_with_retry(permanent_4xx, max_retries=4, sleep_fn=fake_sleep)
    assert bad_attempts[0] == 1
    assert sleeps == []


async def test_slack_gateway_survives_offline_startup_and_recovers_via_watchdog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    store = InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-fake",
            SecretKey.SLACK_APP_TOKEN: "xapp-fake",
        }
    )

    client = AsyncMock()
    client.conversations_open.return_value = {"ok": True, "channel": {"id": "D1"}}
    client.conversations_history.return_value = {"ok": True, "messages": []}
    client.auth_test.return_value = {"ok": True}
    fake_app = MagicMock()
    fake_app.client = client

    connect_attempts = [0]
    connected_flag = [False]

    class _FakeHandler:
        def __init__(self, app: Any, app_token: str) -> None:
            self.client = SimpleNamespace(is_connected=lambda: connected_flag[0])

        async def connect_async(self) -> None:
            connect_attempts[0] += 1
            if connect_attempts[0] == 1:
                raise aiohttp.ClientConnectorError(MagicMock(), OSError("Mac booted offline"))
            connected_flag[0] = True

        async def disconnect_async(self) -> None:
            connected_flag[0] = False

        async def close_async(self) -> None:
            connected_flag[0] = False

    monkeypatch.setattr("agy_bot.slack_gateway.AsyncSocketModeHandler", _FakeHandler)

    gw = SlackEventGateway(
        config=SlackConfig(
            enabled=True,
            allowed_user_ids=["U_IAN"],
            watchdog_interval_sec=300.0,
        ),
        secrets=store,
        db=db,
        app=fake_app,
    )
    bus = EventBus(db)
    await gw.start(bus)
    try:
        # Offline boot did NOT crash startup; gateway reports Degraded/Reconnecting.
        h1 = await gw.health()
        assert h1.connected is False
        assert "Reconnecting" in h1.detail

        # Network returns -> watchdog triggers reconnect -> gateway recovers cleanly!
        assert gw._watchdog is not None
        reconnected = await gw._watchdog.check_once()
        assert reconnected is True
        h2 = await gw.health()
        assert h2.connected is True
        assert "Connected" in h2.detail
    finally:
        await gw.stop()


async def test_slack_gateway_detects_half_open_socket_via_liveness_probe(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    store = InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-fake",
            SecretKey.SLACK_APP_TOKEN: "xapp-fake",
        }
    )

    mono = [100.0]
    client = AsyncMock()
    client.auth_test.side_effect = TimeoutError("silent half-open TCP drop")
    fake_app = SimpleNamespace(client=client)

    gw = SlackEventGateway(
        config=SlackConfig(
            enabled=True,
            allowed_user_ids=["U_IAN"],
            watchdog_interval_sec=30.0,
        ),
        secrets=store,
        db=db,
        app=fake_app,
        mono_clock=lambda: mono[0],
    )
    gw._connected = True
    gw._handler = SimpleNamespace(client=SimpleNamespace(is_connected=lambda: True))  # type: ignore[assignment]

    # Within 2*interval (no probe needed) -> healthy.
    assert await gw._check_socket_alive() is True
    assert client.auth_test.call_count == 0

    # After 2*interval idle with silent half-open TCP drop -> auth.test probe catches it!
    mono[0] += 65.0
    assert await gw._check_socket_alive() is False
    assert client.auth_test.call_count == 1


async def test_slack_disconnect_catchup_recovers_missed_dms_and_threads_with_exact_dedup(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    store = InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-fake",
            SecretKey.SLACK_APP_TOKEN: "xapp-fake",
        }
    )

    now_wall = [1_700_005_000.0]
    client = AsyncMock()
    client.conversations_open.return_value = {"ok": True, "channel": {"id": "D_OWNER"}}
    # First boot: latest existing message is ts=1700004900.000000
    client.conversations_history.return_value = {
        "ok": True,
        "messages": [{"user": "U_IAN", "ts": "1700004900.000000", "text": "old history"}],
    }
    fake_app = SimpleNamespace(client=client)

    gw = SlackEventGateway(
        config=SlackConfig(
            enabled=True,
            allowed_user_ids=["U_IAN"],
            catchup_max_age_seconds=3600,
        ),
        secrets=store,
        db=db,
        app=fake_app,
        wall_clock=lambda: now_wall[0],
    )

    processed: list[BotEvent] = []
    bus = EventBus(db)

    async def capture(ev: BotEvent) -> str:
        processed.append(ev)
        return "ok"

    await bus.start(capture)
    gw._sink = bus
    try:
        # 1. First-ever boot sets watermark to latest message ts with ZERO history flood!
        caught0 = await gw.catch_up_missed_dms()
        assert caught0 == 0
        await asyncio.wait_for(bus._queue.join(), timeout=2.0)
        assert processed == []

        # 2. Live message arrives over Socket Mode (ts=1700004950) with envelope_event_id.
        live_ok = await gw.handle_incoming_slack_event(
            {
                "user": "U_IAN",
                "channel": "D_OWNER",
                "channel_type": "im",
                "ts": "1700004950.000000",
                "text": "live before disconnect",
            },
            envelope_event_id="EvLive999",
        )
        assert live_ok is True
        await asyncio.wait_for(bus._queue.join(), timeout=2.0)
        assert len(processed) == 1
        assert processed[0].event_id == "slack:msg:D_OWNER:1700004950.000000"

        # Register an active proactive thread in D_OWNER to verify thread reply catch-up too.
        await db.upsert_session(
            "thread:D_OWNER:1700004800.000000",
            "sess_alert_1",
            channel_id="D_OWNER",
            thread_ts="1700004800.000000",
        )

        # 3. Disconnect happens! While offline, Slack accumulates:
        #    - ts 1700004950 (already seen live — MUST be deduped!)
        #    - ts 1700000100 (stale > 1h old — MUST be skipped!)
        #    - ts 1700004960 from U_STRANGER (unauthorized — MUST be ignored!)
        #    - ts 1700004965 from bot (bot_id — MUST be ignored!)
        #    - ts 1700004970 & 1700004990 from U_IAN (2 missed top-level DMs — MUST catch up!)
        #    - ts 1700004980 reply inside active thread 1700004800 (MUST catch up in order!)
        # Simulate cursor rewind to 1700004940 so even the already-seen live msg is returned.
        await db.set_cursor("slack:dm_cursor:D_OWNER", "1700004940.000000")
        client.conversations_history.return_value = {
            "ok": True,
            "messages": [
                # Slack returns newest-first; catch-up must replay chronologically!
                {"user": "U_IAN", "ts": "1700004990.000000", "text": "missed second"},
                {"user": "U_IAN", "ts": "1700004970.000000", "text": "missed first"},
                {"user": "U_IAN", "bot_id": "B1", "ts": "1700004965.000000", "text": "bot msg"},
                {"user": "U_STRANGER", "ts": "1700004960.000000", "text": "intruder"},
                {"user": "U_IAN", "ts": "1700004950.000000", "text": "live before disconnect"},
            ],
        }
        client.conversations_replies.return_value = {
            "ok": True,
            "messages": [
                # Parent message (must be ignored since ts == thread_ts)
                {"user": "U_BOT", "bot_id": "B1", "ts": "1700004800.000000", "text": "Alert"},
                {
                    "user": "U_IAN",
                    "ts": "1700004980.000000",
                    "thread_ts": "1700004800.000000",
                    "text": "missed thread reply",
                },
            ],
        }

        caught = await gw.catch_up_missed_dms()
        assert caught == 3
        await asyncio.wait_for(bus._queue.join(), timeout=2.0)

        texts = [ev.payload["text"] for ev in processed]
        assert texts == [
            "live before disconnect",
            "missed first",
            "missed thread reply",
            "missed second",
        ]
        # Thread reply routed to the proactive thread context!
        assert processed[2].context_key == "thread:D_OWNER:1700004800.000000"

        # Re-running catch-up immediately produces ZERO duplicates.
        assert await gw.catch_up_missed_dms() == 0
    finally:
        await bus.stop()


async def test_core_retries_once_on_acp_crash_without_tools_and_fails_closed_after_tool_call(
    tmp_path: Path,
) -> None:
    cfg = load_app_config(tmp_path)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()
    memory = MemoryStore(cfg.bot.workspace_dir, db, cfg.bot.memory)
    memory.init_workspace()
    gate = PermissionGate(
        config=cfg.bot.permissions,
        workspace_dir=cfg.bot.workspace_dir,
        base_dir=tmp_path,
        db=db,
    )

    # Case 1: Crash BEFORE any tool calls -> auto-retries once and succeeds!
    prompt_calls = [0]

    class _FlakyEngine:
        is_running = True

        async def new_session(self) -> str:
            return f"sess_{prompt_calls[0]}"

        async def load_session(self, sid: str) -> str:
            return sid

        async def prompt(self, sid: str, text: str, **kwargs: Any) -> TurnResult:
            prompt_calls[0] += 1
            if prompt_calls[0] == 1:
                raise EngineCrashedError("SIGKILL mid-thinking", had_tool_calls=False)
            return TurnResult(session_id=sid, text="Recovered answer", stop_reason="end_turn")

    core = BotCore(
        config=cfg,
        db=db,
        memory=memory,
        engine=_FlakyEngine(),  # type: ignore[arg-type]
        permissions=gate,
    )
    r1 = await core.handle_message(context_key="dm:D1", text="hello")
    assert r1.text == "Recovered answer"
    assert prompt_calls[0] == 2

    # Case 2: Crash AFTER a tool call ran -> fails closed (NO duplicate replay!).
    tool_crash_calls = [0]

    class _ToolCrashEngine:
        is_running = True

        async def new_session(self) -> str:
            return "sess_tool"

        async def load_session(self, sid: str) -> str:
            return sid

        async def prompt(self, sid: str, text: str, **kwargs: Any) -> TurnResult:
            tool_crash_calls[0] += 1
            raise EngineCrashedError("SIGKILL after tool", had_tool_calls=True)

    core2 = BotCore(
        config=cfg,
        db=db,
        memory=memory,
        engine=_ToolCrashEngine(),  # type: ignore[arg-type]
        permissions=gate,
    )
    r2 = await core2.handle_message(context_key="dm:D2", text="run something")
    assert tool_crash_calls[0] == 1
    assert "after running a tool" in r2.text
    assert r2.stop_reason == "error"


async def test_email_gateway_distinguishes_auth_failure_from_transient_drop_and_alerts_once(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    store = InMemorySecretStore({SecretKey.GMAIL_IMAP_APP_PASSWORD: "wrong-password"})
    router = EventRouter(
        events_config=EventsConfig(),
        quiet_hours=QuietHoursConfig(),
        own_email="ian@example.com",
    )

    alerts: list[str] = []
    login_attempts = [0]
    second_attempt = asyncio.Event()

    class _AuthFailImap:
        async def connect_and_select(self, mailbox: str) -> tuple[int, int]:
            login_attempts[0] += 1
            if login_attempts[0] >= 2:
                second_attempt.set()
            raise ImapAuthError("IMAP login failed: NO [AUTHENTICATIONFAILED]")

        async def search_uids_after(self, last_uid: int) -> list[int]:
            return []

        async def fetch_peek_raw(self, uid: int) -> bytes:
            return b""

        async def idle_wait(self, timeout_sec: float) -> bool:
            return False

        async def close(self) -> None:
            return None

    async def on_auth_fail(msg: str) -> None:
        alerts.append(msg)

    gw = EmailEventGateway(
        config=EmailGatewayConfig(enabled=True, imap_user="ian@example.com"),
        secrets=store,
        db=db,
        router=router,
        imap_factory=_AuthFailImap,
        on_auth_failure=on_auth_fail,
        auth_retry_seconds=0.05,
    )
    bus = EventBus(db)
    await gw.start(bus)
    try:
        await asyncio.wait_for(second_attempt.wait(), timeout=2.0)
        health = await gw.health()
        assert health.connected is False
        assert "Auth failed" in health.detail
        # Even across multiple auth failures, owner is alerted ONCE (zero spam!).
        assert len(alerts) == 1
    finally:
        await gw.stop()
