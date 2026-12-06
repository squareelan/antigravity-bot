"""Automated live Slack E2E preflight, App Home publish & ACP latency benchmark.

Run from the repository root:
    .venv/bin/python scripts/verify_slack_e2e.py
    .venv/bin/python scripts/verify_slack_e2e.py --skip-acp   # Slack API checks only
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sqlite3
import sys
import time
from pathlib import Path

from slack_sdk.web.async_client import AsyncWebClient

from agy_bot.config import load_app_config
from agy_bot.db import Database
from agy_bot.engine import AcpUpdate, AgyAcpEngine
from agy_bot.events import GatewayHealth
from agy_bot.permissions import PermissionRequest
from agy_bot.secrets import KeychainSecretStore, SecretKey
from agy_bot.slack_home import build_owner_home_view

_SECRET_LEAK_RE = re.compile(r"(xoxb-[0-9A-Za-z-]+|xapp-[0-9A-Za-z-]+)")


def _ok(label: str, detail: str) -> None:
    print(f"[PASS] {label}: {detail}")


def _fail(label: str, detail: str) -> None:
    print(f"[FAIL] {label}: {detail}")


async def run_verification(base_dir: Path, *, skip_acp: bool = False) -> int:
    failures = 0
    cfg = load_app_config(base_dir, require_slack_allowlist=True)
    _ok(
        "Config",
        f"allowed_user_ids={cfg.bot.slack.allowed_user_ids}, "
        f"stream_interval={cfg.bot.slack.stream_update_interval_sec}s, "
        f"model={cfg.bot.agy.model or '(default)'}, "
        f"thought_level={cfg.bot.agy.thought_level or '(default)'}",
    )

    store = KeychainSecretStore()
    bot_token = store.get(SecretKey.SLACK_BOT_TOKEN)
    app_token = store.get(SecretKey.SLACK_APP_TOKEN)
    if not bot_token or not app_token:
        _fail("Keychain Secrets", "slack_bot_token and/or slack_app_token MISSING")
        return 1
    _ok("Keychain Secrets", "slack_bot_token=SET, slack_app_token=SET")

    bot_client = AsyncWebClient(token=bot_token)
    try:
        auth = await bot_client.auth_test()
        _ok(
            "Slack auth.test",
            f"bot={auth['user']} ({auth['user_id']}) in team={auth['team']} ({auth['team_id']})",
        )
    except Exception as exc:
        _fail("Slack auth.test", str(exc))
        failures += 1

    try:
        conn = await bot_client.apps_connections_open(app_token=app_token)
        has_wss = str(conn.get("url", "")).startswith("wss://")
        if conn.get("ok") and has_wss:
            _ok("Socket Mode Handshake", "apps.connections.open returned wss:// URL")
        else:
            _fail("Socket Mode Handshake", f"unexpected response: ok={conn.get('ok')}")
            failures += 1
    except Exception as exc:
        _fail("Socket Mode Handshake", str(exc))
        failures += 1

    owner_id = cfg.bot.slack.allowed_user_ids[0]
    try:
        dm = await bot_client.conversations_open(users=owner_id)
        dm_channel = str((dm.get("channel") or {}).get("id", ""))
        _ok("Proactive DM Channel", f"owner={owner_id} -> channel={dm_channel}")
    except Exception as exc:
        _fail("Proactive DM Channel", str(exc))
        failures += 1

    db_path = cfg.bot.data_dir / "bot.db"
    db = Database(db_path)
    await db.initialize()
    try:
        conn_sql = sqlite3.connect(db_path)
        mode = conn_sql.execute("PRAGMA journal_mode;").fetchone()[0]
        events_cnt = conn_sql.execute("SELECT COUNT(*) FROM events;").fetchone()[0]
        runs_cnt = conn_sql.execute("SELECT COUNT(*) FROM job_runs;").fetchone()[0]
        appr_cnt = conn_sql.execute("SELECT COUNT(*) FROM approvals;").fetchone()[0]
        conn_sql.close()
        _ok(
            "SQLite Health",
            f"journal_mode={mode}, events={events_cnt}, job_runs={runs_cnt}, approvals={appr_cnt}",
        )
    except Exception as exc:
        _fail("SQLite Health", str(exc))
        failures += 1

    try:
        recent_runs = await db.list_recent_job_runs(limit=5)
        recent_approvals = await db.list_recent_approvals(limit=5)
        view = build_owner_home_view(
            paused=False,
            gateways=[
                GatewayHealth(name="slack", connected=True, detail="Connected (Socket Mode)"),
                GatewayHealth(name="scheduler", connected=True, detail="Active"),
            ],
            recent_runs=recent_runs,
            recent_approvals=recent_approvals,
            has_heartbeat_trigger=True,
            sites=[],
            can_add_site=True,
        )
        await bot_client.views_publish(user_id=owner_id, view=view)
        _ok("App Home Publish", f"views.publish succeeded for {owner_id}")
    except Exception as exc:
        _fail("App Home Publish", str(exc))
        failures += 1

    log_path = cfg.bot.data_dir / "logs" / "bot.log"
    if log_path.exists():
        content = log_path.read_text(encoding="utf-8", errors="replace")
        if _SECRET_LEAK_RE.search(content):
            _fail("Log Secret Hygiene", f"Found Slack token pattern in {log_path}")
            failures += 1
        else:
            _ok("Log Secret Hygiene", f"Zero xoxb-/xapp- leaks in {log_path}")
    else:
        _ok("Log Secret Hygiene", f"No log file yet at {log_path}")

    if not skip_acp:
        async def deny_all(req: PermissionRequest) -> str:
            return req.reject_option_id()

        engine = AgyAcpEngine(
            config=cfg.bot.agy,
            workspace_dir=cfg.bot.workspace_dir,
            on_permission_request=deny_all,
        )
        try:
            t0 = time.monotonic()
            await engine.start()
            t_start_ms = int((time.monotonic() - t0) * 1000)

            t1 = time.monotonic()
            sid = await engine.new_session()
            t_sess_ms = int((time.monotonic() - t1) * 1000)

            first_chunk_ms: list[int] = []
            t2 = time.monotonic()

            async def on_upd(upd: AcpUpdate) -> None:
                if upd.kind == "agent_message_chunk" and upd.text and not first_chunk_ms:
                    first_chunk_ms.append(int((time.monotonic() - t2) * 1000))

            res = await engine.prompt(
                sid,
                "Reply with strictly the single word: pong",
                on_update=on_upd,
            )
            t_total_ms = int((time.monotonic() - t2) * 1000)
            fc = first_chunk_ms[0] if first_chunk_ms else t_total_ms
            _ok(
                "ACP Live Latency",
                f"reply={res.text.strip()!r} | start={t_start_ms}ms, "
                f"session_new={t_sess_ms}ms, first_chunk={fc}ms, total={t_total_ms}ms",
            )
        except Exception as exc:
            _fail("ACP Live Latency", str(exc))
            failures += 1
        finally:
            await engine.close()

    print(f"\nSummary: {'ALL CHECKS PASSED' if failures == 0 else f'{failures} CHECK(S) FAILED'}")
    return 0 if failures == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Live Slack E2E preflight & latency check")
    parser.add_argument("--dir", type=Path, default=Path.cwd(), help="Repository root directory")
    parser.add_argument("--skip-acp", action="store_true", help="Skip live ACP latency benchmark")
    args = parser.parse_args()
    return asyncio.run(run_verification(args.dir, skip_acp=args.skip_acp))


if __name__ == "__main__":
    sys.exit(main())
