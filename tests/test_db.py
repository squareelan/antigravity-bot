"""Unit tests for SQLite state store, migrations, concurrency, and repositories."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from agy_bot.db import (
    MIGRATIONS,
    AlertCardRecord,
    AuditLogRecord,
    Database,
    EmailFilterOverrideRecord,
    LearnedAllowlistRecord,
    LongTermMemoryRecord,
    PriorityRecord,
    SuggestionRecord,
    SuggestionSuppressionRecord,
    WorkingMemoryRecord,
    _split_sql_statements,
)


async def test_migrations_are_idempotent_and_set_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "bot.db"
    db = Database(db_path)

    await db.initialize()
    await db.initialize()

    assert await db.schema_versions() == [1, 2]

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


async def test_migration_v1_to_v2_preserves_rows_and_enforces_invariants(tmp_path: Path) -> None:
    db_path = tmp_path / "upgrade.db"

    # Bootstrap a real v1 database first with existing rows.
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        v1_sql = dict(MIGRATIONS)[1]
        for stmt in _split_sql_statements(v1_sql):
            conn.execute(stmt)
        conn.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (1, '2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO sessions(context_key, session_id, channel_id, thread_ts, created_at, "
            "updated_at) VALUES ('dm:D1', 's_v1', 'D1', '', '2026-12-01T00:00:00Z', "
            "'2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO approvals(session_id, tool_name, tool_summary, decision, decided_by, "
            "created_at) VALUES ('s_v1', 'run_command', 'echo hi', 'allow_once', 'U1', "
            "'2026-12-01T00:00:00Z')"
        )
        conn.commit()
    finally:
        conn.close()

    db = Database(db_path)
    await db.initialize()
    assert await db.schema_versions() == [1, 2]

    # Existing v1 rows preserved with safe defaults.
    sess = await db.get_session("dm:D1")
    assert sess is not None
    assert sess.session_id == "s_v1"
    assert sess.is_tainted is False
    assert sess.last_state_rev == 0

    approvals = await db.list_recent_approvals(limit=5)
    assert len(approvals) == 1
    assert approvals[0].decision_reason == ""
    assert approvals[0].candidate_pattern == ""

    # Sticky monotonic taint & COALESCE on upsert_session.
    tainted = await db.upsert_session(
        "thread:D1:100.1",
        "s_email",
        channel_id="D1",
        thread_ts="100.1",
        is_tainted=True,
        last_state_rev=3,
        source_kind="email_alert",
    )
    assert tainted.is_tainted is True
    assert tainted.last_state_rev == 3
    assert tainted.source_kind == "email_alert"

    reloaded = await db.upsert_session(
        "thread:D1:100.1", "s_email_2", channel_id="D1", thread_ts="100.1"
    )
    assert reloaded.session_id == "s_email_2"
    assert reloaded.is_tainted is True
    assert reloaded.last_state_rev == 3
    assert reloaded.source_kind == "email_alert"

    # Duplicate alert_feedback ignored atomically.
    assert (
        await db.record_alert_feedback_if_new(
            alert_id="al_1", source="gmail", sender_addr="a@b.com", rating="too_noisy"
        )
        is True
    )
    assert (
        await db.record_alert_feedback_if_new(
            alert_id="al_1", source="gmail", sender_addr="a@b.com", rating="too_noisy"
        )
        is False
    )

    # Pending suggestion partial unique index + atomic status transition.
    s1 = SuggestionRecord(
        id="sug_1",
        signature="mute:a@b.com",
        kind="email_filter",
        title="Mute a@b.com",
        detail="3 noisy alerts",
        provenance="signal2",
        payload_json="{}",
        status="pending",
        dm_channel="",
        dm_message_ts="",
        created_at="2026-12-07T00:00:00Z",
        expires_at="2026-12-21T00:00:00Z",
        resolved_at=None,
    )
    s2 = SuggestionRecord(**{**s1.__dict__, "id": "sug_2"})
    assert await db.insert_suggestion_if_new(s1) is not None
    assert await db.insert_suggestion_if_new(s2) is None
    assert await db.transition_suggestion_status("sug_1", "approved") is True
    assert await db.transition_suggestion_status("sug_1", "dismissed") is False

    # Long-term memory reactivation preserves row id.
    m1 = await db.upsert_long_term_memory(
        LongTermMemoryRecord(
            id="ltm_1",
            category="contact",
            mem_key="doctor",
            content="Alex Kim",
            status="active",
            provenance="admin_chat",
            created_at="2026-12-07T00:00:00Z",
            updated_at="2026-12-07T00:00:00Z",
        )
    )
    m2 = await db.upsert_long_term_memory(
        LongTermMemoryRecord(
            id="ltm_new_ignored",
            category="contact",
            mem_key="doctor",
            content="Alex Kim MD",
            status="active",
            provenance="admin_chat",
            created_at="2026-12-07T01:00:00Z",
            updated_at="2026-12-07T01:00:00Z",
        )
    )
    assert m2.id == m1.id
    assert m2.content == "Alex Kim MD"

    # Atomic meta bump (concurrent across two connections).
    db_other = Database(db_path)
    results = await asyncio.gather(
        db.bump_meta_int("state_rev"),
        db_other.bump_meta_int("state_rev"),
        db.bump_meta_int("state_rev"),
    )
    assert sorted(results) == [1, 2, 3]

    # Explicit is_tainted=False never wipes sticky taint.
    still_tainted = await db.upsert_session(
        "thread:D1:100.1", "s_email_3", channel_id="D1", thread_ts="100.1", is_tainted=False
    )
    assert still_tainted.is_tainted is True

    # Same-id in-place upsert on long_term_memories & restore_long_term_memory.
    m3 = await db.upsert_long_term_memory(
        LongTermMemoryRecord(
            id=m1.id,
            category="contact",
            mem_key="doctor",
            content="Alex Kim MD (forgotten)",
            status="forgotten",
            provenance="admin_chat",
            created_at=m1.created_at,
            updated_at="2026-12-07T02:00:00Z",
        )
    )
    assert m3.id == m1.id
    assert m3.status == "forgotten"
    restored = await db.restore_long_term_memory(m1)
    assert restored.content == "Alex Kim"
    assert restored.status == "active"

    # Learned allowlist: same-id update + new-id pattern conflict update.
    rule1 = await db.upsert_learned_allowlist(
        LearnedAllowlistRecord(
            id="allow_1",
            kind="readonly_cli",
            pattern="gdocs:readonly:get",
            summary="Read docs",
            status="active",
            created_at="2026-12-07T00:00:00Z",
            revoked_at=None,
        )
    )
    rule2 = await db.upsert_learned_allowlist(
        LearnedAllowlistRecord(
            id=rule1.id,
            kind="readonly_cli",
            pattern="gdocs:readonly:get",
            summary="Read docs updated",
            status="revoked",
            created_at=rule1.created_at,
            revoked_at="2026-12-07T01:00:00Z",
        )
    )
    assert rule2.id == rule1.id
    assert rule2.status == "revoked"
    rule3 = await db.upsert_learned_allowlist(
        LearnedAllowlistRecord(
            id="allow_new_ignored",
            kind="readonly_cli",
            pattern="gdocs:readonly:get",
            summary="Reactivated",
            status="active",
            created_at="2026-12-07T02:00:00Z",
            revoked_at=None,
        )
    )
    assert rule3.id == rule1.id
    assert rule3.status == "active"

    # Working memory, priorities (incl. empty statuses & due_date sort), audit_log, filters,
    # alert_cards, suppressions, and suggestion expiry.
    wm = await db.upsert_working_memory(
        WorkingMemoryRecord(
            id="wm_1",
            kind="focus",
            text="Ship M6",
            status="active",
            provenance="admin_chat",
            due_at="",
            expires_at="",
            created_at="2026-12-07T00:00:00Z",
            updated_at="2026-12-07T00:00:00Z",
        )
    )
    assert (await db.get_working_memory(wm.id)) is not None

    await db.upsert_priority(
        PriorityRecord(
            id="p_no_due",
            rank="P0",
            title="No due date",
            notes="",
            due_date="",
            status="active",
            tags_json="[]",
            provenance="admin_chat",
            created_at="2026-12-07T00:00:00Z",
            updated_at="2026-12-07T00:00:00Z",
        )
    )
    await db.upsert_priority(
        PriorityRecord(
            id="p_with_due",
            rank="P0",
            title="Due soon",
            notes="",
            due_date="2026-12-09",
            status="active",
            tags_json="[]",
            provenance="admin_chat",
            created_at="2026-12-07T00:01:00Z",
            updated_at="2026-12-07T00:01:00Z",
        )
    )
    assert await db.list_priorities(statuses=()) == []
    all_p = await db.list_priorities(statuses=None)
    assert [p.id for p in all_p] == ["p_with_due", "p_no_due"]

    for cid in ("chg_1", "chg_2"):
        await db.insert_audit_log(
            AuditLogRecord(
                change_id=cid,
                created_at="2026-12-07T00:00:00Z",
                tier=1,
                provenance="admin_chat",
                target_type="working_memory",
                target_id="wm_1",
                summary=cid,
                before_json="null",
                after_json="{}",
                target_hash_after="abc",
                status="applied",
                undone_at=None,
            )
        )
    assert [a.change_id for a in await db.list_audit_log(limit=5)] == ["chg_2", "chg_1"]
    assert await db.mark_audit_undone("chg_2") is True
    assert await db.mark_audit_undone("chg_2") is False

    await db.upsert_email_filter_override(
        EmailFilterOverrideRecord(
            pattern="spam@example.com",
            kind="mute",
            source="admin_ui",
            created_at="2026-12-07T00:00:00Z",
            updated_at="2026-12-07T00:00:00Z",
        )
    )
    assert len(await db.list_email_filter_overrides(kind="mute")) == 1
    assert await db.delete_email_filter_override("spam@example.com") is True

    await db.upsert_alert_card(
        AlertCardRecord(
            alert_id="al_1",
            channel_id="D1",
            message_ts="100.2",
            root_ts="100.1",
            event_kind="email.received",
            sender_addr="a@b.com",
            subject="Hello",
            job_id="",
            rating="",
            mute_change_id="",
            status="active",
            created_at="2026-12-07T00:00:00Z",
        )
    )
    updated_card = await db.update_alert_card("al_1", rating="too_noisy")
    assert updated_card is not None and updated_card.rating == "too_noisy"

    await db.upsert_suppression(
        SuggestionSuppressionRecord(
            signature="mute:a@b.com",
            reason="dismissed",
            suppressed_until="2027-01-07T00:00:00Z",
            created_at="2026-12-07T00:00:00Z",
        )
    )
    assert await db.get_active_suppression("mute:a@b.com", "2026-12-08T00:00:00Z") is not None

    s_exp = SuggestionRecord(
        id="sug_exp",
        signature="exp:1",
        kind="memory",
        title="Old",
        detail="Old",
        provenance="email",
        payload_json="{}",
        status="pending",
        dm_channel="",
        dm_message_ts="",
        created_at="2026-11-01T00:00:00Z",
        expires_at="2026-11-15T00:00:00Z",
        resolved_at=None,
    )
    assert await db.insert_suggestion_if_new(s_exp) is not None
    assert await db.expire_overdue_suggestions("2026-12-07T00:00:00Z") == 1
