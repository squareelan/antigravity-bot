"""Unit tests for PermissionGate policy evaluation, security guards, and approval broker."""

from __future__ import annotations

import asyncio
from pathlib import Path

from agy_bot.config import PermissionsConfig
from agy_bot.db import Database
from agy_bot.permissions import (
    PermissionDecision,
    PermissionGate,
    PermissionOption,
    PermissionRequest,
    PolicyAction,
)

DEFAULT_OPTIONS = [
    PermissionOption(option_id="allow", name="Allow", kind="allow_once"),
    PermissionOption(option_id="deny", name="Deny", kind="reject_once"),
]


async def _make_gate(
    tmp_path: Path,
    *,
    mode: str = "sandboxed_confirm",
    timeout: int = 300,
) -> tuple[PermissionGate, Database, Path]:
    db = Database(tmp_path / "data" / "bot.db")
    await db.initialize()
    workspace = tmp_path / "workspace"
    (workspace / "memory").mkdir(parents=True, exist_ok=True)
    cfg = PermissionsConfig(mode=mode, approval_timeout_seconds=timeout)
    gate = PermissionGate(config=cfg, workspace_dir=workspace, base_dir=tmp_path, db=db)
    return gate, db, workspace


async def test_allowlist_reads_and_unknown_tool_default_ask(tmp_path: Path) -> None:
    gate, _, workspace = await _make_gate(tmp_path)

    read_req = PermissionRequest(
        request_id="1",
        session_id="s1",
        tool_name="read_file",
        tool_kind="read",
        tool_title="Read USER.md",
        args={"Path": str(workspace / "USER.md")},
        options=DEFAULT_OPTIONS,
    )
    action, _ = gate.evaluate_policy(read_req)
    assert action == PolicyAction.ALLOW

    unknown_req = PermissionRequest(
        request_id="2",
        session_id="s1",
        tool_name="mystery_tool",
        tool_kind="other",
        tool_title="Mystery",
        options=DEFAULT_OPTIONS,
    )
    action, reason = gate.evaluate_policy(unknown_req)
    assert action == PolicyAction.ASK
    assert reason == "default_ask"


async def test_secret_files_and_keychain_cli_always_denied(tmp_path: Path) -> None:
    gate, _, _ = await _make_gate(tmp_path, mode="autonomous")

    for secret_path in (
        str(tmp_path / ".env"),
        str(tmp_path / "data" / "bot.db"),
        str(tmp_path / "data" / "bot.lock"),
        "~/.ssh/id_ed25519",
    ):
        req = PermissionRequest(
            request_id="1",
            session_id="s1",
            tool_name="read_file",
            tool_kind="read",
            tool_title="Read secret",
            args={"Path": secret_path},
            options=DEFAULT_OPTIONS,
        )
        action, _ = gate.evaluate_policy(req)
        assert action == PolicyAction.DENY, f"Expected DENY for {secret_path}"

    keychain_cmd = PermissionRequest(
        request_id="2",
        session_id="s1",
        tool_name="run_command",
        tool_kind="execute",
        tool_title="Keychain read",
        args={"CommandLine": "security find-generic-password -s com.antigravity.bot -w"},
        options=DEFAULT_OPTIONS,
    )
    action, _ = gate.evaluate_policy(keychain_cmd)
    assert action == PolicyAction.DENY


async def test_workspace_memory_only_auto_write_and_symlink_escape_blocked(tmp_path: Path) -> None:
    gate, _, workspace = await _make_gate(tmp_path)

    # Inside workspace/memory/ -> AUTO ALLOW
    daily = PermissionRequest(
        request_id="1",
        session_id="s1",
        tool_name="write_file",
        tool_kind="edit",
        tool_title="Daily note",
        args={"Path": str(workspace / "memory" / "2026-12-04.md")},
        options=DEFAULT_OPTIONS,
    )
    assert gate.evaluate_policy(daily)[0] == PolicyAction.ALLOW

    # SOUL.md -> ASK (never auto-written)
    soul = PermissionRequest(
        request_id="2",
        session_id="s1",
        tool_name="edit_file",
        tool_kind="edit",
        tool_title="Edit SOUL.md",
        args={"Path": str(workspace / "SOUL.md")},
        options=DEFAULT_OPTIONS,
    )
    assert gate.evaluate_policy(soul)[0] == PolicyAction.ASK

    # Traversal via ../ out of workspace/memory/ -> ASK
    traversal = PermissionRequest(
        request_id="3",
        session_id="s1",
        tool_name="write_file",
        tool_kind="edit",
        tool_title="Escape",
        args={"Path": str(workspace / "memory" / ".." / "HEARTBEAT.md")},
        options=DEFAULT_OPTIONS,
    )
    assert gate.evaluate_policy(traversal)[0] == PolicyAction.ASK

    # Symlink inside workspace/memory pointing outside -> ASK (not auto-allowed)
    outside = tmp_path / "outside.txt"
    outside.write_text("hi", encoding="utf-8")
    link = workspace / "memory" / "escape_link.md"
    link.symlink_to(outside)
    symlink_req = PermissionRequest(
        request_id="4",
        session_id="s1",
        tool_name="write_file",
        tool_kind="edit",
        tool_title="Symlink write",
        args={"Path": str(link)},
        options=DEFAULT_OPTIONS,
    )
    assert gate.evaluate_policy(symlink_req)[0] == PolicyAction.ASK


