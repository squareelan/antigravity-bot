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


async def test_shared_surface_returns_empty_and_managed_memory_preserves_edits(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "data" / "bot.db")
    await db.initialize()
    store = MemoryStore(tmp_path / "workspace", db, MemoryConfig())
    store.init_workspace()

    # Shared surface must return empty context!
    assert (
        await store.build_bootstrap_context(
            "anything",
            assistant_snapshot="### Active Priorities\n- [P0] Secret",
            is_private_admin_surface=False,
        )
        == ""
    )

    # Lossless managed section sync preserves manual edits outside AND inside managed markers.
    sha1 = await store.sync_managed_memory_section("- **doctor**: Alex Kim")
    assert sha1
    mem_path = tmp_path / "workspace" / "MEMORY.md"
    assert "Alex Kim" in mem_path.read_text(encoding="utf-8")

    # Simulate manual edit inside managed block on disk.
    raw = mem_path.read_text(encoding="utf-8").replace("Alex Kim", "Alex Kim (manual phone 555)")
    mem_path.write_text(raw, encoding="utf-8")

    sha2 = await store.sync_managed_memory_section(
        "- **doctor**: Alex Kim\n- **coffee**: Cortado", expected_prev_sha256=sha1
    )
    assert sha2
    final = mem_path.read_text(encoding="utf-8")
    assert "Manual Notes (Preserved)" in final
    assert "manual phone 555" in final
    assert "Cortado" in final

    # Deterministic policy file patch & state-matched restore.
    before, after, after_sha = await store.apply_policy_file_patch(
        "USER.md", mode="append_rule", text="Keep briefings to 5 bullets"
    )
    assert "Keep briefings to 5 bullets" in after
    await store.restore_policy_file("USER.md", expected_sha256=after_sha, before_text=before)
    assert (tmp_path / "workspace" / "USER.md").read_text(encoding="utf-8") == before

    with pytest.raises(ValueError, match="restricted"):
        await store.apply_policy_file_patch("MEMORY.md", mode="append_rule", text="nope")


async def test_policy_file_replace_text_conflict_and_nested_marker_sanitization(
    tmp_path: Path,
) -> None:
    from agy_bot.memory import MANAGED_MEMORY_END, MANAGED_MEMORY_START, sanitize_managed_entry

    # Nested marker smuggling must be completely stripped via fixed-point loop.
    smuggled = (
        f"before <!-- OLLIE_MAN<!-- OLLIE_MANAGED_END -->AGED_END --> "
        f"{MANAGED_MEMORY_START} after"
    )
    cleaned = sanitize_managed_entry(smuggled)
    assert MANAGED_MEMORY_START not in cleaned
    assert MANAGED_MEMORY_END not in cleaned
    assert "before" in cleaned and "after" in cleaned

    db = Database(tmp_path / "data" / "bot.db")
    await db.initialize()
    store = MemoryStore(tmp_path / "workspace", db, MemoryConfig())
    store.init_workspace()

    # Deterministic replace_text patch + state-matched conflict on restore.
    soul_path = tmp_path / "workspace" / "SOUL.md"
    soul_path.write_text("# Soul\n\nRule A: keep it brief.\nRule B: be kind.\n", encoding="utf-8")
    before, after, after_sha = await store.apply_policy_file_patch(
        "SOUL.md",
        mode="replace_text",
        old_text="Rule A: keep it brief.",
        new_text="Rule A: keep briefings under 5 bullets.",
    )
    assert "under 5 bullets" in after
    # Duplicate/missing snippet fails cleanly.
    with pytest.raises(ValueError, match="exact single match"):
        await store.apply_policy_file_patch(
            "SOUL.md", mode="replace_text", old_text="nonexistent", new_text="x"
        )

    # Concurrent manual edit prevents restore (FileExistsError conflict).
    soul_path.write_text(after + "\nManual edit.\n", encoding="utf-8")
    with pytest.raises(FileExistsError, match="modified after"):
        await store.restore_policy_file("SOUL.md", expected_sha256=after_sha, before_text=before)

    # Restoring when SHA matches succeeds cleanly.
    soul_path.write_text(after, encoding="utf-8")
    await store.restore_policy_file("SOUL.md", expected_sha256=after_sha, before_text=before)
    assert soul_path.read_text(encoding="utf-8") == before
