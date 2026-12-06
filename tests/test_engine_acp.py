"""Unit tests for AgyAcpEngine transport, streaming, reverse-RPC, queueing, cancel & crash."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

import pytest

from agy_bot.config import AgyConfig
from agy_bot.engine import (
    AcpUpdate,
    AgyAcpEngine,
    EngineCrashedError,
    SessionLoadError,
    TurnTimeoutError,
)
from agy_bot.permissions import PermissionDecision, PermissionOutcome, PermissionRequest

FAKE_ACP_SCRIPT = Path(__file__).resolve().parent / "fakes" / "fake_acp.py"


def _make_engine(
    tmp_path: Path,
    *,
    on_perm=None,
    turn_timeout_seconds: int = 10,
    model: str = "",
    thought_level: str = "",
) -> AgyAcpEngine:
    return AgyAcpEngine(
        config=AgyConfig(
            turn_timeout_seconds=turn_timeout_seconds,
            model=model,
            thought_level=thought_level,  # type: ignore[arg-type]
        ),
        workspace_dir=tmp_path / "workspace",
        on_permission_request=on_perm,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        restart_backoff_sec=0.05,
    )


async def test_session_config_options_applied_when_configured(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path, model="gemini-4-neon", thought_level="low")
    try:
        sid = await engine.new_session()
        res = await engine.prompt(sid, "CONFIG_CHECK")
        assert res.text == "CONFIG=model=gemini-4-neon,thought_level=low"
    finally:
        await engine.close()


async def test_env_scrubbing_streaming_and_large_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-never-leak")
    monkeypatch.setenv("GMAIL_IMAP_APP_PASSWORD", "imap-never-leak")

    engine = _make_engine(tmp_path)
    try:
        await engine.start()
        assert engine.supports_load_session is True
        sid = await engine.new_session()

        # 1. Child process must not inherit SLACK_* or GMAIL_IMAP_* env vars.
        env_res = await engine.prompt(sid, "ENV_CHECK")
        assert env_res.text == "LEAKED="

        # 2. >100 KiB JSON-RPC line must parse without LimitOverrunError.
        big_res = await engine.prompt(sid, "LARGE_FRAME")
        assert len(big_res.text) == 120_000

        # 3. Streaming chunks + usage_update delivered cleanly.
        seen_updates: list[AcpUpdate] = []

        async def on_upd(upd: AcpUpdate) -> None:
            seen_updates.append(upd)

        res = await engine.prompt(sid, "hello world", on_update=on_upd)
        assert res.text == "Echo: hello world"
        assert res.context_used == 1000
        assert res.context_size == 100000
        assert any(u.kind == "agent_message_chunk" for u in seen_updates)
    finally:
        await engine.close()


async def test_nonblocking_reverse_permission_rpc_with_concurrent_session(tmp_path: Path) -> None:
    perm_entered = asyncio.Event()
    release_perm = asyncio.Event()

    async def slow_perm(req: PermissionRequest) -> PermissionOutcome:
        assert isinstance(req.request_id, str)
        perm_entered.set()
        await release_perm.wait()
        return PermissionOutcome(
            decision=PermissionDecision.ALLOW_ONCE,
            option_id="allow",
            decided_by="U123",
            reason="approved",
        )

    engine = _make_engine(tmp_path, on_perm=slow_perm)
    try:
        await engine.start()
        s1 = await engine.new_session()
        s2 = await engine.new_session()

        # Start s1 turn that blocks waiting on user permission.
        t1 = asyncio.create_task(engine.prompt(s1, "PERM_SHELL"))
        await asyncio.wait_for(perm_entered.wait(), timeout=3.0)

        # While s1 awaits permission, s2 must complete immediately (reader loop is non-blocking).
        r2 = await asyncio.wait_for(engine.prompt(s2, "still alive"), timeout=3.0)
        assert r2.text == "Echo: still alive"

        release_perm.set()
        r1 = await asyncio.wait_for(t1, timeout=3.0)
        assert r1.text == "PERM_RESULT=allow"
    finally:
        await engine.close()


async def test_same_session_queueing_cancel_idle_timeout_and_crash_recovery(
    tmp_path: Path,
) -> None:
    engine = _make_engine(tmp_path)
    try:
        await engine.start()
        sid = await engine.new_session()

        # 1. Concurrent prompts on same session serialize cleanly without interleaving.
        r_a, r_b = await asyncio.gather(
            engine.prompt(sid, "SLOW:0.15"),
            engine.prompt(sid, "second"),
        )
        assert r_a.text == "working...done"
        assert r_b.text == "Echo: second"

        # 2. Mid-turn cancel aborts cleanly and session stays healthy for next turn.
        slow_task = asyncio.create_task(engine.prompt(sid, "SLOW:5.0"))
        await asyncio.sleep(0.1)
        await engine.cancel(sid)
        cancelled_res = await asyncio.wait_for(slow_task, timeout=3.0)
        assert cancelled_res.stop_reason == "cancelled"

        after_cancel = await engine.prompt(sid, "healthy")
        assert after_cancel.text == "Echo: healthy"

        # 3. Idle timeout triggers cancellation and raises TurnTimeoutError.
        with pytest.raises(TurnTimeoutError):
            await engine.prompt(sid, "HANG_FOREVER", timeout_seconds=0.25)

        # 4. Forced child crash (SIGKILL) fails in-flight turn and respawns cleanly on next call.
        old_pid = engine.pid
        assert old_pid is not None
        crash_task = asyncio.create_task(engine.prompt(sid, "SLOW:5.0"))
        await asyncio.sleep(0.05)
        os.kill(old_pid, signal.SIGKILL)
        with pytest.raises(EngineCrashedError):
            await crash_task

        # Next session/new respawns cleanly with a new PID.
        new_sid = await engine.new_session()
        assert engine.pid is not None and engine.pid != old_pid
        res = await engine.prompt(new_sid, "recovered")
        assert res.text == "Echo: recovered"

        # Loading unknown session raises SessionLoadError cleanly.
        with pytest.raises(SessionLoadError):
            await engine.load_session("does-not-exist")
    finally:
        await engine.close()
