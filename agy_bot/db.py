"""Async-safe SQLite state store with versioned migrations, WAL, and FTS5."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

MIGRATIONS: tuple[tuple[int, str], ...] = (
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS sessions (
            context_key TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            channel_id TEXT NOT NULL DEFAULT '',
            thread_ts TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS job_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            scheduled_for TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',
            UNIQUE(job_id, scheduled_for)
        );

        CREATE INDEX IF NOT EXISTS idx_job_runs_job_started
            ON job_runs(job_id, started_at DESC);

        CREATE TABLE IF NOT EXISTS events (
            event_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            source TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            status TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            processed_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_events_created
            ON events(created_at DESC);

        CREATE TABLE IF NOT EXISTS gateway_cursors (
            gateway_name TEXT PRIMARY KEY,
            cursor_value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS approvals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            tool_summary TEXT NOT NULL,
            decision TEXT NOT NULL,
            decided_by TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_approvals_created
            ON approvals(created_at DESC);

        CREATE TABLE IF NOT EXISTS memory_files (
            path TEXT PRIMARY KEY,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            indexed_at TEXT NOT NULL
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
            path UNINDEXED,
            heading,
            content
        );
        """,
    ),
    (
        2,
        """
        ALTER TABLE sessions ADD COLUMN is_tainted INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE sessions ADD COLUMN last_state_rev INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE sessions ADD COLUMN source_kind TEXT NOT NULL DEFAULT '';

        ALTER TABLE approvals ADD COLUMN user_role TEXT NOT NULL DEFAULT 'admin';
        ALTER TABLE approvals ADD COLUMN is_unattended INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE approvals ADD COLUMN is_tainted INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE approvals ADD COLUMN decision_reason TEXT NOT NULL DEFAULT '';
        ALTER TABLE approvals ADD COLUMN candidate_pattern TEXT NOT NULL DEFAULT '';

        CREATE TABLE IF NOT EXISTS assistant_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS working_memory (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            text TEXT NOT NULL,
            status TEXT NOT NULL,
            provenance TEXT NOT NULL,
            due_at TEXT NOT NULL DEFAULT '',
            expires_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_working_memory_status
            ON working_memory(status);

        CREATE TABLE IF NOT EXISTS priorities (
            id TEXT PRIMARY KEY,
            rank TEXT NOT NULL,
            title TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            due_date TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            tags_json TEXT NOT NULL DEFAULT '[]',
            provenance TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_priorities_status_rank
            ON priorities(status, rank);

        CREATE TABLE IF NOT EXISTS long_term_memories (
            id TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            mem_key TEXT NOT NULL UNIQUE,
            content TEXT NOT NULL,
            status TEXT NOT NULL,
            provenance TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit_log (
            change_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            tier INTEGER NOT NULL,
            provenance TEXT NOT NULL,
            target_type TEXT NOT NULL,
            target_id TEXT NOT NULL,
            summary TEXT NOT NULL,
            before_json TEXT NOT NULL,
            after_json TEXT NOT NULL,
            target_hash_after TEXT NOT NULL,
            status TEXT NOT NULL,
            undone_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_audit_log_status_created
            ON audit_log(status, created_at DESC);

        CREATE TABLE IF NOT EXISTS email_filter_overrides (
            pattern TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            source TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS alert_cards (
            alert_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            message_ts TEXT NOT NULL,
            root_ts TEXT NOT NULL DEFAULT '',
            event_kind TEXT NOT NULL,
            sender_addr TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '',
            job_id TEXT NOT NULL DEFAULT '',
            rating TEXT NOT NULL DEFAULT '',
            mute_change_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS alert_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            alert_id TEXT NOT NULL,
            source TEXT NOT NULL,
            sender_addr TEXT NOT NULL DEFAULT '',
            job_id TEXT NOT NULL DEFAULT '',
            rating TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(alert_id, rating)
        );

        CREATE INDEX IF NOT EXISTS idx_alert_feedback_sender_created
            ON alert_feedback(sender_addr, created_at DESC);

        CREATE TABLE IF NOT EXISTS suggestions (
            id TEXT PRIMARY KEY,
            signature TEXT NOT NULL,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            detail TEXT NOT NULL,
            provenance TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL,
            dm_channel TEXT NOT NULL DEFAULT '',
            dm_message_ts TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            resolved_at TEXT
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_suggestions_pending_sig
            ON suggestions(signature) WHERE status = 'pending';

        CREATE INDEX IF NOT EXISTS idx_suggestions_status_expires
            ON suggestions(status, expires_at);

        CREATE TABLE IF NOT EXISTS suggestion_suppressions (
            signature TEXT PRIMARY KEY,
            reason TEXT NOT NULL,
            suppressed_until TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS learned_allowlist (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            pattern TEXT NOT NULL UNIQUE,
            summary TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            revoked_at TEXT
        );
        """,
    ),
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class SessionRecord:
    context_key: str
    session_id: str
    channel_id: str
    thread_ts: str
    created_at: str
    updated_at: str
    is_tainted: bool = False
    last_state_rev: int = 0
    source_kind: str = ""


