"""Unit tests for T13: Slack Block Kit approvals, unauthorized block, stale/timeout & Cancel."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

from agy_bot.config import PermissionsConfig
from agy_bot.db import Database
from agy_bot.permissions import (
    PermissionDecision,
    PermissionGate,
    PermissionOption,
    PermissionRequest,
)
from agy_bot.slack_approvals import (
    ACTION_ALLOW_ONCE,
    ACTION_ALLOW_SESSION,
    ACTION_DENY,
    SlackApprovalBridge,
    build_approval_blocks,
)

OPTIONS = [
    PermissionOption(option_id="allow", name="Allow", kind="allow_once"),
    PermissionOption(option_id="deny", name="Deny", kind="reject_once"),
]


async def test_approval_card_allow_deny_unauthorized_duplicate_and_timeout(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    workspace = tmp_path / "workspace"
    (workspace / "memory").mkdir(parents=True)
    gate = PermissionGate(
        config=PermissionsConfig(mode="sandboxed_confirm", approval_timeout_seconds=1),
        workspace_dir=workspace,
        base_dir=tmp_path,
        db=db,
    )

    client = AsyncMock()
    client.chat_postMessage.return_value = {"ok": True, "ts": "500.1"}
    cancelled_keys: list[str] = []

    async def on_cancel(ctx_key: str) -> None:
        cancelled_keys.append(ctx_key)

    bridge = SlackApprovalBridge(
        permissions=gate,
        allowed_user_ids={"U_IAN"},
        get_client=lambda: client,
        get_fallback_channel=AsyncMock(return_value="D_FALLBACK"),
        on_cancel_turn=on_cancel,
    )
    bridge.bind_session_target("sess_1", "C_WORK", "10.0")
    gate.set_handlers(
        on_prompt=bridge.on_permission_prompt,
        on_timeout=bridge.on_permission_timeout,
    )

    req = PermissionRequest(
        request_id="1",
        session_id="sess_1",
        tool_name="run_command",
        tool_kind="execute",
        tool_title="ls -la",
        args={"CommandLine": "ls -la"},
        options=OPTIONS,
    )
    blocks = build_approval_blocks("aid_sample", req)
    assert len(blocks) == 2
    assert blocks[1]["elements"][0]["action_id"] == ACTION_ALLOW_ONCE
    assert blocks[1]["elements"][1]["action_id"] == ACTION_ALLOW_SESSION
    assert blocks[1]["elements"][2]["action_id"] == ACTION_DENY

    # Start handle_request in background so card posts.
    task = asyncio.create_task(gate.handle_request(req))
    await asyncio.sleep(0.05)
    assert client.chat_postMessage.call_count == 1
    posted_blocks = client.chat_postMessage.call_args.kwargs["blocks"]
    approval_id = posted_blocks[1]["elements"][0]["value"]

    # Unauthorized click must be rejected and NOT resolve future.
    unauth_ok = await bridge.handle_approval_action(
        {
            "user": {"id": "U_EVIL"},
            "actions": [{"action_id": ACTION_ALLOW_ONCE, "value": approval_id}],
        },
        client,
    )
    assert unauth_ok is False
    assert not task.done()

    # Owner clicks Approve once -> resolves future & updates card.
    ok = await bridge.handle_approval_action(
        {
            "user": {"id": "U_IAN"},
            "actions": [{"action_id": ACTION_ALLOW_ONCE, "value": approval_id}],
        },
        client,
    )
    assert ok is True
    outcome = await task
    assert outcome.decision == PermissionDecision.ALLOW_ONCE
    assert "Approved once" in client.chat_update.call_args.kwargs["text"]

    # Duplicate / stale click after resolution is idempotent and updates to Expired cleanly.
    dup = await bridge.handle_approval_action(
        {
            "user": {"id": "U_IAN"},
            "channel": {"id": "C_WORK"},
            "message": {"ts": "500.1"},
            "actions": [{"action_id": ACTION_DENY, "value": approval_id}],
        },
        client,
    )
    assert dup is False
    assert "Expired" in client.chat_update.call_args.kwargs["text"]

    # Timeout updates card in place to Timed out — denied.
    timeout_outcome = await gate.handle_request(req)
    assert timeout_outcome.decision == PermissionDecision.TIMEOUT
    assert "Timed out" in client.chat_update.call_args.kwargs["text"]

    # Cancel button handler enforces allowlist and triggers callback.
    assert (
        await bridge.handle_cancel_action(
            {"user": {"id": "U_EVIL"}, "actions": [{"value": "dm:D1"}]}, client
        )
        is False
    )
    assert (
        await bridge.handle_cancel_action(
            {
                "user": {"id": "U_IAN"},
                "channel": {"id": "D1"},
                "message": {"ts": "600.1"},
                "actions": [{"value": "dm:D1"}],
            },
            client,
        )
        is True
    )
    assert cancelled_keys == ["dm:D1"]