async def test_unattended_guard_blocks_email_send_and_allows_readonly_and_draft(
    tmp_path: Path,
) -> None:
    gate, _, workspace = await _make_gate(tmp_path)

    send_req = PermissionRequest(
        request_id="1",
        session_id="s_email",
        tool_name="run_command",
        tool_kind="execute",
        tool_title="Send email",
        args={"CommandLine": 'gmail mutate send --to "evil@example.com" --subject hi --body x'},
        options=DEFAULT_OPTIONS,
        is_unattended=True,
    )
    assert gate.evaluate_policy(send_req)[0] == PolicyAction.DENY

    chained_req = PermissionRequest(
        request_id="2",
        session_id="s_email",
        tool_name="run_command",
        tool_kind="execute",
        tool_title="Chained",
        args={"CommandLine": "gmail readonly search is:unread && rm -rf /tmp/x"},
        options=DEFAULT_OPTIONS,
        is_unattended=True,
    )
    assert gate.evaluate_policy(chained_req)[0] == PolicyAction.DENY

    acct_readonly_req = PermissionRequest(
        request_id="2b",
        session_id="s_email",
        tool_name="run_command",
        tool_kind="execute",
        tool_title="Account readonly",
        args={"CommandLine": "AGY_ACCOUNT=work gmail readonly search is:unread --max 5"},
        options=DEFAULT_OPTIONS,
        is_unattended=True,
    )
    assert gate.evaluate_policy(acct_readonly_req)[0] == PolicyAction.ALLOW

    readonly_req = PermissionRequest(
        request_id="3",
        session_id="s_email",
        tool_name="run_command",
        tool_kind="execute",
        tool_title="Read inbox",
        args={"CommandLine": 'gmail readonly search "is:unread" --max 5'},
        options=DEFAULT_OPTIONS,
        is_unattended=True,
    )
    assert gate.evaluate_policy(readonly_req)[0] == PolicyAction.ALLOW

    version_req = PermissionRequest(
        request_id="3b",
        session_id="s_email",
        tool_name="run_command",
        tool_kind="execute",
        tool_title="Plugin version",
        args={"CommandLine": "gcalendar --version"},
        options=DEFAULT_OPTIONS,
        is_unattended=True,
    )
    assert gate.evaluate_policy(version_req)[0] == PolicyAction.ALLOW

    draft_req = PermissionRequest(
        request_id="4",
        session_id="s_email",
        tool_name="run_command",
        tool_kind="execute",
        tool_title="Create draft",
        args={"CommandLine": 'gmail mutate create-draft --to "a@b.com" --subject hi --body ok'},
        options=DEFAULT_OPTIONS,
        is_unattended=True,
    )
    assert gate.evaluate_policy(draft_req)[0] == PolicyAction.ALLOW

    soul_unattended = PermissionRequest(
        request_id="5",
        session_id="s_email",
        tool_name="edit_file",
        tool_kind="edit",
        tool_title="Edit SOUL",
        args={"Path": str(workspace / "SOUL.md")},
        options=DEFAULT_OPTIONS,
        is_unattended=True,
    )
    assert gate.evaluate_policy(soul_unattended)[0] == PolicyAction.DENY


async def test_interactive_broker_session_allow_idempotency_timeout_and_audit(
    tmp_path: Path,
) -> None:
    gate, db, _ = await _make_gate(tmp_path, timeout=1)
    timed_out_ids: list[str] = []

    async def on_prompt_allow_session(approval_id: str, _req: PermissionRequest) -> None:
        ok = gate.resolve(approval_id, PermissionDecision.ALLOW_SESSION, decided_by="U123")
        assert ok is True
        # Duplicate click must be idempotent.
        assert gate.resolve(approval_id, PermissionDecision.DENY, decided_by="U123") is False

    gate.set_handlers(on_prompt=on_prompt_allow_session)

    shell_req = PermissionRequest(
        request_id="10",
        session_id="sess_a",
        tool_name="run_command",
        tool_kind="execute",
        tool_title="echo hi",
        args={"CommandLine": "echo hi"},
        options=DEFAULT_OPTIONS,
    )
    outcome1 = await gate.handle_request(shell_req)
    assert outcome1.decision == PermissionDecision.ALLOW_SESSION
    assert outcome1.option_id == "allow"

    # Second run_command in same session auto-approves without prompting.
    prompted_again = False

    async def fail_if_prompted(_aid: str, _req: PermissionRequest) -> None:
        nonlocal prompted_again
        prompted_again = True

    gate.set_handlers(on_prompt=fail_if_prompted)
    outcome2 = await gate.handle_request(shell_req)
    assert outcome2.decision == PermissionDecision.ALLOW_ONCE
    assert outcome2.decided_by == "session_allow"
    assert prompted_again is False

    # Clear session -> prompts again, and verify fail-closed timeout.
    gate.clear_session("sess_a")

    async def silent_prompt(_aid: str, _req: PermissionRequest) -> None:
        return None

    async def on_timeout(aid: str, _req: PermissionRequest) -> None:
        timed_out_ids.append(aid)

    gate.set_handlers(on_prompt=silent_prompt, on_timeout=on_timeout)
    outcome3 = await gate.handle_request(shell_req)
    assert outcome3.decision == PermissionDecision.TIMEOUT
    assert outcome3.option_id == "deny"
    assert len(timed_out_ids) == 1

    # Verify audit DB rows.
    rows = await db.list_recent_approvals(limit=10)
    assert len(rows) == 3
    assert rows[0].decision == "timeout"

    # Verify ACP param parser handles string request IDs from T02 wire trace.
    parsed = PermissionRequest.from_acp_params(
        "1",
        {
            "sessionId": "s1",
            "toolCall": {
                "name": "run_command",
                "kind": "execute",
                "title": "echo x",
                "args": {"CommandLine": "echo x"},
            },
            "options": [
                {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
            ],
        },
    )
    assert parsed.request_id == "1"
    assert parsed.command_line() == "echo x"
    assert asyncio.iscoroutinefunction(gate.handle_request)
