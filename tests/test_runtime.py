"""Unit tests for BotRuntime composition, cache hydration order, surface/taint wiring & events."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from agy_bot.config import load_app_config
from agy_bot.db import Database
from agy_bot.events import BotEvent, EventKind, EventPriority, ReplyTarget
from agy_bot.runtime import BotRuntime
from agy_bot.secrets import InMemorySecretStore, SecretKey

FAKE_ACP_SCRIPT = Path(__file__).resolve().parent / "fakes" / "fake_acp.py"
LA = ZoneInfo("America/Los_Angeles")


def _make_fake_slack_app() -> AsyncMock:
    app = AsyncMock()
    app.client = AsyncMock()
    ts_counter = [200]

    async def _post_msg(**_kwargs):
        ts_counter[0] += 1
        return {"ok": True, "ts": f"{ts_counter[0]}.0001"}

    app.client.chat_postMessage.side_effect = _post_msg
    app.client.chat_update.return_value = {"ok": True}
    app.client.conversations_open.return_value = {"channel": {"id": "D_ADMIN"}}
    app.client.auth_test.return_value = {"user_id": "U_BOT"}
    return app


def _write_basic_config(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        "slack:\n"
        "  enabled: true\n"
        "  allowed_user_ids: ['U_ADMIN']\n"
        "email:\n"
        "  enabled: false\n",
        encoding="utf-8",
    )


async def test_runtime_composition_and_cache_hydration_before_bus_start(tmp_path: Path) -> None:
    _write_basic_config(tmp_path)
    cfg = load_app_config(tmp_path)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()
    store = InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-test",
            SecretKey.SLACK_APP_TOKEN: "xapp-test",
        }
    )
    slack_app = _make_fake_slack_app()
    rt = BotRuntime.build(
        config=cfg,
        secrets=store,
        db=db,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        slack_app=slack_app,
    )

    assert rt.assistant is not None
    assert rt.consolidation is not None
    assert rt.feedback is not None
    assert rt.home is not None and rt.home.assistant is rt.assistant
    assert rt.home._feedback is rt.feedback
    assert rt.feedback._on_home_refresh == rt.home.publish_home
    assert rt.core.assistant is rt.assistant
    assert rt.router is not None
    assert rt.router._filter_override_provider == rt.assistant.get_email_filter_overrides
    assert rt.permissions._learned_allowlist_provider == rt.assistant.get_active_learned_allowlist
    assert rt.core._run_consolidation is not None

    # Verify load_caches() runs strictly BEFORE bus.start() during BotRuntime.start()!
    order: list[str] = []
    orig_load = rt.assistant.load_caches
    orig_bus_start = rt.bus.start
    orig_engine_start = rt.engine.start

    async def _rec_load() -> None:
        order.append("load_caches")
        await orig_load()

    async def _rec_bus_start(handler) -> None:
        order.append("bus_start")

    async def _rec_engine_start() -> None:
        order.append("engine_start")

    rt.assistant.load_caches = _rec_load  # type: ignore[method-assign]
    rt.bus.start = _rec_bus_start  # type: ignore[method-assign]
    rt.engine.start = _rec_engine_start  # type: ignore[method-assign]
    try:
        await rt.start()
        assert order.index("load_caches") < order.index("bus_start")
    finally:
        rt.assistant.load_caches = orig_load  # type: ignore[method-assign]
        rt.bus.start = orig_bus_start  # type: ignore[method-assign]
        rt.engine.start = orig_engine_start  # type: ignore[method-assign]


async def test_runtime_slack_message_call_sites_proactive_taint_and_consolidation_quiet(
    tmp_path: Path,
) -> None:
    _write_basic_config(tmp_path)
    cfg = load_app_config(tmp_path)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()
    store = InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-test",
            SecretKey.SLACK_APP_TOKEN: "xapp-test",
        }
    )
    slack_app = _make_fake_slack_app()
    clock = [datetime(2026, 12, 7, 18, 0, tzinfo=LA)]

    async def _digest(_now: datetime) -> str:
        # Advance clock into quiet hours mid-run when testing quiet suppression!
        if clock[0].hour == 21:
            clock[0] = datetime(2026, 12, 7, 22, 5, tzinfo=LA)
        return "From: partner@acme.com\nSubject: Deadline Friday"

    rt = BotRuntime.build(
        config=cfg,
        secrets=store,
        db=db,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        slack_app=slack_app,
        external_digest_provider=_digest,
        now_fn=lambda: clock[0],
    )
    await rt.assistant.load_caches()
    await rt.engine.start()
    try:
        # 1. Both `!` command fast-path AND streaming path forward surface/taint flags!
        cmd_ev = BotEvent(
            event_id="slack:msg:C_TEAM:1.0",
            kind=EventKind.MESSAGE_RECEIVED,
            source="slack",
            priority=EventPriority.INTERACTIVE,
            context_key="thread:C_TEAM:1.0",
            reply_target=ReplyTarget(
                channel="C_TEAM", thread_ts="1.0", extra={"message_ts": "1.0"}
            ),
            payload={
                "text": "!priorities",
                "user_id": "U_ADMIN",
                "user_role": "admin",
                "is_dm": False,
                "is_private_admin_surface": False,
                "thread_has_non_admin": True,
            },
        )
        cmd_resp = await rt.handle_event(cmd_ev)
        assert "private 1:1 DM" in cmd_resp.text

        stream_ev = BotEvent(
            event_id="slack:msg:C_TEAM:2.0",
            kind=EventKind.MESSAGE_RECEIVED,
            source="slack",
            priority=EventPriority.INTERACTIVE,
            context_key="thread:C_TEAM:2.0",
            reply_target=ReplyTarget(
                channel="C_TEAM", thread_ts="2.0", extra={"message_ts": "2.0"}
            ),
            payload={
                "text": "Summarize this thread",
                "user_id": "U_ADMIN",
                "user_role": "admin",
                "is_dm": False,
                "is_private_admin_surface": False,
                "thread_has_non_admin": True,
            },
        )
        await rt.handle_event(stream_ev)
        ch_sess = await db.get_session("thread:C_TEAM:2.0")
        assert ch_sess is not None and ch_sess.is_tainted is True

        # 2. Private DM turn creating a Tier 3 suggestion dispatches DM approval card!
        posts_before = slack_app.client.chat_postMessage.call_count
        sug_ev = BotEvent(
            event_id="slack:msg:D_ADMIN:3.0",
            kind=EventKind.MESSAGE_RECEIVED,
            source="slack",
            priority=EventPriority.INTERACTIVE,
            context_key="dm:D_ADMIN",
            reply_target=ReplyTarget(channel="D_ADMIN", thread_ts="", extra={"message_ts": "3.0"}),
            payload={
                "text": (
                    'Sure.\n<ollie_actions>[{"op":"suggest_email_filter","kind":"mute",'
                    '"pattern":"promo@shop.example"}]</ollie_actions>'
                ),
                "user_id": "U_ADMIN",
                "user_role": "admin",
                "is_dm": True,
                "is_private_admin_surface": True,
                "thread_has_non_admin": False,
            },
        )
        sug_resp = await rt.handle_event(sug_ev)
        assert len(sug_resp.created_suggestions) == 1
        new_posts = slack_app.client.chat_postMessage.call_args_list[posts_before:]
        assert any("Suggested update" in json.dumps(c.kwargs) for c in new_posts)

        # 3. Proactive email alert posts via SlackFeedbackController and binds persistent
        #    `is_tainted=True` on `thread:<ch>:<root_ts>`!
        email_ev = BotEvent(
            event_id="gmail:imap:1:500",
            kind=EventKind.EMAIL_RECEIVED,
            source="gmail",
            priority=EventPriority.REALTIME,
            context_key="email:1:500",
            payload={
                "sender": "Vendor <vendor@acme.com>",
                "sender_address": "vendor@acme.com",
                "subject": "Invoice due",
                "prompt": "Summarize invoice",
            },
            is_unattended=True,
        )
        await rt.handle_event(email_ev)
        last_post = slack_app.client.chat_postMessage.call_args
        assert any(
            b.get("type") == "actions" for b in (last_post.kwargs.get("blocks") or [])
        )
        recent_threads = await db.list_recent_thread_sessions(
            "D_ADMIN", since_iso="2020-01-01T00:00:00+00:00"
        )
        assert recent_threads
        posted_ts = recent_threads[0].thread_ts
        assert posted_ts
        thread_sess = await db.get_session(f"thread:D_ADMIN:{posted_ts}")
        assert thread_sess is not None
        assert thread_sess.is_tainted is True
        assert thread_sess.source_kind == "email_alert"

        # 4. EventKind.SCHEDULE_CONSOLIDATION suppresses DM ping when quiet hours start mid-run
        #    while persisting updates/suggestions cleanly in SQLite for App Home!
        clock[0] = datetime(2026, 12, 7, 21, 59, tzinfo=LA)
        rt.memory.append_daily_note("Important local note", note_date=date(2026, 12, 7))
        for i in range(3):
            await db.record_alert_feedback_if_new(
                alert_id=f"rt_noisy_{i}",
                source="gmail",
                sender_addr="bulk@noisy.example",
                rating="too_noisy",
            )
        posts_before_cons = slack_app.client.chat_postMessage.call_count
        run_id = await db.try_start_job_run("consolidation", "2026-12-07T18:00:00-08:00")
        cons_ev = BotEvent(
            event_id="consolidation:2026-12-07",
            kind=EventKind.SCHEDULE_CONSOLIDATION,
            source="scheduler",
            priority=EventPriority.SCHEDULED,
            context_key=f"job:consolidation:{run_id}",
            payload={"job_id": "consolidation", "run_id": run_id, "manual": False},
            is_unattended=True,
        )
        report = await rt.handle_event(cons_ev)
        assert report.quiet_suppressed is True
        assert report.should_notify is False
        assert slack_app.client.chat_postMessage.call_count == posts_before_cons
        # Signal 2 suggestion STILL persisted in SQLite for App Home & job_runs records status!
        pending = await rt.assistant.list_pending_suggestions(limit=10)
        assert any("bulk@noisy.example" in s.signature for s in pending)
        runs = await db.list_recent_job_runs(limit=5)
        cons_run = next(r for r in runs if r.job_id == "consolidation")
        assert cons_run.status == "quiet_suppressed"
    finally:
        await rt.engine.close()