def _session_from_row(row: sqlite3.Row) -> SessionRecord:
    data = dict(row)
    return SessionRecord(
        context_key=str(data["context_key"]),
        session_id=str(data["session_id"]),
        channel_id=str(data["channel_id"]),
        thread_ts=str(data["thread_ts"]),
        created_at=str(data["created_at"]),
        updated_at=str(data["updated_at"]),
        is_tainted=bool(data.get("is_tainted", 0)),
        last_state_rev=int(data.get("last_state_rev", 0)),
        source_kind=str(data.get("source_kind", "")),
    )


@dataclass(frozen=True)
class JobRunRecord:
    id: int
    job_id: str
    scheduled_for: str
    started_at: str
    finished_at: str | None
    status: str
    summary: str


@dataclass(frozen=True)
class EventRecord:
    event_id: str
    kind: str
    source: str
    occurred_at: str
    status: str
    summary: str
    created_at: str
    processed_at: str | None


@dataclass(frozen=True)
class ApprovalRecord:
    id: int
    session_id: str
    tool_name: str
    tool_summary: str
    decision: str
    decided_by: str
    created_at: str
    user_role: str = "admin"
    is_unattended: bool = False
    is_tainted: bool = False
    decision_reason: str = ""
    candidate_pattern: str = ""


def _approval_from_row(row: sqlite3.Row) -> ApprovalRecord:
    data = dict(row)
    return ApprovalRecord(
        id=int(data["id"]),
        session_id=str(data["session_id"]),
        tool_name=str(data["tool_name"]),
        tool_summary=str(data["tool_summary"]),
        decision=str(data["decision"]),
        decided_by=str(data["decided_by"]),
        created_at=str(data["created_at"]),
        user_role=str(data.get("user_role", "admin")),
        is_unattended=bool(data.get("is_unattended", 0)),
        is_tainted=bool(data.get("is_tainted", 0)),
        decision_reason=str(data.get("decision_reason", "")),
        candidate_pattern=str(data.get("candidate_pattern", "")),
    )


@dataclass(frozen=True)
class WorkingMemoryRecord:
    id: str
    kind: str
    text: str
    status: str
    provenance: str
    due_at: str
    expires_at: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class PriorityRecord:
    id: str
    rank: str
    title: str
    notes: str
    due_date: str
    status: str
    tags_json: str
    provenance: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class LongTermMemoryRecord:
    id: str
    category: str
    mem_key: str
    content: str
    status: str
    provenance: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class AuditLogRecord:
    change_id: str
    created_at: str
    tier: int
    provenance: str
    target_type: str
    target_id: str
    summary: str
    before_json: str
    after_json: str
    target_hash_after: str
    status: str
    undone_at: str | None


@dataclass(frozen=True)
class EmailFilterOverrideRecord:
    pattern: str
    kind: str
    source: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class AlertCardRecord:
    alert_id: str
    channel_id: str
    message_ts: str
    root_ts: str
    event_kind: str
    sender_addr: str
    subject: str
    job_id: str
    rating: str
    mute_change_id: str
    status: str
    created_at: str


@dataclass(frozen=True)
class AlertFeedbackRecord:
    id: int
    alert_id: str
    source: str
    sender_addr: str
    job_id: str
    rating: str
    created_at: str


@dataclass(frozen=True)
class SuggestionRecord:
    id: str
    signature: str
    kind: str
    title: str
    detail: str
    provenance: str
    payload_json: str
    status: str
    dm_channel: str
    dm_message_ts: str
    created_at: str
    expires_at: str
    resolved_at: str | None


@dataclass(frozen=True)
class SuggestionSuppressionRecord:
    signature: str
    reason: str
    suppressed_until: str
    created_at: str


@dataclass(frozen=True)
class LearnedAllowlistRecord:
    id: str
    kind: str
    pattern: str
    summary: str
    status: str
    created_at: str
    revoked_at: str | None


@dataclass(frozen=True)
class MemoryFileMeta:
    path: str
    mtime_ns: int
    size: int
    indexed_at: str


@dataclass(frozen=True)
class MemorySearchHit:
    path: str
    heading: str
    content: str
    rank: float


