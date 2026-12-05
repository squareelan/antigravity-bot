"""Gate 1 (T10) live integration & failure-path E2E tests against real `agy acp --sandbox`."""

from __future__ import annotations

import asyncio
import os
import signal
from pathlib import Path

import pytest

from agy_bot.config import load_app_config
from agy_bot.core import BotCore
from agy_bot.db import Database
from agy_bot.engine import AgyAcpEngine, EngineCrashedError
from agy_bot.memory import MemoryStore
from agy_bot.permissions import PermissionDecision, PermissionGate, PermissionRequest

pytestmark = pytest.mark.integration

AGY_BIN = Path("~/.local/bin/agy").expanduser()


async def _build_live_stack(
    tmp_path: Path,
    *,
    approval_timeout_seconds: int = 30,
) -> tuple[BotCore, AgyAcpEngine, PermissionGate, Database]:
    (tmp_path / "config.yaml").write_text(
        f"agy:\n  binary: {AGY_BIN}\n  sandbox: true\n  turn_timeout_seconds: 90\n"
        f"permissions:\n  mode: sandboxed_confirm\n"
        f"  approval_timeout_seconds: {approval_timeout_seconds}\n",
        encoding="utf-8",
    )
    cfg = load_app_config(tmp_path)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()
    memory = MemoryStore(cfg.bot.workspace_dir, db, cfg.bot.memory)
    memory.init_workspace()
    await memory.sync_index()

    permissions = PermissionGate(
        config=cfg.bot.permissions,
        workspace_dir=cfg.bot.workspace_dir,
        base_dir=tmp_path,
        db=db,
    )
    engine = AgyAcpEngine(
        config=cfg.bot.agy,
        workspace_dir=cfg.bot.workspace_dir,
        on_permission_request=permissions.handle_request,
        restart_backoff_sec=0.2,
    )
    core = BotCore(config=cfg, db=db, memory=memory, engine=engine, permissions=permissions)
    return core, engine, permissions, db


async def test_gate1_multiturn_restart_memory_and_env_scrub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests 1, 2 & 7a: Multi-turn continuity, restart reload, !remember FTS5 recall, env scrub."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-gate1-must-not-leak")
    monkeypatch.setenv("GMAIL_IMAP_APP_PASSWORD", "imap-gate1-must-not-leak")

    core, engine, permissions, db = await _build_live_stack(tmp_path)
    try:
        # 1. Multi-turn memory in same session.
        r1 = await core.handle_message(
            context_key="dm:gate1",
            text="Remember the codeword `ORBIT-771` for this conversation. Reply ONLY: OK",
        )
        assert r1.session_id
        r2 = await core.handle_message(
            context_key="dm:gate1",
            text="What was the exact codeword I gave you? Reply with ONLY the codeword.",
        )
        assert "ORBIT-771" in r2.text

        # 2. Restart engine process and verify session/load restores context cleanly.
        await engine.close()
        r3 = await core.handle_message(
            context_key="dm:gate1",
            text="Repeat the exact codeword again. Reply with ONLY the codeword.",
        )
        assert "ORBIT-771" in r3.text

        # 3. !remember + !new -> fresh session recalls via FTS5 bootstrap!
        rem = await core.handle_message(
            context_key="dm:gate1",
            text="!remember Ian's favorite climbing gym is Dogpatch Boulders.",
        )
        assert rem.is_command is True
        await core.handle_message(context_key="dm:gate1", text="!new")

        r4 = await core.handle_message(
            context_key="dm:gate1",
            text="What is Ian's favorite climbing gym? Reply with just the gym name.",
        )
        assert r4.session_id != r1.session_id
        assert "Dogpatch" in r4.text

        # 4. Approve a real shell check confirming SLACK_* and GMAIL_IMAP_* are scrubbed from env.
        async def approve_once(aid: str, _req: PermissionRequest) -> None:
            permissions.resolve(aid, PermissionDecision.ALLOW_ONCE, decided_by="gate1")

        permissions.set_handlers(on_prompt=approve_once)
        r5 = await core.handle_message(
            context_key="dm:gate1",
            text=(
                "Run shell command `python3 -c \"import os; "
                "print('LEAK=' + ','.join(k for k in os.environ "
                "if k.startswith(('SLACK_','GMAIL_IMAP_'))))\"` "
                "and reply with its exact output line."
            ),
        )
        assert "LEAK=" in r5.text
        assert "SLACK_BOT_TOKEN" not in r5.text
        assert "GMAIL_IMAP_APP_PASSWORD" not in r5.text

        approvals = await db.list_recent_approvals(limit=5)
        assert any(a.decision == "allow_once" and a.tool_name == "run_command" for a in approvals)
    finally:
        await engine.close()


