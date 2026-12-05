"""Slack Socket Mode EventGateway with strict allowlist and macOS sleep/wake watchdog."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from agy_bot.config import SlackConfig
from agy_bot.db import Database
from agy_bot.events import (
    BotEvent,
    EventKind,
    EventPriority,
    EventSink,
    GatewayHealth,
    ReplyTarget,
)
from agy_bot.secrets import SecretKey, SecretStore

logger = logging.getLogger("agy_bot.slack")

_MENTION_PREFIX_RE = re.compile(r"^(?:<@[^>]+>\s*)+")
_ALLOWED_SUBTYPES = {None, "", "file_share"}


class SlackConfigError(RuntimeError):
    """Raised when required Slack tokens or allowlist settings are missing."""


class SleepWakeWatchdog:
    """Detects macOS sleep/wake jumps and dead sockets, triggering jittered reconnects."""

    def __init__(
        self,
        *,
        interval_sec: float,
        is_connected: Callable[[], Awaitable[bool]],
        reconnect: Callable[[], Awaitable[None]],
        sleep_drift_threshold_sec: float = 15.0,
        wall_clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
        max_backoff_sec: float = 60.0,
    ) -> None:
        self.interval_sec = interval_sec
        self._is_connected = is_connected
        self._reconnect = reconnect
        self.sleep_drift_threshold_sec = sleep_drift_threshold_sec
        self._wall_clock = wall_clock
        self._mono_clock = mono_clock
        self.max_backoff_sec = max_backoff_sec

        self._last_wall = wall_clock()
        self._last_mono = mono_clock()
        self._consecutive_failures = 0
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self.reconnect_count = 0

    def detect_sleep_jump(self) -> float:
        """Return wall-vs-monotonic drift seconds; > threshold indicates OS sleep/wake."""
        now_wall = self._wall_clock()
        now_mono = self._mono_clock()
        drift = (now_wall - self._last_wall) - (now_mono - self._last_mono)
        self._last_wall = now_wall
        self._last_mono = now_mono
        return drift

    async def check_once(self) -> bool:
        """Run one watchdog check. Returns True if a reconnect was triggered."""
        drift = self.detect_sleep_jump()
        reason = ""
        if drift > self.sleep_drift_threshold_sec:
            reason = f"macOS sleep/wake detected (drift={drift:.1f}s)"
        else:
            connected = False
            with contextlib.suppress(Exception):
                connected = await self._is_connected()
            if not connected:
                reason = "Socket Mode connection unhealthy"

        if not reason:
            self._consecutive_failures = 0
            return False

        logger.warning("Slack watchdog triggering reconnect: %s", reason)
        try:
            await self._reconnect()
            self.reconnect_count += 1
            self._consecutive_failures = 0
            return True
        except Exception as exc:
            self._consecutive_failures += 1
            logger.exception("Slack reconnect attempt failed: %s", exc)
            return False

    def next_backoff(self) -> float:
        base = min(2.0 ** min(self._consecutive_failures, 6), self.max_backoff_sec)
        return base + random.uniform(0.0, min(2.0, base * 0.25))

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._last_wall = self._wall_clock()
        self._last_mono = self._mono_clock()
        self._task = asyncio.create_task(self._loop(), name="slack-watchdog")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        while not self._stop.is_set():
            wait_sec = (
                self.next_backoff() if self._consecutive_failures > 0 else self.interval_sec
            )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=wait_sec)
                break
            await self.check_once()


HomeOpenHandler = Callable[[str, Any], Awaitable[None]]
ActionHandler = Callable[[dict[str, Any], Any], Awaitable[None]]
ViewSubmitHandler = Callable[[dict[str, Any], Any], Awaitable[None]]


class SlackEventGateway:
    """Slack Socket Mode EventGateway implementing the unified EventGateway protocol."""

    name = "slack"

    def __init__(
        self,
        *,
        config: SlackConfig,
        secrets: SecretStore,
        db: Database,
        app: AsyncApp | None = None,
    ) -> None:
        self.config = config
        self.secrets = secrets
        self.db = db
        self._allowed_users = set(config.allowed_user_ids)
        self._app = app
        self._handler: AsyncSocketModeHandler | None = None
        self._sink: EventSink | None = None
        self._watchdog: SleepWakeWatchdog | None = None
        self._cached_proactive_channel: str = config.proactive_channel_id
        self._connected = False
        self._last_event_at: str | None = None
        self._home_handler: HomeOpenHandler | None = None
        self._action_handlers: dict[str, ActionHandler] = {}
        self._view_handlers: dict[str, ViewSubmitHandler] = {}

    @property
    def client(self) -> Any:
        if self._app is None:
            raise RuntimeError("Slack AsyncApp not initialized")
        return self._app.client

    def is_allowed_user(self, user_id: str | None) -> bool:
        return bool(user_id) and user_id in self._allowed_users

    def set_home_handler(self, handler: HomeOpenHandler) -> None:
        self._home_handler = handler

    def register_action_handler(self, action_id: str, handler: ActionHandler) -> None:
        self._action_handlers[action_id] = handler

    def register_view_handler(self, callback_id: str, handler: ViewSubmitHandler) -> None:
        self._view_handlers[callback_id] = handler

    async def resolve_context_key(
        self,
        *,
        channel: str,
        ts: str,
        thread_ts: str | None,
        is_dm: bool,
    ) -> tuple[str, str]:
        """Return (context_key, reply_thread_ts) following ADR-004."""
        if not is_dm:
            root_ts = thread_ts or ts
            return f"thread:{channel}:{root_ts}", root_ts

        if thread_ts and thread_ts != ts:
            candidate = f"thread:{channel}:{thread_ts}"
            if await self.db.get_session(candidate) is not None:
                return candidate, thread_ts
        return f"dm:{channel}", ""

    async def handle_incoming_slack_event(
        self,
        event: dict[str, Any],
        *,
        is_mention: bool = False,
        envelope_event_id: str = "",
    ) -> bool:
        """Validate, filter, and publish a Slack message/mention into EventBus."""
        if event.get("bot_id") or event.get("bot_profile"):
            return False

        subtype = event.get("subtype")
        if subtype not in _ALLOWED_SUBTYPES:
            return False

        user_id = str(event.get("user", ""))
        if not self.is_allowed_user(user_id):
            logger.warning("Ignoring Slack message from unauthorized user: %s", user_id)
            return False

        channel = str(event.get("channel", ""))
        channel_type = str(event.get("channel_type", ""))
        is_dm = (not is_mention) and (channel_type == "im" or channel.startswith("D"))
        ts = str(event.get("ts", ""))
        thread_ts = event.get("thread_ts")
        raw_text = str(event.get("text", ""))
        cleaned_text = (
            _MENTION_PREFIX_RE.sub("", raw_text).strip() if is_mention else raw_text.strip()
        )
        files = event.get("files") or []

        if not cleaned_text and not files:
            return False

        context_key, reply_thread_ts = await self.resolve_context_key(
            channel=channel,
            ts=ts,
            thread_ts=str(thread_ts) if thread_ts else None,
            is_dm=is_dm,
        )

        stable_id = envelope_event_id or f"{channel}:{ts}"
        bot_event = BotEvent(
            event_id=f"slack:{stable_id}",
            kind=EventKind.MESSAGE_RECEIVED,
            source=self.name,
            occurred_at=datetime.now(UTC),
            priority=EventPriority.INTERACTIVE,
            context_key=context_key,
            reply_target=ReplyTarget(
                channel=channel,
                thread_ts=reply_thread_ts,
                extra={"message_ts": ts, "user_id": user_id},
            ),
            payload={
                "text": cleaned_text,
                "user_id": user_id,
                "channel": channel,
                "message_ts": ts,
                "thread_ts": reply_thread_ts,
                "is_dm": is_dm,
                "files": files,
            },
            is_unattended=False,
        )
        self._last_event_at = datetime.now(UTC).isoformat()
        if self._sink is None:
            return False
        return await self._sink.publish(bot_event)

    async def resolve_proactive_channel(self) -> str:
        """Return configured proactive channel ID, or open/cache DM with primary allowed user."""
        if self._cached_proactive_channel:
            return self._cached_proactive_channel
        if not self.config.allowed_user_ids:
            raise SlackConfigError("Cannot resolve proactive DM channel without allowed_user_ids")
        resp = await self.client.conversations_open(users=self.config.allowed_user_ids[0])
        channel_id = str((resp.get("channel") or {}).get("id", ""))
        if not channel_id:
            raise RuntimeError(f"conversations_open returned no channel id: {resp}")
        self._cached_proactive_channel = channel_id
        return channel_id

    def _wire_bolt_listeners(self, app: AsyncApp) -> None:
        @app.event("message")
        async def _on_message(body: dict[str, Any], event: dict[str, Any]) -> None:
            if event.get("channel_type") != "im":
                return
            await self.handle_incoming_slack_event(
                event,
                is_mention=False,
                envelope_event_id=str(body.get("event_id", "")),
            )

        @app.event("app_mention")
        async def _on_mention(body: dict[str, Any], event: dict[str, Any]) -> None:
            await self.handle_incoming_slack_event(
                event,
                is_mention=True,
                envelope_event_id=str(body.get("event_id", "")),
            )

        @app.event("app_home_opened")
        async def _on_home_opened(event: dict[str, Any], client: Any) -> None:
            user_id = str(event.get("user", ""))
            if self._home_handler is not None:
                await self._home_handler(user_id, client)

        for action_id, handler in self._action_handlers.items():
            self._register_bolt_action(app, action_id, handler)

        for callback_id, handler in self._view_handlers.items():
            self._register_bolt_view(app, callback_id, handler)

    def _register_bolt_action(
        self, app: AsyncApp, action_id: str, handler: ActionHandler
    ) -> None:
        @app.action(action_id)
        async def _on_action(ack: Callable[[], Awaitable[None]], body: dict[str, Any], client: Any):
            await ack()
            user_id = str((body.get("user") or {}).get("id", ""))
            if not self.is_allowed_user(user_id):
                logger.warning(
                    "Rejected Slack action %s from unauthorized user %s", action_id, user_id
                )
                return
            await handler(body, client)

    def _register_bolt_view(
        self, app: AsyncApp, callback_id: str, handler: ViewSubmitHandler
    ) -> None:
        @app.view(callback_id)
        async def _on_view(ack: Callable[[], Awaitable[None]], body: dict[str, Any], client: Any):
            await ack()
            user_id = str((body.get("user") or {}).get("id", ""))
            if not self.is_allowed_user(user_id):
                logger.warning(
                    "Rejected Slack modal %s from unauthorized user %s", callback_id, user_id
                )
                return
            await handler(body, client)

    async def start(self, sink: EventSink) -> None:
        if not self._allowed_users:
            raise SlackConfigError(
                "slack.allowed_user_ids cannot be empty when starting SlackEventGateway"
            )
        bot_token = self.secrets.get(SecretKey.SLACK_BOT_TOKEN)
        app_token = self.secrets.get(SecretKey.SLACK_APP_TOKEN)
        if not bot_token or not app_token:
            raise SlackConfigError(
                "Missing Slack tokens in macOS Keychain. Run "
                "`agy-bot secrets set slack_bot_token` and `agy-bot secrets set slack_app_token`."
            )

        self._sink = sink
        if self._app is None:
            self._app = AsyncApp(token=bot_token)
        self._wire_bolt_listeners(self._app)

        self._handler = AsyncSocketModeHandler(self._app, app_token)
        await self._handler.connect_async()
        self._connected = True

        self._watchdog = SleepWakeWatchdog(
            interval_sec=self.config.watchdog_interval_sec,
            is_connected=self._check_socket_alive,
            reconnect=self._reconnect_socket,
        )
        self._watchdog.start()
        logger.info("SlackEventGateway connected via Socket Mode")

    async def _check_socket_alive(self) -> bool:
        if self._handler is None:
            return False
        sm_client = getattr(self._handler, "client", None)
        if sm_client is None:
            return False
        is_connected_fn = getattr(sm_client, "is_connected", None)
        if callable(is_connected_fn):
            res = is_connected_fn()
            return bool(await res if asyncio.iscoroutine(res) else res)
        return self._connected

    async def _reconnect_socket(self) -> None:
        if self._handler is None:
            return
        self._connected = False
        with contextlib.suppress(Exception):
            await self._handler.disconnect_async()
        await self._handler.connect_async()
        self._connected = True
        logger.info("SlackEventGateway reconnected via Socket Mode")

    async def stop(self) -> None:
        if self._watchdog is not None:
            await self._watchdog.stop()
            self._watchdog = None
        if self._handler is not None:
            with contextlib.suppress(Exception):
                await self._handler.close_async()
            self._handler = None
        self._connected = False

    async def health(self) -> GatewayHealth:
        alive = await self._check_socket_alive() if self._handler is not None else self._connected
        detail = "Connected (Socket Mode)" if alive else "Disconnected"
        return GatewayHealth(
            name=self.name,
            connected=alive,
            detail=detail,
            last_event_at=self._last_event_at,
        )
