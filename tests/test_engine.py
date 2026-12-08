"""Unit tests for AgyAcpEngine taint, surface, deny_all_tools & turn-scoped untrusted reads."""

from __future__ import annotations

import sys
from pathlib import Path

from agy_bot.config import AgyConfig, PermissionsConfig
from agy_bot.db import Database
from agy_bot.engine import AgyAcpEngine
from agy_bot.permissions import PermissionDecision, PermissionGate, PermissionRequest

FAKE_ACP = str(Path(__file__).resolve().parent / "fakes" / "fake_acp.py")


async def test_engine_propagates_taint_surface_and_turn_scoped_untrusted_read(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "data" / "bot.db")
    await db.initialize()
    workspace = tmp_path / "workspace"
    (workspace / "memory").mkdir(parents=True, exist_ok=True)
    gate = PermissionGate(
        config=PermissionsConfig(),
        workspace_dir=workspace,
        base_dir=tmp_path,
        db=db,
    )

    seen_requests: list[PermissionRequest] = []

    async def _on_perm(req: PermissionRequest):
        seen_requests.append(req)
        return await gate.handle_request(req)

    engine = AgyAcpEngine(
        config=AgyConfig(),
        workspace_dir=workspace,
        on_permission_request=_on_perm,
        command_override=[sys.executable, FAKE_ACP],
    )
    await engine.start()
    try:
        sid = await engine.new_session()

        # Verify turn flags propagate into PermissionRequest via reverse RPC.
        async def _deny_prompt(aid: str, _req: PermissionRequest) -> None:
            gate.resolve(aid, PermissionDecision.DENY, decided_by="U1")

        gate.set_handlers(on_prompt=_deny_prompt)
        res = await engine.prompt(
            sid,
            "PERM_SHELL",
            is_tainted=True,
            is_private_admin_surface=False,
            deny_all_tools=True,
            allow_drafts=False,
        )
        assert res.read_untrusted is False
        assert len(seen_requests) == 1
        req = seen_requests[0]
        assert req.is_tainted is True
        assert req.is_private_admin_surface is False
        assert req.deny_all_tools is True
        assert req.allow_drafts is False

        # Verify `status: "pending"` tool_call update does NOT prematurely taint a turn!
        engine._turn_read_untrusted[sid] = False
        engine._turn_had_tool_call[sid] = False
        await engine._dispatch(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call",
                        "name": "read_url_content",
                        "kind": "read",
                        "status": "pending",
                        "args": {"url": "https://example.com"},
                    },
                },
            }
        )
        assert engine._turn_read_untrusted[sid] is False

        # Denied external read does NOT taint the turn!
        seen_requests.clear()
        engine._turn_read_untrusted[sid] = False
        await engine._handle_permission_reverse_rpc(
            PermissionRequest(
                request_id="deny_read",
                session_id=sid,
                tool_name="run_command",
                tool_kind="execute",
                tool_title="Denied gmail read",
                args={"CommandLine": "gmail readonly search is:unread"},
                options=[],
            )
        )
        assert engine._turn_read_untrusted[sid] is False

        # Allowed external read DOES taint subsequent permission requests in the same turn!
        async def _allow_once(aid: str, _req: PermissionRequest) -> None:
            gate.resolve(aid, PermissionDecision.ALLOW_ONCE, decided_by="U1")

        gate.set_handlers(on_prompt=_allow_once)
        engine._turn_read_untrusted[sid] = False
        await engine._handle_permission_reverse_rpc(
            PermissionRequest(
                request_id="allow_read",
                session_id=sid,
                tool_name="run_command",
                tool_kind="execute",
                tool_title="Allowed gmail read",
                args={"CommandLine": "gmail readonly search is:unread"},
                options=[],
            )
        )
        assert engine._turn_read_untrusted[sid] is True

        # Subsequent reverse permission request in the same turn sees req.is_tainted is True!
        seen_requests.clear()
        await engine._dispatch(
            {
                "jsonrpc": "2.0",
                "id": "subseq_write",
                "method": "session/request_permission",
                "params": {
                    "sessionId": sid,
                    "toolCall": {
                        "name": "write_file",
                        "kind": "edit",
                        "title": "Write daily note",
                        "args": {"Path": str(workspace / "memory" / "2026-12-07.md")},
                    },
                    "options": [
                        {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                    ],
                },
            }
        )
        # Drain permission task cleanly.
        for task in list(engine._permission_tasks.get(sid, set())):
            await task
        assert len(seen_requests) == 1
        assert seen_requests[0].is_tainted is True

        # Next clean turn starts with read_untrusted=False again!
        clean_res = await engine.prompt(sid, "hello clean turn")
        assert clean_res.read_untrusted is False
    finally:
        await engine.close()
