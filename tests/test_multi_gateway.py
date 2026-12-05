"""Integration-level mocked tests for T19: multi-gateway wiring, proactive delivery & CLI."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from agy_bot.cli import run_heartbeat_once
from agy_bot.config import load_app_config
from agy_bot.db import Database
from agy_bot.email_gateway import build_raw_email_bytes
from agy_bot.events import BotEvent, EventKind, EventPriority
from agy_bot.runtime import BotRuntime
from agy_bot.secrets import InMemorySecretStore, SecretKey

FAKE_ACP_SCRIPT = Path(__file__).resolve().parent / "fakes" / "fake_acp.py"


class _FakeImap:
    def __init__(self, messages: dict[int, bytes], *, uidvalidity: int = 777) -> None:
        self.messages = messages
        self.uidvalidity = uidvalidity

    async def connect_and_select(self, mailbox: str) -> tuple[int, int]:
        return self.uidvalidity, 100

    async def search_uids_after(self, last_uid: int) -> list[int]:
        return sorted(uid for uid in self.messages if uid > last_uid)

    async def fetch_peek_raw(self, uid: int) -> bytes:
        return self.messages.get(uid, b"")

    async def idle_wait(self, timeout_sec: float) -> bool:
        await asyncio.sleep(0.05)
        return False

    async def close(self) -> None:
        return None


def _make_slack_client() -> tuple[AsyncMock, list[tuple[str, dict[str, Any]]]]:
    client = AsyncMock()
    posted: list[tuple[str, dict[str, Any]]] = []

    async def fake_post(**kwargs: Any) -> dict[str, Any]:
        ts = f"500.{len(posted) + 1}"
        posted.append((ts, kwargs))
        return {"ok": True, "ts": ts}

    client.chat_postMessage.side_effect = fake_post
    client.chat_update.return_value = {"ok": True}
    client.reactions_add.return_value = {"ok": True}
    client.reactions_remove.return_value = {"ok": True}
    client.conversations_open.return_value = {"ok": True, "channel": {"id": "D_OWNER"}}
    client.views_publish.return_value = {"ok": True}
    return client, posted


async def test_proactive_silence_alert_delivery_and_thread_session_continuation(
    tmp_path: Path,
) -> None:
    (tmp_path / "config.yaml").write_text(
        'slack:\n  enabled: true\n  allowed_user_ids: ["U_IAN"]\n'
        "  stream_update_interval_sec: 0.2\n"
        "email:\n  enabled: true\n  imap_user: ian@example.com\n",
        encoding="utf-8",
    )
    (tmp_path / "events.yaml").write_text(
        "email_filters:\n"
        "  vip_senders:\n"
        "    - boss@example.com\n"
        "routes:\n"
        "  email.received:\n"
        "    enabled: true\n"
        "    respect_quiet_hours: true\n"
        "    allow_vip_during_quiet_hours: true\n"
        "    prompt_template: |\n"
        "      Summarize: {sender} / {subject} / {preview}\n",
        encoding="utf-8",
    )
    cfg = load_app_config(tmp_path, require_slack_allowlist=True)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()

    client, posted = _make_slack_client()
    fake_bolt_app = SimpleNamespace(client=client)
    store = InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-fake",
            SecretKey.SLACK_APP_TOKEN: "xapp-fake",
            SecretKey.GMAIL_IMAP_APP_PASSWORD: "fake-app-password",
        }
    )
    imap = _FakeImap(
        {
            101: build_raw_email_bytes(
                sender="Boss <boss@example.com>",
                subject="Urgent Q4 review",
                body="Please review the numbers before 3pm.",
            )
        }
    )

    runtime = BotRuntime.build(
        config=cfg,
        secrets=store,
        db=db,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        slack_app=fake_bolt_app,
        imap_factory=lambda: imap,
        scheduler_poll_sec=3600.0,
    )
    assert runtime.slack is not None
    assert runtime.scheduler is not None
    assert runtime.email is not None
    assert runtime.home is not None

    # Wire gateway sinks without opening real network sockets.
    runtime.slack._sink = runtime.bus
    runtime.scheduler._sink = runtime.bus
    runtime.email._sink = runtime.bus
    runtime.bus._gateways.clear()
    await runtime.bus.start(runtime.handle_event)

    try:
        # 1. HEARTBEAT_OK stays completely silent and marks job_runs as no_action.
        (cfg.bot.workspace_dir / "HEARTBEAT.md").write_text(
            "FORCE_HEARTBEAT_OK", encoding="utf-8"
        )
        triggered = await runtime.scheduler.trigger_heartbeat_now(manual=True)
        assert triggered is True
        await asyncio.wait_for(runtime.bus._queue.join(), timeout=5.0)
        assert client.chat_postMessage.call_count == 0
        runs = await db.list_recent_job_runs(limit=1)
        assert runs[0].status == "no_action"

        # 2. Actionable heartbeat via App Home trigger posts to Slack AND binds thread session.
        (cfg.bot.workspace_dir / "HEARTBEAT.md").write_text(
            "Check urgent deadline: Q4 ship list", encoding="utf-8"
        )
        await runtime.home.handle_run_heartbeat({"user": {"id": "U_IAN"}}, client)
        await asyncio.wait_for(runtime.bus._queue.join(), timeout=5.0)

        # App Home triggers heartbeat and proactive alert posts to Slack.
        proactive_posts = [
            (ts, kw) for ts, kw in posted if "Q4 ship list" in kw.get("text", "")
        ]
        assert len(proactive_posts) == 1
        hb_post_ts = proactive_posts[0][0]
        runs = await db.list_recent_job_runs(limit=1)
        assert runs[0].status == "delivered"

        # Verify thread session binding lets a Slack thread reply continue the exact same session!
        bound = await db.get_session(f"thread:D_OWNER:{hb_post_ts}")
        assert bound is not None
        proactive_sid = bound.session_id

        await runtime.slack.handle_incoming_slack_event(
            {
                "user": "U_IAN",
                "channel": "D_OWNER",
                "channel_type": "im",
                "ts": "600.1",
                "thread_ts": hb_post_ts,
                "text": "SESSION_ID_CHECK",
            },
            envelope_event_id="EvThreadReply1",
        )
        await asyncio.wait_for(runtime.bus._queue.join(), timeout=5.0)
        assert f"SESSION={proactive_sid}" in client.chat_update.call_args.kwargs["text"]

        # 3. EmailEventGateway sync -> VIP email alert -> thread reply continues same session!
        await runtime.email.initialize_watermark(imap)
        count = await runtime.email.sync_new_messages(imap)
        assert count == 1
        await asyncio.wait_for(runtime.bus._queue.join(), timeout=5.0)

        email_posts = [
            (ts, kw)
            for ts, kw in posted
            if "*New email from Boss <boss@example.com>* — Urgent Q4 review"
            in kw.get("text", "")
        ]
        assert len(email_posts) == 1
        email_post_ts = email_posts[0][0]
        email_bound = await db.get_session(f"thread:D_OWNER:{email_post_ts}")
        assert email_bound is not None

        await runtime.slack.handle_incoming_slack_event(
            {
                "user": "U_IAN",
                "channel": "D_OWNER",
                "channel_type": "im",
                "ts": "600.2",
                "thread_ts": email_post_ts,
                "text": "SESSION_ID_CHECK",
            },
            envelope_event_id="EvEmailThreadReply1",
        )
        await asyncio.wait_for(runtime.bus._queue.join(), timeout=5.0)
        assert f"SESSION={email_bound.session_id}" in client.chat_update.call_args.kwargs["text"]

        # 4. Maintenance event prunes expired attachments & releases overlap guard.
        att_dir = cfg.bot.workspace_dir / ".attachments"
        att_dir.mkdir(parents=True, exist_ok=True)
        old_file = att_dir / "old.txt"
        old_file.write_text("stale", encoding="utf-8")
        old_ts = time.time() - (20 * 86400)
        os.utime(old_file, (old_ts, old_ts))

        await runtime.bus.publish(
            BotEvent(
                event_id="maint:1",
                kind=EventKind.SCHEDULE_MAINTENANCE,
                source="scheduler",
                priority=EventPriority.MAINTENANCE,
                context_key="job:maintenance",
                payload={"job_id": "maintenance"},
                is_unattended=True,
            )
        )
        await asyncio.wait_for(runtime.bus._queue.join(), timeout=5.0)
        assert not old_file.exists()
        assert "maintenance" not in runtime.scheduler._in_flight

        # 5. !jobs, !gateways, and !heartbeat commands work through BotCore hooks.
        jobs_resp = await runtime.core.handle_message(context_key="dm:D_OWNER", text="!jobs")
        assert "heartbeat" in jobs_resp.text
        assert "delivered" in jobs_resp.text

        gw_resp = await runtime.core.handle_message(context_key="dm:D_OWNER", text="!gateways")
        assert "No gateways registered" in gw_resp.text or "Event Gateways" in gw_resp.text

        hb_cmd = await runtime.core.handle_message(context_key="dm:D_OWNER", text="!heartbeat")
        assert "Heartbeat check queued" in hb_cmd.text
        await asyncio.wait_for(runtime.bus._queue.join(), timeout=5.0)
    finally:
        await runtime.stop()


async def test_cli_heartbeat_once_silent_and_actionable(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("slack:\n  enabled: false\n", encoding="utf-8")
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)

    # Silent path
    (ws / "HEARTBEAT.md").write_text("FORCE_HEARTBEAT_OK", encoding="utf-8")
    out_silent: list[str] = []
    rc = await run_heartbeat_once(
        tmp_path,
        output_fn=out_silent.append,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
    )
    assert rc == 0
    assert any("HEARTBEAT_OK" in line for line in out_silent)

    # Actionable path
    (ws / "HEARTBEAT.md").write_text("Check flight confirmation", encoding="utf-8")
    out_alert: list[str] = []
    rc = await run_heartbeat_once(
        tmp_path,
        output_fn=out_alert.append,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
    )
    assert rc == 0
    assert any("Check flight confirmation" in line for line in out_alert)

    # Empty/cancelled response fails cleanly rather than falsely marking delivered
    (ws / "HEARTBEAT.md").write_text("FORCE_EMPTY", encoding="utf-8")
    out_empty: list[str] = []
    rc_empty = await run_heartbeat_once(
        tmp_path,
        output_fn=out_empty.append,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
    )
    assert rc_empty == 1
    assert any("Empty response" in line for line in out_empty)
