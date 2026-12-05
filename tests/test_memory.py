"""Unit tests for OpenClaw-style Markdown workspace memory and SQLite FTS5 search."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from agy_bot.config import MemoryConfig
from agy_bot.db import Database
from agy_bot.memory import MemoryStore, sanitize_fts_query


async def test_init_workspace_creates_templates_without_overwriting(tmp_path: Path) -> None:
    db = Database(tmp_path / "data" / "bot.db")
    await db.initialize()
    store = MemoryStore(tmp_path / "workspace", db, MemoryConfig())

    created = store.init_workspace()
    assert len(created) == 4
    assert (tmp_path / "workspace" / "memory").is_dir()
    assert (tmp_path / "workspace" / ".attachments").is_dir()

    # Edit USER.md and re-run init_workspace — existing file must be preserved.
    user_md = tmp_path / "workspace" / "USER.md"
    user_md.write_text("# Custom Ian Profile\n", encoding="utf-8")
    created_again = store.init_workspace()
    assert created_again == []
    assert user_md.read_text(encoding="utf-8") == "# Custom Ian Profile\n"


async def test_append_daily_note_and_fts_indexing_and_pruning(tmp_path: Path) -> None:
    db = Database(tmp_path / "data" / "bot.db")
    await db.initialize()
    store = MemoryStore(tmp_path / "workspace", db, MemoryConfig())
    store.init_workspace()

    # Attachment files must never be indexed into FTS5.
    (tmp_path / "workspace" / ".attachments" / "ignored.md").write_text(
        "superuniqueattachmenttoken", encoding="utf-8"
    )

    note_path = store.append_daily_note(
        "Decided to use Gmail IMAP IDLE for sub-second push",
        note_date=date(2026, 12, 4),
    )
    assert note_path.name == "2026-12-04.md"

    hits = await store.search("IMAP IDLE push")
    assert any(h.path == "memory/2026-12-04.md" for h in hits)
    assert await store.search("superuniqueattachmenttoken") == []

    # Same-second modification with changed size must trigger re-index.
    store.append_daily_note("Also enabled Slack App Home modals", note_date=date(2026, 12, 4))
    hits2 = await store.search("modals")
    assert any(h.path == "memory/2026-12-04.md" for h in hits2)

    # Deleting file must prune ghost rows from FTS5.
    note_path.unlink()
    assert await store.search("IMAP IDLE") == []


async def test_fts_query_sanitizer_handles_adversarial_inputs(tmp_path: Path) -> None:
    db = Database(tmp_path / "data" / "bot.db")
    await db.initialize()
    store = MemoryStore(tmp_path / "workspace", db, MemoryConfig())
    store.init_workspace()

    adversarial = [
        "",
        "---",
        'foo"bar OR NOT (baz:123) NEAR/5 *',
        "https://example.com/path?a=1&b=2#frag",
        "c++ / rust-lang (2026)",
    ]
    for q in adversarial:
        # Must never raise sqlite3.OperationalError.
        await store.search(q)

    assert sanitize_fts_query("OR NOT -hello:world") == '"OR" OR "NOT" OR "hello" OR "world"'


async def test_bootstrap_context_enforces_budgets_and_includes_recall(tmp_path: Path) -> None:
    db = Database(tmp_path / "data" / "bot.db")
    await db.initialize()
    cfg = MemoryConfig(max_chars_per_file=500, max_total_bootstrap_chars=1200)
    store = MemoryStore(tmp_path / "workspace", db, cfg)
    store.init_workspace()

    # Large MEMORY.md should be truncated cleanly.
    (tmp_path / "workspace" / "MEMORY.md").write_text("X" * 2000, encoding="utf-8")
    # Older note outside today/yesterday should appear via FTS5 recall.
    store.append_daily_note(
        "Quarterly dentist appointment at Downtown Clinic", note_date=date(2026, 11, 1)
    )

    ctx = await store.build_bootstrap_context("dentist clinic", today=date(2026, 12, 4))
    assert "...[truncated]" in ctx
    assert "### SOUL.md" in ctx
    assert len(ctx) <= cfg.max_total_bootstrap_chars + 100  # small section separator margin


async def test_save_editable_file_optimistic_concurrency_and_reindex(tmp_path: Path) -> None:
    db = Database(tmp_path / "data" / "bot.db")
    await db.initialize()
    store = MemoryStore(tmp_path / "workspace", db, MemoryConfig())
    store.init_workspace()

    _, mtime_ns = store.read_editable_file("MEMORY.md")
    new_mtime = await store.save_editable_file(
        "MEMORY.md", "# Memory\n\nFavorite coffee is cortado.\n", expected_mtime_ns=mtime_ns
    )
    assert new_mtime > 0

    hits = await store.search("cortado")
    assert any(h.path == "MEMORY.md" for h in hits)

    # Saving with stale mtime_ns must raise FileExistsError rather than silently clobbering.
    with pytest.raises(FileExistsError, match="changed on disk"):
        await store.save_editable_file(
            "MEMORY.md", "stale overwrite", expected_mtime_ns=mtime_ns - 1
        )
