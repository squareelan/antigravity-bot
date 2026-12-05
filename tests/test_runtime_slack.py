"""End-to-end mocked Slack pipeline test (SlackEventGateway -> EventBus -> BotCore -> Stream)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from agy_bot.config import load_app_config
from agy_bot.db import Database
from agy_bot.runtime import BotRuntime
from agy_bot.secrets import InMemorySecretStore, SecretKey
from agy_bot.slack_approvals import ACTION_ALLOW_ONCE

FAKE_ACP_SCRIPT = Path(__file__).resolve().parent / "fakes" / "fake_acp.py"


async def test_runtime_slack_message_stream_and_approval_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        'slack:\n  enabled: true\n  allowed_user_ids: ["U_IAN"]\n'
        "  stream_update_interval_sec: 0.2\n",
        encoding="utf-8",
    )
    cfg = load_app_config(tmp_path, require_slack_allowlist=True)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()

    client = AsyncMock()
    post_counter = [0]
    approval_posted = asyncio.Event()
    captured_approval_id = [""]

    async def fake_post(**kwargs: Any) -> dict[str, Any]:
        post_counter[0] += 1
        blocks = kwargs.get("blocks") or []
        if len(blocks) == 2 and blocks[1].get("type") == "actions":
            elems = blocks[1].get("elements") or []
            if elems and elems[0].get("action_id") == ACTION_ALLOW_ONCE:
                captured_approval_id[0] = elems[0]["value"]
                approval_posted.set()
        return {"ok": True, "ts": f"900.{post_counter[0]}"}

    client.chat_postMessage.side_effect = fake_post
    client.chat_update.return_value = {"ok": True}
    client.reactions_add.return_value = {"ok": True}
    client.reactions_remove.return_value = {"ok": True}

    fake_bolt_app = SimpleNamespace(client=client)
    store = InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-fake",
            SecretKey.SLACK_APP_TOKEN: "xapp-fake",
        }
    )

    runtime = BotRuntime.build(
        config=cfg,
        secrets=store,
        db=db,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        slack_app=fake_bolt_app,
    )
    assert runtime.slack is not None
    assert runtime.approvals is not None
    runtime.slack._sink = runtime.bus

    # Start EventBus worker directly (without opening a real Socket Mode WebSocket).
    runtime.bus._gateways.clear()
    await runtime.bus.start(runtime.handle_event)
    try:
        # Turn 1: regular DM message streams and finishes cleanly.
        await runtime.slack.handle_incoming_slack_event(
            {"user": "U_IAN", "channel": "D1", "channel_type": "im", "ts": "1.0", "text": "hello"},
            envelope_event_id="Ev1",
        )
        await runtime.bus._queue.join()
        assert "hello" in client.chat_update.call_args.kwargs["text"]

        # Turn 2: triggers reverse permission -> Block Kit card -> owner approves -> completes!
        await runtime.slack.handle_incoming_slack_event(
            {
                "user": "U_IAN",
                "channel": "D1",
                "channel_type": "im",
                "ts": "2.0",
                "text": "PERM_SHELL",
            },
            envelope_event_id="Ev2",
        )
        await asyncio.wait_for(approval_posted.wait(), timeout=3.0)
        assert captured_approval_id[0]

        approved = await runtime.approvals.handle_approval_action(
            {
                "user": {"id": "U_IAN"},
                "actions": [{"action_id": ACTION_ALLOW_ONCE, "value": captured_approval_id[0]}],
            },
            client,
        )
        assert approved is True
        await asyncio.wait_for(runtime.bus._queue.join(), timeout=3.0)
        assert "PERM_RESULT=allow" in client.chat_update.call_args.kwargs["text"]
    finally:
        await runtime.stop()
