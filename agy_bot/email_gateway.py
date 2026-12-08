"""Gmail IMAP IDLE EventGateway with UIDVALIDITY watermark, BODY.PEEK & wake catch-up (T18)."""

from __future__ import annotations

import asyncio
import contextlib
import email as email_lib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.header import decode_header
from email.message import Message
from typing import Protocol

import aioimaplib

from agy_bot.config import EmailGatewayConfig
from agy_bot.db import Database
from agy_bot.events import BotEvent, EventKind, EventPriority, EventSink, GatewayHealth
from agy_bot.retry import compute_backoff
from agy_bot.router import EventRouter, IncomingEmail
from agy_bot.secrets import SecretKey, SecretStore

logger = logging.getLogger("agy_bot.email")

CURSOR_KEY = "gmail_imap"
_UIDVALIDITY_RE = re.compile(r"UIDVALIDITY\s+(\d+)", re.IGNORECASE)
_UIDNEXT_RE = re.compile(r"UIDNEXT\s+(\d+)", re.IGNORECASE)
_AUTH_RETRY_SECONDS = 900.0


class EmailGatewayConfigError(RuntimeError):
    """Raised when EmailEventGateway is enabled without required Keychain credentials."""


class ImapAuthError(RuntimeError):
    """Raised when Gmail IMAP rejects credentials (e.g. revoked or wrong App Password)."""


class ImapClientProtocol(Protocol):
    """Minimal async IMAP interface supporting RFC 2177 IDLE and BODY.PEEK fetches."""

    async def connect_and_select(self, mailbox: str) -> tuple[int, int]:
        """Connect, login, select mailbox, and return (uidvalidity, uidnext)."""
        ...

    async def search_uids_after(self, last_uid: int) -> list[int]:
        """Return sorted UIDs strictly greater than `last_uid`."""
        ...

    async def fetch_peek_raw(self, uid: int) -> bytes:
        """Fetch raw RFC 822 message/header+body via BODY.PEEK[] (never setting \\Seen)."""
        ...

    async def idle_wait(self, timeout_sec: float) -> bool:
        """Wait in RFC 2177 IDLE up to `timeout_sec`. Returns True if mailbox event arrived."""
        ...

    async def close(self) -> None: ...


class AioImapClient:
    """Production Gmail IMAP4rev1 TLS + IDLE client built on aioimaplib."""

    def __init__(self, *, host: str, port: int, user: str, app_password: str) -> None:
        self._host = host
        self._port = port
        self._user = user
        self._app_password = app_password
        self._imap: aioimaplib.IMAP4_SSL | None = None

    async def connect_and_select(self, mailbox: str) -> tuple[int, int]:
        imap = aioimaplib.IMAP4_SSL(host=self._host, port=self._port)
        await imap.wait_hello_from_server()
        res = await imap.login(self._user, self._app_password)
        if res.result != "OK":
            await imap.logout()
            raise ImapAuthError(f"IMAP login failed: {res.result}")
        sel = await imap.select(mailbox)
        if sel.result != "OK":
            await imap.logout()
            raise RuntimeError(f"IMAP SELECT {mailbox} failed: {sel.result}")
        self._imap = imap

        uidvalidity = 0
        uidnext = 1
        for line in sel.lines:
            text = line.decode("utf-8", errors="ignore") if isinstance(line, bytes) else str(line)
            m_val = _UIDVALIDITY_RE.search(text)
            if m_val:
                uidvalidity = int(m_val.group(1))
            m_next = _UIDNEXT_RE.search(text)
            if m_next:
                uidnext = int(m_next.group(1))
        return uidvalidity, uidnext

    async def search_uids_after(self, last_uid: int) -> list[int]:
        assert self._imap is not None
        start_uid = max(1, last_uid + 1)
        res = await self._imap.uid_search(f"UID {start_uid}:*")
        if res.result != "OK" or not res.lines:
            return []
        raw = res.lines[0]
        text = raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else str(raw)
        uids = [int(tok) for tok in text.split() if tok.isdigit() and int(tok) > last_uid]
        return sorted(set(uids))

    async def fetch_peek_raw(self, uid: int) -> bytes:
        assert self._imap is not None
        # Strictly use BODY.PEEK[] so Gmail never marks unread emails as read!
        res = await self._imap.uid("fetch", str(uid), "(BODY.PEEK[])")
        if res.result != "OK":
            return b""
        for item in res.lines:
            if isinstance(item, (bytes, bytearray)) and len(item) > 40:
                return bytes(item)
        return b""

    async def idle_wait(self, timeout_sec: float) -> bool:
        assert self._imap is not None
        idle_task = await self._imap.idle_start(timeout=timeout_sec)
        got_event = False
        try:
            msg = await asyncio.wait_for(self._imap.wait_server_push(), timeout=timeout_sec)
            if msg:
                got_event = True
        except TimeoutError:
            got_event = False
        finally:
            self._imap.idle_done()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(idle_task, timeout=10.0)
        return got_event

    async def close(self) -> None:
        if self._imap is not None:
            with contextlib.suppress(Exception):
                await self._imap.logout()
            self._imap = None


