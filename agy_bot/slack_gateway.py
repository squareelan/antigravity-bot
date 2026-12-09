"""Slack Socket Mode EventGateway with strict allowlist and macOS sleep/wake watchdog."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from agy_bot.config import SlackConfig, UserRole
from agy_bot.db import Database
from agy_bot.events import (
    BotEvent,
    EventKind,
    EventPriority,
    EventSink,
    GatewayHealth,
    ReplyTarget,
)
from agy_bot.retry import compute_backoff, is_permanent_slack_auth_error
from agy_bot.secrets import SecretKey, SecretStore
from agy_bot.slack_stream import slack_call_with_retry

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
        return compute_backoff(
            max(0, self._consecutive_failures - 1),
            base_sec=2.0,
            max_sec=self.max_backoff_sec,
        )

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
        wall_clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.secrets = secrets
        self.db = db
        self._user_roles = config.effective_users()
        self._allowed_users = set(self._user_roles.keys())
        self._admin_users = config.admin_user_ids()
        self._app = app
        self._bot_user_id: str = ""
        self._thread_history_warned = False
        self._wall_clock = wall_clock
        self._mono_clock = mono_clock
        self._handler: AsyncSocketModeHandler | None = None
        self._sink: EventSink | None = None
        self._watchdog: SleepWakeWatchdog | None = None
        self._cached_proactive_channel: str = ""
        self._proactive_channel_warned: bool = False
        self._connected = False
        self._last_event_at: str | None = None
        self._last_activity_mono: float = mono_clock()
        self._consecutive_failures: int = 0
        self._last_error: str = ""
        self._home_handler: HomeOpenHandler | None = None
        self._action_handlers: dict[str, ActionHandler] = {}
        self._action_patterns: list[tuple[re.Pattern[str], ActionHandler]] = []
        self._view_handlers: dict[str, ViewSubmitHandler] = {}
        self._bound_action_ids: set[str] = set()
        self._bound_view_ids: set[str] = set()
        self._listeners_wired: bool = False

    @property
    def client(self) -> Any:
        if self._app is None:
            raise RuntimeError("Slack AsyncApp not initialized")
        return self._app.client

    def role_for_user(self, user_id: str | None) -> UserRole | None:
        if not user_id:
            return None
        return self._user_roles.get(user_id)

    def is_allowed_user(self, user_id: str | None) -> bool:
        return self.role_for_user(user_id) is not None

    def is_admin_user(self, user_id: str | None) -> bool:
        return self.role_for_user(user_id) == UserRole.ADMIN

    def set_home_handler(self, handler: HomeOpenHandler) -> None:
        self._home_handler = handler

    def register_action_handler(self, action_id: str, handler: ActionHandler) -> None:
        self._action_handlers[action_id] = handler
        if (
            self._listeners_wired
            and self._app is not None
            and action_id not in self._bound_action_ids
        ):
            self._register_bolt_action(self._app, action_id, handler)

    def register_action_pattern(
        self, pattern: str | re.Pattern[str], handler: ActionHandler
    ) -> None:
        compiled = re.compile(pattern) if isinstance(pattern, str) else pattern
        self._action_patterns.append((compiled, handler))
        if self._listeners_wired and self._app is not None:
            self._register_bolt_action(self._app, compiled, handler)

    def register_view_handler(self, callback_id: str, handler: ViewSubmitHandler) -> None:
        self._view_handlers[callback_id] = handler
        if (
            self._listeners_wired
            and self._app is not None
            and callback_id not in self._bound_view_ids
        ):
            self._register_bolt_view(self._app, callback_id, handler)

    async def dispatch_action(self, body: dict[str, Any], client: Any) -> bool:
        """Dispatch a Slack interactive action directly (enforcing admin auth, useful in tests)."""
        user_id = str((body.get("user") or {}).get("id", ""))
        actions = body.get("actions") or []
        action_id = str((actions[0] if actions else {}).get("action_id", ""))
        if not self.is_admin_user(user_id):
            logger.warning("Rejected Slack action %s from non-admin user %s", action_id, user_id)
            return False
        if action_id in self._action_handlers:
            await self._action_handlers[action_id](body, client)
            return True
        for compiled, handler in self._action_patterns:
            if compiled.search(action_id):
                await handler(body, client)
                return True
        return False

    async def resolve_context_key(
        self,
        *,
        channel: str,
        ts: str,
        thread_ts: str | None,
        is_dm: bool,
        user_role: UserRole = UserRole.ADMIN,
    ) -> tuple[str, str]:
        """Return (context_key, reply_thread_ts) following ADR-004, isolated by user role."""
        if not is_dm:
            root_ts = thread_ts or ts
            if user_role == UserRole.ADMIN:
                return f"thread:{channel}:{root_ts}", root_ts
            return f"thread:{channel}:{root_ts}:{user_role.value}", root_ts

        if user_role == UserRole.ADMIN and thread_ts and thread_ts != ts:
            candidate = f"thread:{channel}:{thread_ts}"
            if await self.db.get_session(candidate) is not None:
                return candidate, thread_ts
        return f"dm:{channel}", ""

    def _strip_bot_mention_prefix(self, text: str, *, is_mention: bool) -> str:
        if is_mention:
            return _MENTION_PREFIX_RE.sub("", text).strip()
        if self._bot_user_id:
            prefix_re = re.compile(rf"^(?:<@{re.escape(self._bot_user_id)}>\s*)+")
            return prefix_re.sub("", text).strip()
        return text.strip()

    @staticmethod
    def _thread_cursor_key(channel: str, thread_ts: str, role: UserRole) -> str:
        return f"slack:thread_cursor:{channel}:{thread_ts}:{role.value}"

    async def _advance_thread_cursor(
        self, channel: str, thread_ts: str, role: UserRole, ts: str
    ) -> None:
        key = self._thread_cursor_key(channel, thread_ts, role)
        current = await self.db.get_cursor(key)
        if self._parse_ts(ts) > self._parse_ts(current):
            await self.db.set_cursor(key, ts)

    async def _fetch_unseen_thread_context(
        self,
        *,
        channel: str,
        thread_ts: str,
        current_ts: str,
        role: UserRole,
        max_messages: int = 15,
        max_chars: int = 4000,
    ) -> tuple[str, bool]:
        """Fetch earlier unseen messages in a Slack channel thread + non-admin presence flag."""
        if self._app is None or not channel or not thread_ts or thread_ts == current_ts:
            return "", False
        cursor_key = self._thread_cursor_key(channel, thread_ts, role)
        saved_cursor = await self.db.get_cursor(cursor_key)
        saved_num = self._parse_ts(saved_cursor)
        current_num = self._parse_ts(current_ts)

        try:
            resp = await slack_call_with_retry(
                self.client.conversations_replies,
                channel=channel,
                ts=thread_ts,
                limit=30,
            )
        except Exception as exc:
            if not self._thread_history_warned:
                self._thread_history_warned = True
                logger.warning(
                    "Could not fetch Slack thread replies via conversations.replies "
                    "(ensure channels:history / groups:history scopes are installed): %s",
                    exc,
                )
            else:
                logger.debug(
                    "Slack thread replies fetch skipped for %s/%s: %s", channel, thread_ts, exc
                )
            return "", False

        unseen_entries: list[tuple[str, bool]] = []
        for msg in resp.get("messages") or []:
            msg_ts = str(msg.get("ts", ""))
            msg_num = self._parse_ts(msg_ts)
            if msg_num <= 0 or msg_num >= current_num:
                continue
            if saved_cursor is not None and msg_num <= saved_num:
                continue
            if msg.get("bot_id") or msg.get("bot_profile"):
                continue
            msg_user = str(msg.get("user", ""))
            if not self.is_allowed_user(msg_user):
                continue
            text = self._strip_bot_mention_prefix(str(msg.get("text", "")), is_mention=False)
            if not text:
                continue
            unseen_entries.append((f"- <@{msg_user}>: {text}", not self.is_admin_user(msg_user)))

        if not unseen_entries:
            return "", False

        selected = unseen_entries[-max_messages:]
        has_non_admin = any(is_non_admin for _, is_non_admin in selected)
        rendered = "\n".join(line for line, _ in selected)
        if len(rendered) > max_chars:
            rendered = rendered[-max_chars:]
        return rendered, has_non_admin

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
        user_role = self.role_for_user(user_id)
        if user_role is None:
            logger.warning("Ignoring Slack message from unauthorized user: %s", user_id)
            return False

        channel = str(event.get("channel", ""))
        channel_type = str(event.get("channel_type", ""))
        is_private_dm = (channel_type == "im") or (
            channel.startswith("D") and channel_type != "mpim"
        )
        is_private_admin_surface = is_private_dm and (user_role == UserRole.ADMIN)
        ts = str(event.get("ts", ""))
        thread_ts = event.get("thread_ts")
        raw_text = str(event.get("text", ""))
        cleaned_text = self._strip_bot_mention_prefix(raw_text, is_mention=is_mention)
        files = event.get("files") or []

        if not cleaned_text and not files:
            return False

        context_key, reply_thread_ts = await self.resolve_context_key(
            channel=channel,
            ts=ts,
            thread_ts=str(thread_ts) if thread_ts else None,
            is_dm=is_private_dm,
            user_role=user_role,
        )

        prompt_text = cleaned_text
        thread_has_non_admin = False
        if not is_private_dm and reply_thread_ts and ts:
            if thread_ts and str(thread_ts) != ts and not cleaned_text.startswith("!"):
                thread_ctx, thread_has_non_admin = await self._fetch_unseen_thread_context(
                    channel=channel,
                    thread_ts=reply_thread_ts,
                    current_ts=ts,
                    role=user_role,
                )
                if thread_ctx:
                    prompt_text = (
                        "[Earlier messages in this Slack thread]\n"
                        f"{thread_ctx}\n\n"
                        "[Latest message]\n"
                        f"{cleaned_text}"
                    )
            await self._advance_thread_cursor(channel, reply_thread_ts, user_role, ts)

        # Canonical `(channel, ts)` key ensures live Socket Mode events, reconnect replays,
        # and `conversations.history` catch-up fetches deduplicate atomically in SQLite.
        if channel and ts:
            event_id = f"slack:msg:{channel}:{ts}"
        else:
            event_id = f"slack:{envelope_event_id or f'{channel}:{ts}'}"

        bot_event = BotEvent(
            event_id=event_id,
            kind=EventKind.MESSAGE_RECEIVED,
            source=self.name,
            occurred_at=datetime.now(UTC),
            priority=EventPriority.INTERACTIVE,
            context_key=context_key,
            reply_target=ReplyTarget(
                channel=channel,
                thread_ts=reply_thread_ts,
                extra={"message_ts": ts, "user_id": user_id, "user_role": user_role.value},
            ),
            payload={
                "text": prompt_text,
                "user_id": user_id,
                "user_role": user_role.value,
                "channel": channel,
                "message_ts": ts,
                "thread_ts": reply_thread_ts,
                "is_dm": is_private_dm,
                "is_private_admin_surface": is_private_admin_surface,
                "thread_has_non_admin": thread_has_non_admin,
                "files": files,
            },
            is_unattended=False,
        )
        self._last_event_at = datetime.now(UTC).isoformat()
        self._last_activity_mono = self._mono_clock()
        if is_private_dm and channel and ts:
            await self._advance_dm_cursor(channel, ts)
        if self._sink is None:
            return False
        return await self._sink.publish(bot_event)

    @staticmethod
    def _dm_cursor_key(channel: str) -> str:
        return f"slack:dm_cursor:{channel}"

    @staticmethod
    def _parse_ts(ts: str | None) -> float:
        try:
            return float(ts or "0")
        except ValueError:
            return 0.0

    async def _advance_dm_cursor(self, channel: str, ts: str) -> None:
        key = self._dm_cursor_key(channel)
        current = await self.db.get_cursor(key)
        if self._parse_ts(ts) > self._parse_ts(current):
            await self.db.set_cursor(key, ts)

    async def catch_up_missed_dms(self) -> int:
        """Catch up owner DM messages & active DM thread replies missed during disconnect."""
        if self._app is None:
            return 0
        try:
            channel = await self.resolve_proactive_channel()
        except Exception as exc:
            logger.warning("Skipping Slack DM catch-up (could not resolve DM channel): %s", exc)
            return 0

        cursor_key = self._dm_cursor_key(channel)
        saved_cursor = await self.db.get_cursor(cursor_key)

        if saved_cursor is None:
            # First boot: set watermark to latest DM message so old history never floods.
            latest_ts = f"{self._wall_clock():.6f}"
            try:
                hist = await slack_call_with_retry(
                    self.client.conversations_history,
                    channel=channel,
                    limit=1,
                )
                msgs = hist.get("messages") or []
                if msgs and msgs[0].get("ts"):
                    latest_ts = str(msgs[0]["ts"])
            except Exception as exc:
                logger.warning("Failed initializing Slack DM cursor from history: %s", exc)
            await self.db.set_cursor(cursor_key, latest_ts)
            logger.info("Initialized Slack DM catch-up watermark (%s -> %s)", channel, latest_ts)
            return 0

        candidates: dict[str, dict[str, Any]] = {}
        try:
            hist = await slack_call_with_retry(
                self.client.conversations_history,
                channel=channel,
                oldest=saved_cursor,
                inclusive=False,
                limit=50,
            )
            for msg in hist.get("messages") or []:
                ts = str(msg.get("ts", ""))
                if ts and self._parse_ts(ts) > self._parse_ts(saved_cursor):
                    candidates[ts] = {**msg, "channel": channel, "channel_type": "im"}
        except Exception as exc:
            logger.warning("Slack DM history catch-up failed: %s", exc)

        # Also catch up replies inside active DM threads (e.g. proactive / email alert threads).
        since_24h = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
        recent_threads = await self.db.list_recent_thread_sessions(channel, since_iso=since_24h)
        for sess in recent_threads:
            try:
                rep = await slack_call_with_retry(
                    self.client.conversations_replies,
                    channel=channel,
                    ts=sess.thread_ts,
                    oldest=saved_cursor,
                    limit=20,
                )
                for msg in rep.get("messages") or []:
                    ts = str(msg.get("ts", ""))
                    if (
                        ts
                        and ts != sess.thread_ts
                        and self._parse_ts(ts) > self._parse_ts(saved_cursor)
                    ):
                        candidates[ts] = {
                            **msg,
                            "channel": channel,
                            "channel_type": "im",
                            "thread_ts": str(msg.get("thread_ts") or sess.thread_ts),
                        }
            except Exception as exc:
                logger.debug("Slack thread catch-up skipped for %s: %s", sess.thread_ts, exc)

        if not candidates:
            return 0

        now_wall = self._wall_clock()
        max_age = float(self.config.catchup_max_age_seconds)
        published_count = 0
        highest_ts = saved_cursor

        for ts in sorted(candidates, key=self._parse_ts):
            msg = candidates[ts]
            if self._parse_ts(ts) > self._parse_ts(highest_ts):
                highest_ts = ts
            age_sec = now_wall - self._parse_ts(ts)
            if age_sec > max_age:
                logger.info(
                    "Skipping stale missed Slack DM ts=%s (age=%.0fs > max=%ds)",
                    ts,
                    age_sec,
                    int(max_age),
                )
                continue
            if await self.handle_incoming_slack_event(msg, is_mention=False):
                published_count += 1

        await self._advance_dm_cursor(channel, highest_ts)
        if published_count:
            logger.info(
                "Caught up %d missed Slack DM message(s) after reconnect (cursor=%s)",
                published_count,
                highest_ts,
            )
        return published_count

    async def resolve_proactive_channel(self) -> str:
        """Fail-closed proactive DM resolver: validates `D...` via `im:read` or opens admin DM."""
        if self._cached_proactive_channel:
            return self._cached_proactive_channel
        if not self._admin_users:
            raise SlackConfigError("Cannot resolve proactive DM channel without an admin user")

        configured = self.config.proactive_channel_id.strip()
        if configured:
            if configured.startswith("D"):
                try:
                    info = await self.client.conversations_info(channel=configured)
                    ch = info.get("channel") or {}
                    if (
                        ch.get("is_im") is True
                        and not ch.get("is_mpim")
                        and str(ch.get("user", "")) in self._admin_users
                    ):
                        self._cached_proactive_channel = configured
                        return configured
                    self._warn_proactive_fallback(
                        f"Configured proactive_channel_id {configured!r} is not a 1:1 admin DM "
                        "(falling back to admin DM via conversations.open)"
                    )
                except Exception as exc:
                    self._warn_proactive_fallback(
                        f"Could not verify proactive_channel_id {configured!r} via "
                        f"conversations.info ({exc}); falling back to conversations.open"
                    )
            else:
                self._warn_proactive_fallback(
                    f"Configured proactive_channel_id {configured!r} is not a 1:1 DM (D...); "
                    "refusing shared channel and falling back to admin DM"
                )

        resp = await self.client.conversations_open(users=self._admin_users[0])
        channel_id = str((resp.get("channel") or {}).get("id", ""))
        if not channel_id:
            raise RuntimeError(f"conversations_open returned no channel id: {resp}")
        self._cached_proactive_channel = channel_id
        return channel_id

    def _warn_proactive_fallback(self, message: str) -> None:
        if not self._proactive_channel_warned:
            self._proactive_channel_warned = True
            logger.warning(message)

    def _wire_bolt_listeners(self, app: AsyncApp) -> None:
        if self._listeners_wired:
            return
        self._listeners_wired = True

        @app.event("message")
        async def _on_message(body: dict[str, Any], event: dict[str, Any]) -> None:
            channel_type = str(event.get("channel_type", ""))
            if channel_type == "im":
                await self.handle_incoming_slack_event(
                    event,
                    is_mention=False,
                    envelope_event_id=str(body.get("event_id", "")),
                )
                return
            if channel_type in ("channel", "group"):
                text = str(event.get("text", ""))
                # Explicit @bot mentions are handled by the `app_mention` listener cleanly.
                if self._bot_user_id and f"<@{self._bot_user_id}>" in text:
                    return
                channel = str(event.get("channel", ""))
                thread_ts = str(event.get("thread_ts", ""))
                if channel and thread_ts and await self.db.has_thread_session(channel, thread_ts):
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

        for compiled, handler in self._action_patterns:
            self._register_bolt_action(app, compiled, handler)

        for callback_id, handler in self._view_handlers.items():
            self._register_bolt_view(app, callback_id, handler)

    def _register_bolt_action(
        self, app: AsyncApp, matcher: str | re.Pattern[str], handler: ActionHandler
    ) -> None:
        is_exact = isinstance(matcher, str)
        if is_exact:
            self._bound_action_ids.add(matcher)
        label = matcher if is_exact else matcher.pattern

        @app.action(matcher)
        async def _on_action(ack: Callable[[], Awaitable[None]], body: dict[str, Any], client: Any):
            await ack()
            user_id = str((body.get("user") or {}).get("id", ""))
            if not self.is_admin_user(user_id):
                logger.warning(
                    "Rejected Slack action %s from non-admin user %s", label, user_id
                )
                return
            target = self._action_handlers.get(matcher, handler) if is_exact else handler
            await target(body, client)

    def _register_bolt_view(
        self, app: AsyncApp, callback_id: str, handler: ViewSubmitHandler
    ) -> None:
        self._bound_view_ids.add(callback_id)

        @app.view(callback_id)
        async def _on_view(ack: Callable[[], Awaitable[None]], body: dict[str, Any], client: Any):
            await ack()
            user_id = str((body.get("user") or {}).get("id", ""))
            if not self.is_admin_user(user_id):
                logger.warning(
                    "Rejected Slack modal %s from non-admin user %s", callback_id, user_id
                )
                return
            target = self._view_handlers.get(callback_id, handler)
            await target(body, client)

    async def start(self, sink: EventSink) -> None:
        if not self._allowed_users or not self._admin_users:
            raise SlackConfigError(
                "slack.users / slack.allowed_user_ids must include at least one admin user "
                "when starting SlackEventGateway"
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
        try:
            await self._handler.connect_async()
            self._connected = True
            self._consecutive_failures = 0
            self._last_error = ""
            self._last_activity_mono = self._mono_clock()
            logger.info("SlackEventGateway connected via Socket Mode")
            with contextlib.suppress(Exception):
                auth_info = await asyncio.wait_for(self.client.auth_test(), timeout=5.0)
                self._bot_user_id = str(auth_info.get("user_id", ""))
            await self.catch_up_missed_dms()
        except Exception as exc:
            if is_permanent_slack_auth_error(exc):
                raise
            self._connected = False
            self._consecutive_failures = 1
            self._last_error = str(exc)
            logger.warning(
                "Slack Socket Mode initial connect failed (%s); starting in degraded mode "
                "and retrying via watchdog",
                exc,
            )

        self._watchdog = SleepWakeWatchdog(
            interval_sec=self.config.watchdog_interval_sec,
            is_connected=self._check_socket_alive,
            reconnect=self._reconnect_socket,
            wall_clock=self._wall_clock,
            mono_clock=self._mono_clock,
        )
        if not self._connected:
            self._watchdog._consecutive_failures = 1
        self._watchdog.start()

    async def _check_socket_alive(self) -> bool:
        if self._handler is None:
            return False
        sm_client = getattr(self._handler, "client", None)
        if sm_client is None:
            return False
        is_connected_fn = getattr(sm_client, "is_connected", None)
        alive = self._connected
        if callable(is_connected_fn):
            res = is_connected_fn()
            alive = bool(await res if asyncio.iscoroutine(res) else res)
        if not alive:
            return False

        # Active liveness probe catches silent half-open TCP drops after Wi-Fi/VPN changes.
        idle_sec = self._mono_clock() - self._last_activity_mono
        if idle_sec >= (2.0 * self.config.watchdog_interval_sec) and self._app is not None:
            try:
                await asyncio.wait_for(self.client.auth_test(), timeout=5.0)
                self._last_activity_mono = self._mono_clock()
            except Exception as exc:
                logger.warning("Slack active liveness probe failed (%s); marking unhealthy", exc)
                self._last_error = str(exc)
                return False
        return True

    async def _reconnect_socket(self) -> None:
        if self._handler is None:
            return
        self._connected = False
        with contextlib.suppress(Exception):
            await self._handler.disconnect_async()
        try:
            await self._handler.connect_async()
        except Exception as exc:
            self._consecutive_failures += 1
            self._last_error = str(exc)
            raise
        was_degraded = self._consecutive_failures > 0
        self._connected = True
        self._consecutive_failures = 0
        self._last_error = ""
        self._last_activity_mono = self._mono_clock()
        logger.info(
            "SlackEventGateway %s via Socket Mode",
            "recovered" if was_degraded else "reconnected",
        )
        await self.catch_up_missed_dms()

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
        if alive:
            reconn = self._watchdog.reconnect_count if self._watchdog is not None else 0
            detail = (
                f"Connected (Socket Mode, reconnects={reconn})"
                if reconn > 0
                else "Connected (Socket Mode)"
            )
        elif self._consecutive_failures > 0:
            err_hint = f": {self._last_error[:80]}" if self._last_error else ""
            detail = f"Reconnecting (attempt {self._consecutive_failures}{err_hint})"
        else:
            detail = "Disconnected"
        return GatewayHealth(
            name=self.name,
            connected=alive,
            detail=detail,
            last_event_at=self._last_event_at,
        )
