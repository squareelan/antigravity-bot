"""Unit tests for CLI init, macOS Keychain secrets CLI, dev chat REPL, and daemon lock."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from agy_bot.cli import build_parser, handle_secrets_command, run_chat_repl, run_daemon, run_init
from agy_bot.lock import SingleInstanceLock
from agy_bot.secrets import InMemorySecretStore, SecretKey

FAKE_ACP_SCRIPT = Path(__file__).resolve().parent / "fakes" / "fake_acp.py"


async def test_cli_init_is_idempotent(tmp_path: Path) -> None:
    created = await run_init(tmp_path)
    assert any(p.name == "config.yaml" for p in created)
    assert any(p.name == "SOUL.md" for p in created)

    # Custom edit must survive re-running init.
    soul = tmp_path / "workspace" / "SOUL.md"
    soul.write_text("# Custom Soul\n", encoding="utf-8")
    created_again = await run_init(tmp_path)
    assert created_again == []
    assert soul.read_text(encoding="utf-8") == "# Custom Soul\n"


def test_cli_secrets_set_status_delete_never_echoes_values() -> None:
    parser = build_parser()
    store = InMemorySecretStore()
    output: list[str] = []

    args_set = parser.parse_args(["secrets", "set", "slack_bot_token"])
    rc = handle_secrets_command(
        args_set,
        store=store,
        prompt_secret=lambda _p: "xoxb-super-secret-value",
        out=output.append,
    )
    assert rc == 0
    assert store.get(SecretKey.SLACK_BOT_TOKEN) == "xoxb-super-secret-value"

    args_status = parser.parse_args(["secrets", "status"])
    rc = handle_secrets_command(args_status, store=store, out=output.append)
    assert rc == 0
    assert "slack_bot_token: SET" in output
    assert "slack_app_token: MISSING" in output

    args_del = parser.parse_args(["secrets", "delete", "slack_bot_token"])
    rc = handle_secrets_command(args_del, store=store, out=output.append)
    assert rc == 0
    assert store.get(SecretKey.SLACK_BOT_TOKEN) is None

    # Verify the actual secret string was NEVER printed anywhere.
    combined = "\n".join(output)
    assert "xoxb-super-secret-value" not in combined


async def test_cli_chat_repl_multi_turn_and_interactive_approval(tmp_path: Path) -> None:
    await run_init(tmp_path)
    scripted_inputs = iter(["!remember test note", "hello", "PERM_SHELL", "y", "/quit"])
    outputs: list[str] = []

    def fake_input(prompt: str) -> str:
        try:
            return next(scripted_inputs)
        except StopIteration as exc:
            raise EOFError from exc

    rc = await run_chat_repl(
        tmp_path,
        input_fn=fake_input,
        output_fn=outputs.append,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
    )
    assert rc == 0
    joined = "\n".join(outputs)
    assert "Saved to `memory/" in joined
    assert "[Approval required] tool=run_command" in joined


async def test_cli_chat_repl_wires_assistant_and_prints_inline_footer(tmp_path: Path) -> None:
    await run_init(tmp_path)
    action_turn = (
        'Noted!\n<ollie_actions>[{"op":"priority_add","rank":"P0",'
        '"title":"CLI Priority"}]</ollie_actions>'
    )
    scripted_inputs = iter(["!priorities", action_turn, "!priorities", "/quit"])
    outputs: list[str] = []

    def fake_input(_prompt: str) -> str:
        try:
            return next(scripted_inputs)
        except StopIteration as exc:
            raise EOFError from exc

    rc = await run_chat_repl(
        tmp_path,
        input_fn=fake_input,
        output_fn=outputs.append,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
    )
    assert rc == 0
    joined = "\n".join(outputs)
    assert "_Saved:" in joined
    assert "CLI Priority" in joined


async def test_cli_run_enforces_single_instance_lock(tmp_path: Path) -> None:
    await run_init(tmp_path)
    store = InMemorySecretStore({SecretKey.SLACK_BOT_TOKEN: "xoxb-lock-test"})

    # Hold lock externally -> run_daemon must exit non-zero cleanly.
    lock = SingleInstanceLock(tmp_path / "data" / "bot.lock")
    with lock:
        rc_blocked = await run_daemon(tmp_path, store=store, start_gateways=False)
        assert rc_blocked == 1

    # Once released, run_daemon acquires lock and exits cleanly on stop_event.
    stop = asyncio.Event()
    stop.set()
    rc_ok = await run_daemon(tmp_path, store=store, stop_event=stop, start_gateways=False)
    assert rc_ok == 0