def _decode_mime_header(raw: str | None) -> str:
    if not raw:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(raw):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_plain_preview(msg: Message, max_chars: int) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "").lower()
            if ctype == "text/plain" and "attachment" not in disp:
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace").strip()[:max_chars]
        return ""
    payload = msg.get_payload(decode=True)
    if not payload:
        return ""
    charset = msg.get_content_charset() or "utf-8"
    return payload.decode(charset, errors="replace").strip()[:max_chars]


def parse_raw_email(
    raw_bytes: bytes,
    *,
    uid: int,
    uidvalidity: int,
    max_preview_chars: int = 2000,
) -> IncomingEmail:
    msg = email_lib.message_from_bytes(raw_bytes)
    headers: dict[str, str] = {}
    for key in (
        "Auto-Submitted",
        "List-Unsubscribe",
        "List-Id",
        "Precedence",
        "X-Auto-Response-Suppress",
    ):
        val = msg.get(key)
        if val is not None:
            headers[key] = _decode_mime_header(val)

    return IncomingEmail(
        uid=uid,
        uidvalidity=uidvalidity,
        message_id=_decode_mime_header(msg.get("Message-ID")),
        sender=_decode_mime_header(msg.get("From")),
        subject=_decode_mime_header(msg.get("Subject")),
        date=_decode_mime_header(msg.get("Date")),
        preview=_extract_plain_preview(msg, max_preview_chars),
        headers=headers,
    )


ImapFactory = Callable[[], ImapClientProtocol]


