"""Unit tests for SQLite state store, migrations, concurrency, and repositories."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from agy_bot.db import Database


async def test_migrations_are_idempotent_and_set_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "bot.db"
    db = Database(db_path)

    await db.initialize()
    await db.initialize()

    assert await db.schema_versions() == [1]

    conn = sqlite3.connect(str(db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
    finally:
        conn.close()


async def test_sessions_crud(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()

    created = await db.upsert_session(
        "dm:D123", "sess_1", channel_id="D123", thread_ts=""
    )
    assert created.session_id == "sess_1"

    updated = await db.upsert_session(
        "dm:D123", "sess_2", channel_id="D123", thread_ts="1700.1"
    )
    assert updated.session_id == "sess_2"
    assert updated.thread_ts == "1700.1"

    fetched = await db.get_session("dm:D123")
    assert fetched is not None
    assert fetched.session_id == "sess_2"

    assert len(await db.list_sessions()) == 1
    assert await db.delete_session("dm:D123") is True
    assert await db.get_session("dm:D123") is None


async def test_events_atomic_dedup_and_status_update(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()

    inserted_first = await db.record_event_if_new(
        event_id="gmail:imap:10:42",
        kind="email.received",
        source="email_gateway",
        occurred_at="2026-12-04T10:00:00Z",
    )
    inserted_dup = await db.record_event_if_new(
        event_id="gmail:imap:10:42",
        kind="email.received",
        source="email_gateway",
        occurred_at="2026-12-04T10:00:00Z",
    )
    assert inserted_first is True
    assert inserted_dup is False

    await db.update_event_status("gmail:imap:10:42", "done", summary="Alerted user")
    rec = await db.get_event("gmail:imap:10:42")
    assert rec is not None
    assert rec.status == "done"
    assert rec.summary == "Alerted user"
    assert rec.processed_at is not None


async def test_gateway_cursors_upsert(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()

    assert await db.get_cursor("gmail_imap") is None
    await db.set_cursor("gmail_imap", '{"uidvalidity": 1, "last_uid": 100}')
    assert await db.get_cursor("gmail_imap") == '{"uidvalidity": 1, "last_uid": 100}'
    await db.set_cursor("gmail_imap", '{"uidvalidity": 1, "last_uid": 105}')
    assert await db.get_cursor("gmail_imap") == '{"uidvalidity": 1, "last_uid": 105}'


async def test_job_runs_unique_constraint_and_history(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()

    run_id = await db.try_start_job_run("morning_briefing", "2026-12-04T08:30:00-08:00")
    dup_id = await db.try_start_job_run("morning_briefing", "2026-12-04T08:30:00-08:00")
    assert run_id is not None
    assert dup_id is None

    await db.finish_job_run(run_id, "ok", summary="Delivered briefing")
    runs = await db.list_recent_job_runs(job_id="morning_briefing")
    assert len(runs) == 1
    assert runs[0].status == "ok"
    assert runs[0].finished_at is not None


async def test_approvals_and_memory_fts_and_concurrent_access(tmp_path: Path) -> None:
    db_path = tmp_path / "bot.db"
    db1 = Database(db_path)
    db2 = Database(db_path)
    await db1.initialize()

    # Concurrent writers across two Database instances (simulating CLI + daemon).
    async def write_approvals(db: Database, prefix: str) -> None:
        for i in range(10):
            await db.record_approval(
                session_id=f"{prefix}-{i}",
                tool_name="run_command",
                tool_summary=f"echo {i}",
                decision="approved_once",
                decided_by="U123",
            )

    await asyncio.gather(write_approvals(db1, "a"), write_approvals(db2, "b"))
    approvals = await db1.list_recent_approvals(limit=25)
    assert len(approvals) == 20

    # Memory FTS5 chunks + delete pruning.
    await db1.replace_memory_file_chunks(
        path="MEMORY.md",
        mtime_ns=123456,
        size=42,
        chunks=[("Preferences", "Ian prefers Slack App Home modals for editing")],
    )
    hits = await db1.search_memory_fts('"modals"', limit=5)
    assert len(hits) == 1
    assert hits[0].path == "MEMORY.md"
    assert "MEMORY.md" in await db1.get_memory_files()

    await db1.delete_memory_file("MEMORY.md")
    assert await db1.search_memory_fts('"modals"', limit=5) == []
    assert "MEMORY.md" not in await db1.get_memory_files()
