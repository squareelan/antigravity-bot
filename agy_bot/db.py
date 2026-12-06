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
    ) -> SessionRecord:
        now = _utc_now()

        def _op() -> SessionRecord:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO sessions(
                        context_key, session_id, channel_id, thread_ts, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(context_key) DO UPDATE SET
                        session_id = excluded.session_id,
                        channel_id = excluded.channel_id,
                        thread_ts = excluded.thread_ts,
                        updated_at = excluded.updated_at
                    """,
                    (context_key, session_id, channel_id, thread_ts, now, now),
                )
                row = conn.execute(
                    "SELECT * FROM sessions WHERE context_key = ?", (context_key,)
                ).fetchone()
                conn.execute("COMMIT")
                return SessionRecord(**dict(row))
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        async with self._write_lock:
            return await asyncio.to_thread(_op)

    async def get_session(self, context_key: str) -> SessionRecord | None:
        def _op() -> SessionRecord | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM sessions WHERE context_key = ?", (context_key,)
                ).fetchone()
                return SessionRecord(**dict(row)) if row else None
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
                return [SessionRecord(**dict(r)) for r in rows]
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
                return [SessionRecord(**dict(r)) for r in rows]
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
    ) -> int:
        now = _utc_now()

        def _op() -> int:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    INSERT INTO approvals(
                        session_id, tool_name, tool_summary, decision, decided_by, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (session_id, tool_name, tool_summary, decision, decided_by, now),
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
                return [ApprovalRecord(**dict(r)) for r in rows]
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