class EmailEventGateway:
    """Watches Gmail over TLS IMAP IDLE and emits filtered EMAIL_RECEIVED BotEvents."""

    name = "gmail"

    def __init__(
        self,
        *,
        config: EmailGatewayConfig,
        secrets: SecretStore,
        db: Database,
        router: EventRouter,
        imap_factory: ImapFactory | None = None,
        on_auth_failure: Callable[[str], Awaitable[None]] | None = None,
        auth_retry_seconds: float = _AUTH_RETRY_SECONDS,
        now_fn: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        wall_clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.secrets = secrets
        self.db = db
        self.router = router
        self._imap_factory = imap_factory
        self._on_auth_failure = on_auth_failure
        self._auth_retry_seconds = auth_retry_seconds
        self._now = now_fn
        self._wall_clock = wall_clock
        self._mono_clock = mono_clock

        self._sink: EventSink | None = None
        self._client: ImapClientProtocol | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._connected = False
        self._last_event_at: str | None = None
        self._uidvalidity: int = 0
        self._last_uid: int = 0
        self._consecutive_failures: int = 0
        self._auth_failed: bool = False
        self._auth_alert_sent: bool = False

    def _create_client(self) -> ImapClientProtocol:
        if self._imap_factory is not None:
            return self._imap_factory()
        app_password = self.secrets.get(SecretKey.GMAIL_IMAP_APP_PASSWORD)
        if not app_password:
            raise EmailGatewayConfigError(
                "Missing gmail_imap_app_password in macOS Keychain. Run "
                "`agy-bot secrets set gmail_imap_app_password`."
            )
        if not self.config.imap_user:
            raise EmailGatewayConfigError("email.imap_user must be set in config.yaml")
        return AioImapClient(
            host=self.config.imap_host,
            port=self.config.imap_port,
            user=self.config.imap_user,
            app_password=app_password,
        )

    async def _load_cursor(self) -> tuple[int, int] | None:
        raw = await self.db.get_cursor(CURSOR_KEY)
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return int(data["uidvalidity"]), int(data["last_uid"])
        except (ValueError, KeyError, TypeError):
            return None

    async def _save_cursor(self, uidvalidity: int, last_uid: int) -> None:
        self._uidvalidity = uidvalidity
        self._last_uid = last_uid
        await self.db.set_cursor(
            CURSOR_KEY,
            json.dumps({"uidvalidity": uidvalidity, "last_uid": last_uid}),
        )

    async def initialize_watermark(self, client: ImapClientProtocol) -> tuple[int, int]:
        """Select mailbox and safely initialize or validate UIDVALIDITY cursor (no inbox flood)."""
        uidvalidity, uidnext = await client.connect_and_select(self.config.mailbox)
        saved = await self._load_cursor()
        if saved is None:
            watermark = max(0, uidnext - 1)
            await self._save_cursor(uidvalidity, watermark)
            logger.info(
                "Initialized Gmail IMAP watermark (uidvalidity=%d, last_uid=%d)",
                uidvalidity,
                watermark,
            )
            return uidvalidity, watermark

        saved_uv, saved_uid = saved
        if saved_uv != uidvalidity:
            watermark = max(0, uidnext - 1)
            await self._save_cursor(uidvalidity, watermark)
            logger.warning(
                "Gmail UIDVALIDITY changed (%d -> %d); reset watermark to %d",
                saved_uv,
                uidvalidity,
                watermark,
            )
            return uidvalidity, watermark

        self._uidvalidity = saved_uv
        self._last_uid = saved_uid
        return saved_uv, saved_uid

    async def sync_new_messages(self, client: ImapClientProtocol) -> int:
        """Fetch UIDs > last_uid via BODY.PEEK, filter pre-LLM, and publish new BotEvents."""
        if self._sink is None:
            return 0
        uids = await client.search_uids_after(self._last_uid)
        published_count = 0

        for uid in uids:
            raw = await client.fetch_peek_raw(uid)
            if not raw:
                await self._save_cursor(self._uidvalidity, uid)
                continue

            parsed = parse_raw_email(
                raw,
                uid=uid,
                uidvalidity=self._uidvalidity,
                max_preview_chars=self.config.max_preview_chars,
            )
            event_id = f"gmail:imap:{self._uidvalidity}:{uid}"
            now = self._now()
            decision = self.router.route_email(parsed, now=now)

            if not decision.should_process:
                # Record filtered email in SQLite with zero LLM tokens spent.
                await self.db.record_event_if_new(
                    event_id=event_id,
                    kind=EventKind.EMAIL_RECEIVED.value,
                    source=self.name,
                    occurred_at=now.astimezone(UTC).isoformat(),
                    status="filtered",
                    summary=f"{decision.reason}: {parsed.subject[:120]}",
                )
                await self._save_cursor(self._uidvalidity, uid)
                continue

            bot_event = BotEvent(
                event_id=event_id,
                kind=EventKind.EMAIL_RECEIVED,
                source=self.name,
                occurred_at=now.astimezone(UTC),
                priority=EventPriority.REALTIME,
                context_key=f"email:{self._uidvalidity}:{uid}",
                payload={
                    "uid": uid,
                    "uidvalidity": self._uidvalidity,
                    "message_id": parsed.message_id,
                    "sender": parsed.sender,
                    "sender_address": parsed.sender_address,
                    "subject": parsed.subject,
                    "date": parsed.date,
                    "is_vip": decision.is_vip,
                    "rule_id": decision.rule_id,
                    "target_channel_id": decision.target_channel_id,
                    "allow_network_read": decision.allow_network_read,
                    "allow_aside_read": decision.allow_aside_read,
                    "allowed_gsheets_write_ids": list(decision.allowed_gsheets_write_ids),
                    "prompt": decision.prompt,
                    "silence_tokens": list(decision.silence_tokens),
                },
                is_unattended=True,
            )
            if await self._sink.publish(bot_event):
                published_count += 1
                self._last_event_at = datetime.now(UTC).isoformat()
            await self._save_cursor(self._uidvalidity, uid)

        return published_count

    async def start(self, sink: EventSink) -> None:
        # Validate credentials eagerly on start so misconfiguration fails fast.
        _ = self._create_client()
        self._sink = sink
        self._stop.clear()
        self._task = asyncio.create_task(self._run_loop(), name="gmail-imap-gateway")
        logger.info("EmailEventGateway started for %s", self.config.imap_user)

    async def stop(self) -> None:
        self._stop.set()
        self._connected = False
        if self._client is not None:
            await self._client.close()
            self._client = None
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def health(self) -> GatewayHealth:
        if self._connected:
            detail = f"IMAP IDLE ({self.config.imap_user}, uid={self._last_uid})"
        elif self._auth_failed:
            detail = "Auth failed — update gmail_imap_app_password in Keychain"
        elif self._consecutive_failures > 0:
            detail = f"Reconnecting (attempt {self._consecutive_failures})"
        else:
            detail = "Disconnected"
        return GatewayHealth(
            name=self.name,
            connected=self._connected,
            detail=detail,
            last_event_at=self._last_event_at,
        )

    async def _run_loop(self) -> None:
        idle_sec = float(self.config.idle_renew_minutes * 60)
        while not self._stop.is_set():
            client = self._create_client()
            self._client = client
            try:
                await self.initialize_watermark(client)
                self._connected = True
                self._consecutive_failures = 0
                self._auth_failed = False
                self._auth_alert_sent = False
                await self.sync_new_messages(client)

                while not self._stop.is_set():
                    t_wall = self._wall_clock()
                    t_mono = self._mono_clock()
                    await client.idle_wait(idle_sec)
                    drift = (self._wall_clock() - t_wall) - (self._mono_clock() - t_mono)
                    if drift > 15.0:
                        logger.warning(
                            "macOS sleep/wake detected in Gmail IMAP (drift=%.1fs); reconnecting",
                            drift,
                        )
                        break
                    await self.sync_new_messages(client)
            except asyncio.CancelledError:
                raise
            except ImapAuthError as exc:
                self._connected = False
                self._auth_failed = True
                self._consecutive_failures += 1
                logger.error(
                    "Gmail IMAP authentication failed (%s); waiting %.0fs before recheck",
                    exc,
                    self._auth_retry_seconds,
                )
                if not self._auth_alert_sent and self._on_auth_failure is not None:
                    self._auth_alert_sent = True
                    with contextlib.suppress(Exception):
                        await self._on_auth_failure(
                            "Gmail IMAP sign-in failed. Update your App Password in Keychain "
                            "with `.venv/bin/agy-bot secrets set gmail_imap_app_password`."
                        )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=self._auth_retry_seconds)
            except Exception as exc:
                self._connected = False
                self._auth_failed = False
                self._consecutive_failures += 1
                delay = compute_backoff(
                    self._consecutive_failures - 1, base_sec=2.0, max_sec=60.0
                )
                logger.warning(
                    "Gmail IMAP connection error: %s (retrying in %.1fs)", exc, delay
                )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
            finally:
                self._connected = False
                await client.close()
                self._client = None


def build_raw_email_bytes(
    *,
    sender: str,
    subject: str,
    body: str,
    message_id: str = "<msg@example.com>",
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    """Helper to build RFC 822 email bytes cleanly for tests."""
    lines = [
        f"From: {sender}",
        f"Subject: {subject}",
        f"Message-ID: {message_id}",
        "Date: Fri, 04 Dec 2026 10:00:00 -0800",
        "Content-Type: text/plain; charset=utf-8",
    ]
    for k, v in (extra_headers or {}).items():
        lines.append(f"{k}: {v}")
    lines.append("")
    lines.append(body)
    return ("\r\n".join(lines)).encode("utf-8")