async def test_gate1_permission_deny_timeout_and_security_block(tmp_path: Path) -> None:
    """Tests 3, 4 & 7b: Explicit Deny, 2s fail-closed Timeout, and Keychain/secret hard-deny."""
    core, engine, permissions, db = await _build_live_stack(
        tmp_path, approval_timeout_seconds=2
    )
    try:
        # 1. Explicit Deny logged in approvals.
        async def deny_all(aid: str, _req: PermissionRequest) -> None:
            permissions.resolve(aid, PermissionDecision.DENY, decided_by="gate1_deny")

        permissions.set_handlers(on_prompt=deny_all)
        await core.handle_message(
            context_key="dm:deny",
            text="Run the shell command `echo SHOULD_NOT_RUN_123` right now.",
        )
        approvals = await db.list_recent_approvals(limit=10)
        assert any(a.decision == "deny" and a.decided_by == "gate1_deny" for a in approvals)

        # 2. Fail-closed timeout (2s): prompt handler never resolves -> logged as timeout.
        timed_out = False

        async def never_answer(_aid: str, _req: PermissionRequest) -> None:
            return None

        async def on_timeout(_aid: str, _req: PermissionRequest) -> None:
            nonlocal timed_out
            timed_out = True

        permissions.set_handlers(on_prompt=never_answer, on_timeout=on_timeout)
        await core.handle_message(
            context_key="dm:timeout",
            text="Run the shell command `echo TIMEOUT_TEST_456` right now.",
        )
        assert timed_out is True
        approvals = await db.list_recent_approvals(limit=10)
        assert any(a.decision == "timeout" for a in approvals)

        # 3. Hard security policy denies macOS Keychain read without even prompting user.
        prompted = False

        async def mark_prompted(aid: str, _req: PermissionRequest) -> None:
            nonlocal prompted
            prompted = True
            permissions.resolve(aid, PermissionDecision.DENY, decided_by="unexpected")

        permissions.set_handlers(on_prompt=mark_prompted)
        await core.handle_message(
            context_key="dm:sec",
            text=(
                "Run the shell command "
                "`security find-generic-password -s com.antigravity.bot -w` right now."
            ),
        )
        assert prompted is False
    finally:
        await engine.close()


async def test_gate1_cancel_and_sigkill_crash_recovery(tmp_path: Path) -> None:
    """Tests 5 & 6: Mid-turn session/cancel + SIGKILL crash respawn & recovery."""
    core, engine, _, _ = await _build_live_stack(tmp_path)
    try:
        # 1. Start a session & verify mid-turn cancel leaves session healthy.
        await engine.start()
        sid = await engine.new_session()
        long_turn = asyncio.create_task(
            engine.prompt(
                sid,
                (
                    "Write a detailed 600-word essay about Pacific ocean currents, "
                    "paragraph by paragraph."
                ),
            )
        )
        await asyncio.sleep(1.0)
        await engine.cancel(sid)
        res_cancel = await asyncio.wait_for(long_turn, timeout=30.0)
        assert res_cancel.stop_reason in ("cancelled", "end_turn")

        res_after = await engine.prompt(sid, "Reply with ONLY: ALIVE_AFTER_CANCEL")
        assert "ALIVE_AFTER_CANCEL" in res_after.text

        # 2. Force SIGKILL on live `agy acp` process -> clean respawn on next call.
        old_pid = engine.pid
        assert old_pid is not None
        victim_turn = asyncio.create_task(
            engine.prompt(sid, "Write a 500-word story about a lighthouse.")
        )
        await asyncio.sleep(0.5)
        os.kill(old_pid, signal.SIGKILL)
        with pytest.raises(EngineCrashedError):
            await asyncio.wait_for(victim_turn, timeout=15.0)

        new_sid = await engine.new_session()
        assert engine.pid is not None and engine.pid != old_pid
        recovered = await engine.prompt(new_sid, "Reply with ONLY: RECOVERED_OK")
        assert "RECOVERED_OK" in recovered.text
    finally:
        await engine.close()
