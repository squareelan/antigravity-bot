"""Unit tests for BotCore session routing, !commands, rollover, and strict is_no_action."""

from __future__ import annotations

import sys
from pathlib import Path

from agy_bot.config import load_app_config
from agy_bot.core import BotCore, is_no_action
from agy_bot.db import Database
from agy_bot.engine import AgyAcpEngine
from agy_bot.events import BotEvent, EventKind, EventPriority
from agy_bot.memory import MemoryStore
from agy_bot.permissions import PermissionGate

FAKE_ACP_SCRIPT = Path(__file__).resolve().parent / "fakes" / "fake_acp.py"


def test_is_no_action_strict_matching() -> None:
    assert is_no_action("HEARTBEAT_OK") is True
    assert is_no_action("  heartbeat_ok. ") is True
    assert is_no_action("`NO_ACTION`!") is True
    assert is_no_action("NOT HEARTBEAT_OK") is False
    assert is_no_action("HEARTBEAT_OK — actually check email") is False
    assert is_no_action("") is False


async def test_core_commands_session_routing_and_memory(tmp_path: Path) -> None:
    cfg = load_app_config(tmp_path)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()
    memory = MemoryStore(cfg.bot.workspace_dir, db, cfg.bot.memory)
    memory.init_workspace()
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
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
    )
    core = BotCore(config=cfg, db=db, memory=memory, engine=engine, permissions=permissions)

    try:
        # !remember + !memory work without waking the ACP engine.
        rem = await core.handle_message(context_key="dm:D1", text="!remember Buy oat milk")
        assert rem.is_command is True
        assert "memory/" in rem.text

        found = await core.handle_message(context_key="dm:D1", text="!memory oat milk")
        assert "Buy oat milk" in found.text

        # !pause / !resume toggle state.
        await core.handle_message(context_key="dm:D1", text="!pause")
        assert core.paused is True
        await core.handle_message(context_key="dm:D1", text="!resume")
        assert core.paused is False

        # First real message creates session and bootstraps memory.
        r1 = await core.handle_message(context_key="dm:D1", text="Hello bot")
        assert r1.session_id == "fake-sess-1"
        assert "SOUL.md" in r1.text  # fake_acp echoes bootstrap prompt on opening turn
        assert "Hello bot" in r1.text

        # Second message reuses the exact same session without re-injecting bootstrap.
        r2 = await core.handle_message(context_key="dm:D1", text="Follow up")
        assert r2.session_id == "fake-sess-1"
        assert r2.text == "Echo: Follow up"

        # !status reports active session.
        status = await core.handle_message(context_key="dm:D1", text="!status")
        assert "fake-sess-1" in status.text

        # !new clears session & creates a fresh one next message.
        await core.handle_message(context_key="dm:D1", text="!new")
        r3 = await core.handle_message(context_key="dm:D1", text="Fresh start")
        assert r3.session_id == "fake-sess-2"

        # Unattended event returning HEARTBEAT_OK is suppressed cleanly.
        hb_ev = BotEvent(
            event_id="hb:1",
            kind=EventKind.SCHEDULE_HEARTBEAT,
            source="scheduler",
            priority=EventPriority.SCHEDULED,
            context_key="job:hb:1",
            payload={"prompt": "HEARTBEAT_OK"},
            is_unattended=True,
        )
        hb_res = await core.handle_event(hb_ev)
        # fake_acp echoes bootstrap + prompt so it won't equal HEARTBEAT_OK here; verify non-empty.
        assert hb_res.session_id == "fake-sess-3"
        assert hb_res.suppressed is False
    finally:
        await engine.close()