class Database:
    """SQLite state store using WAL mode, busy_timeout, and asyncio.to_thread."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._write_lock = asyncio.Lock()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    async def initialize(self) -> None:
        """Apply any unapplied schema migrations transactionally."""
        async with self._write_lock:
            await asyncio.to_thread(self._apply_migrations_sync)

    def _apply_migrations_sync(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );
                """
            )
            applied = {
                row["version"]
                for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            for version, sql in MIGRATIONS:
                if version in applied:
                    continue
                conn.execute("BEGIN")
                try:
                    for stmt in _split_sql_statements(sql):
                        conn.execute(stmt)
                    conn.execute(
                        "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                        (version, _utc_now()),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        finally:
            conn.close()

    async def schema_versions(self) -> list[int]:
        def _query() -> list[int]:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT version FROM schema_migrations ORDER BY version ASC"
                ).fetchall()
                return [int(r["version"]) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_query)

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    async def upsert_session(
        self,
        context_key: str,
        session_id: str,
        *,
        channel_id: str = "",
        thread_ts: str = "",
        is_tainted: bool | None = None,
        last_state_rev: int | None = None,
        source_kind: str | None = None,
    ) -> SessionRecord:
        now = _utc_now()
        insert_tainted = int(bool(is_tainted))
        insert_rev = int(last_state_rev or 0)
        insert_source = source_kind or ""

        def _op() -> SessionRecord:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO sessions(
                        context_key, session_id, channel_id, thread_ts, created_at, updated_at,
                        is_tainted, last_state_rev, source_kind
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(context_key) DO UPDATE SET
                        session_id = excluded.session_id,
                        channel_id = excluded.channel_id,
                        thread_ts = excluded.thread_ts,
                        updated_at = excluded.updated_at,
                        is_tainted = MAX(sessions.is_tainted, excluded.is_tainted),
                        last_state_rev = COALESCE(?, sessions.last_state_rev),
                        source_kind = COALESCE(?, sessions.source_kind)
                    """,
                    (
                        context_key,
                        session_id,
                        channel_id,
                        thread_ts,
                        now,
                        now,
                        insert_tainted,
                        insert_rev,
                        insert_source,
                        last_state_rev,
                        source_kind,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM sessions WHERE context_key = ?", (context_key,)
                ).fetchone()
                conn.execute("COMMIT")
                return _session_from_row(row)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def update_session_state_rev(self, context_key: str, state_rev: int) -> None:
        now = _utc_now()

        def _op() -> None:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    "UPDATE sessions SET last_state_rev = ?, updated_at = ? WHERE context_key = ?",
                    (int(state_rev), now, context_key),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            await asyncio.to_thread(_op)

    async def get_session(self, context_key: str) -> SessionRecord | None:
        def _op() -> SessionRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM sessions WHERE context_key = ?", (context_key,)
                ).fetchone()
                return _session_from_row(row) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def has_thread_session(self, channel_id: str, thread_ts: str) -> bool:
        """Return True if any bot session is active in the given Slack channel thread."""
        if not channel_id or not thread_ts:
            return False

        def _op() -> bool:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT 1 FROM sessions WHERE channel_id = ? AND thread_ts = ? LIMIT 1",
                    (channel_id, thread_ts),
                ).fetchone()
                return row is not None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def list_recent_thread_sessions(
        self,
        channel_id: str,
        *,
        since_iso: str,
        limit: int = 20,
    ) -> list[SessionRecord]:
        """Return recently updated thread sessions in `channel_id` for disconnect catch-up."""

        def _op() -> list[SessionRecord]:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM sessions
                    WHERE channel_id = ? AND thread_ts != '' AND updated_at >= ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (channel_id, since_iso, limit),
                ).fetchall()
                return [_session_from_row(r) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def delete_session(self, context_key: str) -> bool:
        def _op() -> bool:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute("DELETE FROM sessions WHERE context_key = ?", (context_key,))
                conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def list_sessions(self, limit: int = 50) -> list[SessionRecord]:
        def _op() -> list[SessionRecord]:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?", (limit,)
                ).fetchall()
                return [_session_from_row(r) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Events (idempotent durable inbox)
    # ------------------------------------------------------------------

    async def record_event_if_new(
        self,
        *,
        event_id: str,
        kind: str,
        source: str,
        occurred_at: str,
        status: str = "queued",
        summary: str = "",
    ) -> bool:
        """Atomically insert an event. Returns True if newly inserted, False if duplicate."""
        now = _utc_now()

        def _op() -> bool:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO events(
                        event_id, kind, source, occurred_at, status, summary, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (event_id, kind, source, occurred_at, status, summary, now),
                )
                conn.execute("COMMIT")
                return cur.rowcount == 1
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def update_event_status(
        self,
        event_id: str,
        status: str,
        *,
        summary: str = "",
        mark_processed: bool = True,
    ) -> None:
        processed_at = _utc_now() if mark_processed else None

        def _op() -> None:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    UPDATE events
                    SET status = ?, summary = ?, processed_at = COALESCE(?, processed_at)
                    WHERE event_id = ?
                    """,
                    (status, summary, processed_at, event_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            await asyncio.to_thread(_op)

    async def get_event(self, event_id: str) -> EventRecord | None:
        def _op() -> EventRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM events WHERE event_id = ?", (event_id,)
                ).fetchone()
                return EventRecord(**dict(row)) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def list_recent_events(self, limit: int = 20) -> list[EventRecord]:
        def _op() -> list[EventRecord]:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM events ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
                return [EventRecord(**dict(r)) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Gateway Cursors
    # ------------------------------------------------------------------

    async def get_cursor(self, gateway_name: str) -> str | None:
        def _op() -> str | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT cursor_value FROM gateway_cursors WHERE gateway_name = ?",
                    (gateway_name,),
                ).fetchone()
                return str(row["cursor_value"]) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def set_cursor(self, gateway_name: str, cursor_value: str) -> None:
        now = _utc_now()

        def _op() -> None:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO gateway_cursors(gateway_name, cursor_value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(gateway_name) DO UPDATE SET
                        cursor_value = excluded.cursor_value,
                        updated_at = excluded.updated_at
                    """,
                    (gateway_name, cursor_value, now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Job Runs (append-only, UNIQUE(job_id, scheduled_for))
    # ------------------------------------------------------------------

    async def try_start_job_run(self, job_id: str, scheduled_for: str) -> int | None:
        """Reserve an at-most-once job run slot. Returns run ID or None if already exists."""
        now = _utc_now()

        def _op() -> int | None:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO job_runs(job_id, scheduled_for, started_at, status)
                    VALUES (?, ?, ?, 'running')
                    """,
                    (job_id, scheduled_for, now),
                )
                run_id = cur.lastrowid if cur.rowcount == 1 else None
                conn.execute("COMMIT")
                return int(run_id) if run_id is not None else None
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def finish_job_run(self, run_id: int, status: str, summary: str = "") -> None:
        now = _utc_now()

        def _op() -> None:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    UPDATE job_runs
                    SET finished_at = ?, status = ?, summary = ?
                    WHERE id = ?
                    """,
                    (now, status, summary, run_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            await asyncio.to_thread(_op)

    async def list_recent_job_runs(
        self,
        *,
        job_id: str | None = None,
        limit: int = 10,
    ) -> list[JobRunRecord]:
        def _op() -> list[JobRunRecord]:
            conn = self._connect()
            try:
                if job_id is not None:
                    rows = conn.execute(
                        "SELECT * FROM job_runs WHERE job_id = ? ORDER BY id DESC LIMIT ?",
                        (job_id, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM job_runs ORDER BY id DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                return [JobRunRecord(**dict(r)) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Approvals Audit Log
    # ------------------------------------------------------------------

    async def record_approval(
        self,
        *,
        session_id: str,
        tool_name: str,
        tool_summary: str,
        decision: str,
        decided_by: str,
        user_role: str = "admin",
        is_unattended: bool = False,
        is_tainted: bool = False,
        decision_reason: str = "",
        candidate_pattern: str = "",
    ) -> int:
        now = _utc_now()

        def _op() -> int:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    INSERT INTO approvals(
                        session_id, tool_name, tool_summary, decision, decided_by, created_at,
                        user_role, is_unattended, is_tainted, decision_reason, candidate_pattern
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        tool_name,
                        tool_summary,
                        decision,
                        decided_by,
                        now,
                        user_role,
                        int(bool(is_unattended)),
                        int(bool(is_tainted)),
                        decision_reason,
                        candidate_pattern,
                    ),
                )
                row_id = int(cur.lastrowid)
                conn.execute("COMMIT")
                return row_id
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def list_recent_approvals(self, limit: int = 10) -> list[ApprovalRecord]:
        def _op() -> list[ApprovalRecord]:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM approvals ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
                return [_approval_from_row(r) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def list_approvals_since(self, since_iso: str) -> list[ApprovalRecord]:
        def _op() -> list[ApprovalRecord]:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM approvals WHERE created_at >= ? ORDER BY id ASC",
                    (since_iso,),
                ).fetchall()
                return [_approval_from_row(r) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Memory FTS5 Index Storage
    # ------------------------------------------------------------------

    async def get_memory_files(self) -> dict[str, MemoryFileMeta]:
        def _op() -> dict[str, MemoryFileMeta]:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM memory_files").fetchall()
                return {str(r["path"]): MemoryFileMeta(**dict(r)) for r in rows}
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def replace_memory_file_chunks(
        self,
        *,
        path: str,
        mtime_ns: int,
        size: int,
        chunks: list[tuple[str, str]],
    ) -> None:
        now = _utc_now()

        def _op() -> None:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute("DELETE FROM memory_fts WHERE path = ?", (path,))
                if chunks:
                    conn.executemany(
                        "INSERT INTO memory_fts(path, heading, content) VALUES (?, ?, ?)",
                        [(path, heading, content) for heading, content in chunks],
                    )
                conn.execute(
                    """
                    INSERT INTO memory_files(path, mtime_ns, size, indexed_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        mtime_ns = excluded.mtime_ns,
                        size = excluded.size,
                        indexed_at = excluded.indexed_at
                    """,
                    (path, mtime_ns, size, now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            await asyncio.to_thread(_op)

    async def delete_memory_file(self, path: str) -> None:
        def _op() -> None:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute("DELETE FROM memory_fts WHERE path = ?", (path,))
                conn.execute("DELETE FROM memory_files WHERE path = ?", (path,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            await asyncio.to_thread(_op)

    async def search_memory_fts(self, match_expr: str, limit: int = 5) -> list[MemorySearchHit]:
        def _op() -> list[MemorySearchHit]:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT path, heading, content, bm25(memory_fts) AS rank
                    FROM memory_fts
                    WHERE memory_fts MATCH ?
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    (match_expr, limit),
                ).fetchall()
                return [
                    MemorySearchHit(
                        path=str(r["path"]),
                        heading=str(r["heading"]),
                        content=str(r["content"]),
                        rank=float(r["rank"]),
                    )
                    for r in rows
                ]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Assistant Meta (state revisions, watermarks, managed hashes)
    # ------------------------------------------------------------------

    async def get_meta(self, key: str) -> str | None:
        def _op() -> str | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT value FROM assistant_meta WHERE key = ?", (key,)
                ).fetchone()
                return str(row["value"]) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def set_meta(self, key: str, value: str) -> None:
        now = _utc_now()

        def _op() -> None:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO assistant_meta(key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, value, now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            await asyncio.to_thread(_op)

    async def bump_meta_int(self, key: str, delta: int = 1) -> int:
        now = _utc_now()

        def _op() -> int:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """
                    INSERT INTO assistant_meta(key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = CAST(CAST(assistant_meta.value AS INTEGER) + ? AS TEXT),
                        updated_at = excluded.updated_at
                    RETURNING value
                    """,
                    (key, str(delta), now, delta),
                ).fetchone()
                conn.execute("COMMIT")
                return int(row["value"])
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Short-Term Working Memory
    # ------------------------------------------------------------------

    async def upsert_working_memory(self, rec: WorkingMemoryRecord) -> WorkingMemoryRecord:
        def _op() -> WorkingMemoryRecord:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO working_memory(
                        id, kind, text, status, provenance, due_at, expires_at,
                        created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        kind = excluded.kind,
                        text = excluded.text,
                        status = excluded.status,
                        provenance = excluded.provenance,
                        due_at = excluded.due_at,
                        expires_at = excluded.expires_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        rec.id,
                        rec.kind,
                        rec.text,
                        rec.status,
                        rec.provenance,
                        rec.due_at,
                        rec.expires_at,
                        rec.created_at,
                        rec.updated_at,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM working_memory WHERE id = ?", (rec.id,)
                ).fetchone()
                conn.execute("COMMIT")
                return WorkingMemoryRecord(**dict(row))
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def get_working_memory(self, item_id: str) -> WorkingMemoryRecord | None:
        def _op() -> WorkingMemoryRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM working_memory WHERE id = ?", (item_id,)
                ).fetchone()
                return WorkingMemoryRecord(**dict(row)) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def list_working_memory(
        self, *, status: str | None = "active"
    ) -> list[WorkingMemoryRecord]:
        def _op() -> list[WorkingMemoryRecord]:
            conn = self._connect()
            try:
                if status is not None:
                    rows = conn.execute(
                        "SELECT * FROM working_memory WHERE status = ? ORDER BY created_at ASC",
                        (status,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM working_memory ORDER BY created_at ASC"
                    ).fetchall()
                return [WorkingMemoryRecord(**dict(r)) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def delete_working_memory(self, item_id: str) -> bool:
        def _op() -> bool:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute("DELETE FROM working_memory WHERE id = ?", (item_id,))
                conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Priorities
    # ------------------------------------------------------------------

    async def upsert_priority(self, rec: PriorityRecord) -> PriorityRecord:
        def _op() -> PriorityRecord:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO priorities(
                        id, rank, title, notes, due_date, status, tags_json,
                        provenance, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        rank = excluded.rank,
                        title = excluded.title,
                        notes = excluded.notes,
                        due_date = excluded.due_date,
                        status = excluded.status,
                        tags_json = excluded.tags_json,
                        provenance = excluded.provenance,
                        updated_at = excluded.updated_at
                    """,
                    (
                        rec.id,
                        rec.rank,
                        rec.title,
                        rec.notes,
                        rec.due_date,
                        rec.status,
                        rec.tags_json,
                        rec.provenance,
                        rec.created_at,
                        rec.updated_at,
                    ),
                )
                row = conn.execute("SELECT * FROM priorities WHERE id = ?", (rec.id,)).fetchone()
                conn.execute("COMMIT")
                return PriorityRecord(**dict(row))
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def get_priority(self, priority_id: str) -> PriorityRecord | None:
        def _op() -> PriorityRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM priorities WHERE id = ?", (priority_id,)
                ).fetchone()
                return PriorityRecord(**dict(row)) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def list_priorities(
        self, *, statuses: tuple[str, ...] | None = ("active", "waiting")
    ) -> list[PriorityRecord]:
        if statuses is not None and not statuses:
            return []

        def _op() -> list[PriorityRecord]:
            conn = self._connect()
            try:
                order_clause = (
                    "ORDER BY rank ASC, CASE WHEN due_date = '' THEN 1 ELSE 0 END, "
                    "due_date ASC, created_at ASC"
                )
                if statuses is not None:
                    placeholders = ", ".join("?" for _ in statuses)
                    rows = conn.execute(
                        f"SELECT * FROM priorities WHERE status IN ({placeholders}) {order_clause}",
                        statuses,
                    ).fetchall()
                else:
                    rows = conn.execute(f"SELECT * FROM priorities {order_clause}").fetchall()
                return [PriorityRecord(**dict(r)) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def delete_priority(self, priority_id: str) -> bool:
        def _op() -> bool:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute("DELETE FROM priorities WHERE id = ?", (priority_id,))
                conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Curated Long-Term Memories
    # ------------------------------------------------------------------

    async def upsert_long_term_memory(self, rec: LongTermMemoryRecord) -> LongTermMemoryRecord:
        """Upsert by `mem_key`, preserving existing row `id` and `created_at` on conflict."""

        def _op() -> LongTermMemoryRecord:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO long_term_memories(
                        id, category, mem_key, content, status, provenance, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        category = excluded.category,
                        mem_key = excluded.mem_key,
                        content = excluded.content,
                        status = excluded.status,
                        provenance = excluded.provenance,
                        updated_at = excluded.updated_at
                    ON CONFLICT(mem_key) DO UPDATE SET
                        category = excluded.category,
                        content = excluded.content,
                        status = excluded.status,
                        provenance = excluded.provenance,
                        updated_at = excluded.updated_at
                    """,
                    (
                        rec.id,
                        rec.category,
                        rec.mem_key,
                        rec.content,
                        rec.status,
                        rec.provenance,
                        rec.created_at,
                        rec.updated_at,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM long_term_memories WHERE mem_key = ?", (rec.mem_key,)
                ).fetchone()
                conn.execute("COMMIT")
                return LongTermMemoryRecord(**dict(row))
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def restore_long_term_memory(self, rec: LongTermMemoryRecord) -> LongTermMemoryRecord:
        """Exact full-row restore by `id` (used by state-matched Undo)."""

        def _op() -> LongTermMemoryRecord:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO long_term_memories(
                        id, category, mem_key, content, status, provenance, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        category = excluded.category,
                        mem_key = excluded.mem_key,
                        content = excluded.content,
                        status = excluded.status,
                        provenance = excluded.provenance,
                        created_at = excluded.created_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        rec.id,
                        rec.category,
                        rec.mem_key,
                        rec.content,
                        rec.status,
                        rec.provenance,
                        rec.created_at,
                        rec.updated_at,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM long_term_memories WHERE id = ?", (rec.id,)
                ).fetchone()
                conn.execute("COMMIT")
                return LongTermMemoryRecord(**dict(row))
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def get_long_term_memory(self, mem_id: str) -> LongTermMemoryRecord | None:
        def _op() -> LongTermMemoryRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM long_term_memories WHERE id = ?", (mem_id,)
                ).fetchone()
                return LongTermMemoryRecord(**dict(row)) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def get_long_term_memory_by_key(self, mem_key: str) -> LongTermMemoryRecord | None:
        def _op() -> LongTermMemoryRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM long_term_memories WHERE mem_key = ?", (mem_key,)
                ).fetchone()
                return LongTermMemoryRecord(**dict(row)) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def list_long_term_memories(
        self, *, status: str | None = "active"
    ) -> list[LongTermMemoryRecord]:
        def _op() -> list[LongTermMemoryRecord]:
            conn = self._connect()
            try:
                if status is not None:
                    rows = conn.execute(
                        "SELECT * FROM long_term_memories WHERE status = ? "
                        "ORDER BY category ASC, mem_key ASC",
                        (status,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM long_term_memories ORDER BY category ASC, mem_key ASC"
                    ).fetchall()
                return [LongTermMemoryRecord(**dict(r)) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def delete_long_term_memory(self, mem_id: str) -> bool:
        def _op() -> bool:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute("DELETE FROM long_term_memories WHERE id = ?", (mem_id,))
                conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Assistant Audit Log
    # ------------------------------------------------------------------

    async def insert_audit_log(self, rec: AuditLogRecord) -> AuditLogRecord:
        def _op() -> AuditLogRecord:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO audit_log(
                        change_id, created_at, tier, provenance, target_type, target_id,
                        summary, before_json, after_json, target_hash_after, status, undone_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec.change_id,
                        rec.created_at,
                        rec.tier,
                        rec.provenance,
                        rec.target_type,
                        rec.target_id,
                        rec.summary,
                        rec.before_json,
                        rec.after_json,
                        rec.target_hash_after,
                        rec.status,
                        rec.undone_at,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM audit_log WHERE change_id = ?", (rec.change_id,)
                ).fetchone()
                conn.execute("COMMIT")
                return AuditLogRecord(**dict(row))
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def get_audit_log(self, change_id: str) -> AuditLogRecord | None:
        def _op() -> AuditLogRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM audit_log WHERE change_id = ?", (change_id,)
                ).fetchone()
                return AuditLogRecord(**dict(row)) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def list_audit_log(
        self, *, status: str | None = None, limit: int = 20
    ) -> list[AuditLogRecord]:
        def _op() -> list[AuditLogRecord]:
            conn = self._connect()
            try:
                if status is not None:
                    rows = conn.execute(
                        "SELECT * FROM audit_log WHERE status = ? "
                        "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                        (status, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM audit_log ORDER BY created_at DESC, rowid DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                return [AuditLogRecord(**dict(r)) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def mark_audit_undone(self, change_id: str) -> bool:
        now = _utc_now()

        def _op() -> bool:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    UPDATE audit_log
                    SET status = 'undone', undone_at = ?
                    WHERE change_id = ? AND status = 'applied'
                    """,
                    (now, change_id),
                )
                conn.execute("COMMIT")
                return cur.rowcount == 1
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Email Filter Overrides (Learned Mute / VIP)
    # ------------------------------------------------------------------

    async def upsert_email_filter_override(
        self, rec: EmailFilterOverrideRecord
    ) -> EmailFilterOverrideRecord:
        def _op() -> EmailFilterOverrideRecord:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO email_filter_overrides(
                        pattern, kind, source, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(pattern) DO UPDATE SET
                        kind = excluded.kind,
                        source = excluded.source,
                        updated_at = excluded.updated_at
                    """,
                    (rec.pattern, rec.kind, rec.source, rec.created_at, rec.updated_at),
                )
                row = conn.execute(
                    "SELECT * FROM email_filter_overrides WHERE pattern = ?", (rec.pattern,)
                ).fetchone()
                conn.execute("COMMIT")
                return EmailFilterOverrideRecord(**dict(row))
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def get_email_filter_override(self, pattern: str) -> EmailFilterOverrideRecord | None:
        def _op() -> EmailFilterOverrideRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM email_filter_overrides WHERE pattern = ?", (pattern,)
                ).fetchone()
                return EmailFilterOverrideRecord(**dict(row)) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def delete_email_filter_override(self, pattern: str) -> bool:
        def _op() -> bool:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    "DELETE FROM email_filter_overrides WHERE pattern = ?", (pattern,)
                )
                conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def list_email_filter_overrides(
        self, *, kind: str | None = None
    ) -> list[EmailFilterOverrideRecord]:
        def _op() -> list[EmailFilterOverrideRecord]:
            conn = self._connect()
            try:
                if kind is not None:
                    rows = conn.execute(
                        "SELECT * FROM email_filter_overrides WHERE kind = ? "
                        "ORDER BY pattern ASC",
                        (kind,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM email_filter_overrides ORDER BY kind ASC, pattern ASC"
                    ).fetchall()
                return [EmailFilterOverrideRecord(**dict(r)) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Proactive Alert Cards & Feedback (Signal 2)
    # ------------------------------------------------------------------

    async def upsert_alert_card(self, rec: AlertCardRecord) -> AlertCardRecord:
        def _op() -> AlertCardRecord:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO alert_cards(
                        alert_id, channel_id, message_ts, root_ts, event_kind, sender_addr,
                        subject, job_id, rating, mute_change_id, status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(alert_id) DO UPDATE SET
                        rating = excluded.rating,
                        mute_change_id = excluded.mute_change_id,
                        status = excluded.status
                    """,
                    (
                        rec.alert_id,
                        rec.channel_id,
                        rec.message_ts,
                        rec.root_ts,
                        rec.event_kind,
                        rec.sender_addr,
                        rec.subject,
                        rec.job_id,
                        rec.rating,
                        rec.mute_change_id,
                        rec.status,
                        rec.created_at,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM alert_cards WHERE alert_id = ?", (rec.alert_id,)
                ).fetchone()
                conn.execute("COMMIT")
                return AlertCardRecord(**dict(row))
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def get_alert_card(self, alert_id: str) -> AlertCardRecord | None:
        def _op() -> AlertCardRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM alert_cards WHERE alert_id = ?", (alert_id,)
                ).fetchone()
                return AlertCardRecord(**dict(row)) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def update_alert_card(
        self,
        alert_id: str,
        *,
        rating: str | None = None,
        mute_change_id: str | None = None,
        status: str | None = None,
    ) -> AlertCardRecord | None:
        def _op() -> AlertCardRecord | None:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    UPDATE alert_cards
                    SET rating = COALESCE(?, rating),
                        mute_change_id = COALESCE(?, mute_change_id),
                        status = COALESCE(?, status)
                    WHERE alert_id = ?
                    """,
                    (rating, mute_change_id, status, alert_id),
                )
                row = conn.execute(
                    "SELECT * FROM alert_cards WHERE alert_id = ?", (alert_id,)
                ).fetchone()
                conn.execute("COMMIT")
                return AlertCardRecord(**dict(row)) if row else None
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def record_alert_feedback_if_new(
        self,
        *,
        alert_id: str,
        source: str,
        sender_addr: str = "",
        job_id: str = "",
        rating: str,
        created_at: str | None = None,
    ) -> bool:
        """Atomically record `(alert_id, rating)`. Returns True if newly inserted."""
        ts = created_at or _utc_now()

        def _op() -> bool:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO alert_feedback(
                        alert_id, source, sender_addr, job_id, rating, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (alert_id, source, sender_addr, job_id, rating, ts),
                )
                conn.execute("COMMIT")
                return cur.rowcount == 1
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def list_alert_feedback_since(self, since_iso: str) -> list[AlertFeedbackRecord]:
        def _op() -> list[AlertFeedbackRecord]:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM alert_feedback WHERE created_at >= ? ORDER BY created_at ASC",
                    (since_iso,),
                ).fetchall()
                return [AlertFeedbackRecord(**dict(r)) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Staged Tier-3 Suggestions & Suppressions
    # ------------------------------------------------------------------

    async def insert_suggestion_if_new(
        self, rec: SuggestionRecord
    ) -> SuggestionRecord | None:
        """Insert a pending suggestion unless an identical pending signature already exists."""

        def _op() -> SuggestionRecord | None:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO suggestions(
                        id, signature, kind, title, detail, provenance, payload_json,
                        status, dm_channel, dm_message_ts, created_at, expires_at, resolved_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec.id,
                        rec.signature,
                        rec.kind,
                        rec.title,
                        rec.detail,
                        rec.provenance,
                        rec.payload_json,
                        rec.status,
                        rec.dm_channel,
                        rec.dm_message_ts,
                        rec.created_at,
                        rec.expires_at,
                        rec.resolved_at,
                    ),
                )
                inserted = cur.rowcount == 1
                row = (
                    conn.execute("SELECT * FROM suggestions WHERE id = ?", (rec.id,)).fetchone()
                    if inserted
                    else None
                )
                conn.execute("COMMIT")
                return SuggestionRecord(**dict(row)) if row else None
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def get_suggestion(self, suggestion_id: str) -> SuggestionRecord | None:
        def _op() -> SuggestionRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM suggestions WHERE id = ?", (suggestion_id,)
                ).fetchone()
                return SuggestionRecord(**dict(row)) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def list_suggestions(
        self, *, status: str | None = "pending", limit: int = 20
    ) -> list[SuggestionRecord]:
        def _op() -> list[SuggestionRecord]:
            conn = self._connect()
            try:
                if status is not None:
                    rows = conn.execute(
                        "SELECT * FROM suggestions WHERE status = ? "
                        "ORDER BY created_at DESC LIMIT ?",
                        (status, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM suggestions ORDER BY created_at DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                return [SuggestionRecord(**dict(r)) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def update_suggestion_dm_ref(
        self, suggestion_id: str, dm_channel: str, dm_message_ts: str
    ) -> None:
        def _op() -> None:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    "UPDATE suggestions SET dm_channel = ?, dm_message_ts = ? WHERE id = ?",
                    (dm_channel, dm_message_ts, suggestion_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            await asyncio.to_thread(_op)

    async def transition_suggestion_status(self, suggestion_id: str, new_status: str) -> bool:
        """Atomically transition a pending suggestion to `new_status`. Returns True if applied."""
        now = _utc_now()

        def _op() -> bool:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    UPDATE suggestions
                    SET status = ?, resolved_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (new_status, now, suggestion_id),
                )
                conn.execute("COMMIT")
                return cur.rowcount == 1
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def expire_overdue_suggestions(self, now_iso: str) -> int:
        def _op() -> int:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    UPDATE suggestions
                    SET status = 'expired', resolved_at = ?
                    WHERE status = 'pending' AND expires_at != '' AND expires_at <= ?
                    """,
                    (now_iso, now_iso),
                )
                conn.execute("COMMIT")
                return int(cur.rowcount)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def upsert_suppression(
        self, rec: SuggestionSuppressionRecord
    ) -> SuggestionSuppressionRecord:
        def _op() -> SuggestionSuppressionRecord:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO suggestion_suppressions(
                        signature, reason, suppressed_until, created_at
                    )
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(signature) DO UPDATE SET
                        reason = excluded.reason,
                        suppressed_until = excluded.suppressed_until
                    """,
                    (rec.signature, rec.reason, rec.suppressed_until, rec.created_at),
                )
                row = conn.execute(
                    "SELECT * FROM suggestion_suppressions WHERE signature = ?",
                    (rec.signature,),
                ).fetchone()
                conn.execute("COMMIT")
                return SuggestionSuppressionRecord(**dict(row))
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def get_active_suppression(
        self, signature: str, now_iso: str
    ) -> SuggestionSuppressionRecord | None:
        def _op() -> SuggestionSuppressionRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT * FROM suggestion_suppressions
                    WHERE signature = ? AND suppressed_until > ?
                    """,
                    (signature, now_iso),
                ).fetchone()
                return SuggestionSuppressionRecord(**dict(row)) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Signal 4 Learned Read-Only Allowlist
    # ------------------------------------------------------------------

    async def upsert_learned_allowlist(
        self, rec: LearnedAllowlistRecord
    ) -> LearnedAllowlistRecord:
        def _op() -> LearnedAllowlistRecord:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO learned_allowlist(
                        id, kind, pattern, summary, status, created_at, revoked_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        kind = excluded.kind,
                        pattern = excluded.pattern,
                        summary = excluded.summary,
                        status = excluded.status,
                        revoked_at = excluded.revoked_at
                    ON CONFLICT(pattern) DO UPDATE SET
                        kind = excluded.kind,
                        summary = excluded.summary,
                        status = excluded.status,
                        revoked_at = excluded.revoked_at
                    """,
                    (
                        rec.id,
                        rec.kind,
                        rec.pattern,
                        rec.summary,
                        rec.status,
                        rec.created_at,
                        rec.revoked_at,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM learned_allowlist WHERE pattern = ?", (rec.pattern,)
                ).fetchone()
                conn.execute("COMMIT")
                return LearnedAllowlistRecord(**dict(row))
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def get_learned_allowlist(self, rule_id: str) -> LearnedAllowlistRecord | None:
        def _op() -> LearnedAllowlistRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM learned_allowlist WHERE id = ?", (rule_id,)
                ).fetchone()
                return LearnedAllowlistRecord(**dict(row)) if row else None
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def list_learned_allowlist(
        self, *, status: str | None = "active"
    ) -> list[LearnedAllowlistRecord]:
        def _op() -> list[LearnedAllowlistRecord]:
            conn = self._connect()
            try:
                if status is not None:
                    rows = conn.execute(
                        "SELECT * FROM learned_allowlist WHERE status = ? "
                        "ORDER BY created_at DESC",
                        (status,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM learned_allowlist ORDER BY created_at DESC"
                    ).fetchall()
                return [LearnedAllowlistRecord(**dict(r)) for r in rows]
            finally:
                conn.close()

        return await asyncio.to_thread(_op)

    async def set_learned_allowlist_status(
        self, rule_id: str, status: str
    ) -> LearnedAllowlistRecord | None:
        revoked_at = _utc_now() if status == "revoked" else None

        def _op() -> LearnedAllowlistRecord | None:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    UPDATE learned_allowlist
                    SET status = ?, revoked_at = ?
                    WHERE id = ?
                    """,
                    (status, revoked_at, rule_id),
                )
                row = conn.execute(
                    "SELECT * FROM learned_allowlist WHERE id = ?", (rule_id,)
                ).fetchone()
                conn.execute("COMMIT")
                return LearnedAllowlistRecord(**dict(row)) if row else None
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)


def _split_sql_statements(script: str) -> list[str]:
    statements: list[str] = []
    buf: list[str] = []
    for line in script.splitlines():
        buf.append(line)
        joined = "\n".join(buf)
        if sqlite3.complete_statement(joined):
            stripped = joined.strip()
            if stripped:
                statements.append(stripped)
            buf = []
    leftover = "\n".join(buf).strip()
    if leftover:
        statements.append(leftover)
    return statements
