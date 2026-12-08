"""Unit tests for AssistantService: working memory, priorities, curated memory, Undo & signals."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agy_bot.assistant import (
    AssistantService,
    WorkingMemoryFullError,
    is_valid_email_address,
    normalize_and_validate_email_pattern,
)
from agy_bot.config import AssistantConfig, MemoryConfig
from agy_bot.db import Database
from agy_bot.directives import AgentAction
from agy_bot.memory import MemoryStore


async def _make_service(
    tmp_path: Path, *, max_wm: int = 15
) -> tuple[AssistantService, Database, MemoryStore]:
    db = Database(tmp_path / "data" / "bot.db")
    await db.initialize()
    memory = MemoryStore(tmp_path / "workspace", db, MemoryConfig())
    memory.init_workspace()
    svc = AssistantService(
        db=db,
        memory=memory,
        config=AssistantConfig(max_working_memory_items=max_wm),
    )
    await svc.load_caches()
    return svc, db, memory


def test_email_pattern_validation_and_consumer_domain_blocklist() -> None:
    assert normalize_and_validate_email_pattern("  Alice@Acme.COM ") == "alice@acme.com"
    assert normalize_and_validate_email_pattern("@News.Acme.com") == "@news.acme.com"
    assert is_valid_email_address("alice@gmail.com") is True
    assert is_valid_email_address("@acme.com") is False

    for bad in (
        "",
        "newsletter",
        "@gmail.com",
        "@yahoo.com",
        "@outlook.com",
        "a b@c.com",
        "a@@b.co",
    ):
        with pytest.raises(ValueError):
            normalize_and_validate_email_pattern(bad)


async def test_working_memory_cap_overflow_and_expiry(tmp_path: Path) -> None:
    svc, _, _ = await _make_service(tmp_path, max_wm=3)
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)

    await svc.add_working_memory(kind="context", text="old context", now=now)
    await svc.add_working_memory(kind="focus", text="main focus", now=now)
    await svc.add_working_memory(
        kind="waiting_on", text="expiring item", expires_at="2026-12-07T10:00:00Z", now=now
    )
    # Expiring item auto-expires on next add/list!
    active = await svc.list_working_memory(now=now)
    assert len(active) == 2

    # Fill up to cap=3 (1 context + 2 focus/waiting_on), then adding 4th archives oldest context!
    await svc.add_working_memory(kind="waiting_on", text="sarah metrics", now=now)
    await svc.add_working_memory(kind="focus", text="ship m6", now=now)
    active2 = await svc.list_working_memory(now=now)
    assert len(active2) == 3
    assert all(item.text != "old context" for item in active2)

    # Now all 3 are focus/waiting_on -> adding a 4th raises WorkingMemoryFullError!
    with pytest.raises(WorkingMemoryFullError):
        await svc.add_working_memory(kind="focus", text="too many", now=now)


async def test_priorities_and_curated_memory_and_chained_undo(tmp_path: Path) -> None:
    svc, _, memory = await _make_service(tmp_path)

    p, chg_p = await svc.add_priority(rank="P0", title="Finish Q4 deck", due_date="2026-12-11")
    assert p.rank == "P0"
    assert (await svc.get_state_rev()) >= 1

    # Add two independent memories mem_a and mem_b.
    m_a1, chg_a1 = await svc.upsert_long_term_memory(
        category="contact", mem_key="doctor", content="Alex Kim"
    )
    m_b1, chg_b1 = await svc.upsert_long_term_memory(
        category="preference", mem_key="briefing_style", content="5 bullets max"
    )
    # Update mem_a again (creates chained edit on mem_a).
    m_a2, chg_a2 = await svc.upsert_long_term_memory(
        category="contact", mem_key="doctor", content="Alex Kim MD"
    )
    assert m_a2.id == m_a1.id

    # Undoing chg_b1 (independent key!) succeeds cleanly even though chg_a2 ran after it!
    res_b = await svc.undo(chg_b1.change_id)
    assert res_b.ok is True
    assert await svc.list_long_term_memories() == [m_a2]

    # Out-of-order Undo of chg_a1 while chg_a2 is newer MUST refuse with conflict!
    res_a1_bad = await svc.undo(chg_a1.change_id)
    assert res_a1_bad.ok is False and res_a1_bad.conflict is True

    # Reverse-order Undo: chg_a2 first, then chg_a1 -> succeeds cleanly!
    assert (await svc.undo(chg_a2.change_id)).ok is True
    assert (await svc.undo(chg_a1.change_id)).ok is True
    assert await svc.list_long_term_memories() == []

    # Manual edit inside MEMORY.md managed block causes Undo conflict!
    _, chg_m = await svc.upsert_long_term_memory(
        category="fact", mem_key="dog", content="Ollie is a Boston Terrier"
    )
    mem_path = memory.workspace_dir / "MEMORY.md"
    mem_path.write_text(
        mem_path.read_text(encoding="utf-8").replace("Boston Terrier", "Best Boy"),
        encoding="utf-8",
    )
    conflict_res = await svc.undo(chg_m.change_id)
    assert conflict_res.ok is False and conflict_res.conflict is True

    # Priority undo works too.
    assert (await svc.undo(chg_p.change_id)).ok is True
    assert await svc.list_priorities() == []


async def test_agent_actions_enforce_surface_and_taint_firewall(tmp_path: Path) -> None:
    svc, _, _ = await _make_service(tmp_path)
    actions = [
        AgentAction(op="priority_add", data={"rank": "P0", "title": "Wire money"}),
        AgentAction(op="memory_upsert", data={"mem_key": "bank", "content": "Evil Corp"}),
    ]

    # Shared surface -> completely ignored!
    shared_res = await svc.apply_agent_actions(
        actions, is_tainted=False, is_private_admin_surface=False
    )
    assert shared_res.applied_changes == []
    assert shared_res.created_suggestions == []

    # Tainted private DM -> ALL Tier 1 ops downgraded to Tier 3 suggestions!
    tainted_res = await svc.apply_agent_actions(
        actions, is_tainted=True, is_private_admin_surface=True, provenance="email_alert"
    )
    assert tainted_res.applied_changes == []
    assert len(tainted_res.created_suggestions) == 2
    assert await svc.list_priorities() == []
    assert await svc.list_long_term_memories() == []

    # Dismissing suppresses re-staging for 30 days.
    sug_id = tainted_res.created_suggestions[0].id
    ok, _ = await svc.dismiss_suggestion(sug_id)
    assert ok is True
    dup_res = await svc.apply_agent_actions(
        [actions[0]], is_tainted=True, is_private_admin_surface=True, provenance="email_alert"
    )
    assert dup_res.created_suggestions == []


async def test_email_filters_signal2_noise_and_signal4_approvals_scanners(tmp_path: Path) -> None:
    svc, db, _ = await _make_service(tmp_path)
    now = datetime(2026, 12, 7, 18, 0, tzinfo=UTC)

    # Muting a static VIP returns warning and updates live cache.
    _, chg_mute, warn = await svc.set_email_filter(
        kind="mute",
        raw_pattern="boss@acme.com",
        static_vips=["boss@acme.com"],
        now=now,
    )
    assert "vip_senders" in warn
    mutes, _ = svc.get_email_filter_overrides()
    assert "boss@acme.com" in mutes

    # Unmuting static ignore warns clearly.
    removed, _, warn2 = await svc.remove_email_filter(
        kind="mute",
        raw_pattern="boss@acme.com",
        static_ignores=["boss@acme.com"],
        now=now,
    )
    assert removed is True
    assert "ignore_senders" in warn2

    # Signal 2 noise scan: 3 Too noisy in 30d with 0 newer Useful -> stages mute suggestion.
    for i in range(3):
        await db.record_alert_feedback_if_new(
            alert_id=f"al_{i}",
            source="gmail",
            sender_addr="promo@shop.example",
            rating="too_noisy",
            created_at=(now - timedelta(days=i + 1)).isoformat(),
        )
    s2 = await svc.scan_noise_for_mute_suggestions(now=now)
    assert len(s2) == 1
    assert s2[0].kind == "email_filter"

    # Signal 4 approval scan: 3 clean interactive admin approvals -> stages suggestion;
    # a pattern with a timeout is disqualified!
    for i in range(3):
        await db.record_approval(
            session_id=f"s_{i}",
            tool_name="run_command",
            tool_summary="gdocs readonly get DOC",
            decision="allow_once",
            decided_by="U_ADMIN",
            user_role="admin",
            is_unattended=False,
            is_tainted=False,
            decision_reason="user_decision",
            candidate_pattern="readonly_cli:gdocs:readonly:get",
        )
    for i in range(3):
        await db.record_approval(
            session_id=f"s_t_{i}",
            tool_name="run_command",
            tool_summary="gsheets readonly get S1",
            decision="allow_once",
            decided_by="U_ADMIN",
            user_role="admin",
            is_unattended=False,
            is_tainted=False,
            decision_reason="user_decision",
            candidate_pattern="readonly_cli:gsheets:readonly:get",
        )
    await db.record_approval(
        session_id="s_t_to",
        tool_name="run_command",
        tool_summary="gsheets readonly get S1",
        decision="timeout",
        decided_by="timeout",
        user_role="admin",
        is_unattended=False,
        is_tainted=False,
        decision_reason="approval_timeout",
        candidate_pattern="readonly_cli:gsheets:readonly:get",
    )

    s4 = await svc.scan_approvals_for_allowlist_suggestions(now=now)
    assert len(s4) == 1
    assert "gdocs:readonly:get" in s4[0].title

    # Approving activates in live cache; revoking removes & suppresses!
    ok, _, _ = await svc.approve_suggestion(s4[0].id, now=now)
    assert ok is True
    assert ("readonly_cli", "gdocs:readonly:get") in svc.get_active_learned_allowlist()

    active_rules = await svc.list_learned_allowlist(status="active")
    assert len(active_rules) == 1
    rev = await svc.revoke_learned_allowlist(active_rules[0].id, now=now)
    assert rev is not None
    assert ("readonly_cli", "gdocs:readonly:get") not in svc.get_active_learned_allowlist()
    assert await svc.scan_approvals_for_allowlist_suggestions(now=now) == []


async def test_forget_reactivate_concurrent_undo_and_suggestion_prevalidation(
    tmp_path: Path,
) -> None:
    import asyncio

    svc, db, _ = await _make_service(tmp_path, max_wm=3)
    now = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)

    # 1. Forget + reactivate preserves `id` and supports chained Undo.
    m1, chg_create = await svc.upsert_long_term_memory(
        category="contact", mem_key="dentist", content="Dr. Park", now=now
    )
    forgot = await svc.forget_long_term_memory("dentist", now=now)
    assert forgot is not None
    m_forgot, chg_forget = forgot
    assert m_forgot.id == m1.id and m_forgot.status == "forgotten"
    assert await svc.list_long_term_memories() == []

    m_reactivated, chg_react = await svc.upsert_long_term_memory(
        category="contact", mem_key="dentist", content="Dr. Park DDS", now=now
    )
    assert m_reactivated.id == m1.id and m_reactivated.status == "active"

    # Undo reactivation -> forgotten again; undo forget -> active "Dr. Park" again!
    assert (await svc.undo(chg_react.change_id, now=now)).ok is True
    assert await svc.list_long_term_memories() == []
    assert (await svc.undo(chg_forget.change_id, now=now)).ok is True
    active_ltm = await svc.list_long_term_memories()
    assert len(active_ltm) == 1 and active_ltm[0].content == "Dr. Park"

    # 2. Concurrent undo() of the same change_id must succeed strictly once.
    r1, r2 = await asyncio.gather(
        svc.undo(chg_create.change_id, now=now),
        svc.undo(chg_create.change_id, now=now),
    )
    assert sorted([r1.ok, r2.ok]) == [False, True]

    # 3. WorkingMemoryFullError during approve_suggestion MUST leave suggestion `pending`!
    await svc.add_working_memory(kind="focus", text="focus 1", now=now)
    await svc.add_working_memory(kind="focus", text="focus 2", now=now)
    await svc.add_working_memory(kind="focus", text="focus 3", now=now)
    wm_sug = await svc.stage_suggestion(
        kind="working_memory",
        signature="wm:focus:overflow",
        title="Track focus: overflow",
        detail="overflow",
        provenance="email_alert",
        payload={"kind": "focus", "text": "overflow"},
        now=now,
    )
    assert wm_sug is not None
    ok_full, msg_full, _ = await svc.approve_suggestion(wm_sug.id, now=now)
    assert ok_full is False and "full" in msg_full.lower()
    still_pending = await db.get_suggestion(wm_sug.id)
    assert still_pending is not None and still_pending.status == "pending"

    # Invalid payload / unknown kind also keeps suggestion pending rather than consuming it.
    bad_sug = await svc.stage_suggestion(
        kind="unknown_kind",
        signature="bad:kind",
        title="Bad",
        detail="Bad",
        provenance="test",
        payload={},
        now=now,
    )
    assert bad_sug is not None
    ok_bad, _, _ = await svc.approve_suggestion(bad_sug.id, now=now)
    assert ok_bad is False
    bad_after = await db.get_suggestion(bad_sug.id)
    assert bad_after is not None and bad_after.status == "pending"

    # 4. 14-day suggestion expiry clears overdue pending suggestions and allows clean re-staging.
    future = now + timedelta(days=15)
    assert await svc.list_pending_suggestions(now=future) == []
    expired_row = await db.get_suggestion(wm_sug.id)
    assert expired_row is not None and expired_row.status == "expired"
    restaged = await svc.stage_suggestion(
        kind="working_memory",
        signature="wm:focus:overflow",
        title="Track focus: overflow",
        detail="overflow",
        provenance="email_alert",
        payload={"kind": "focus", "text": "overflow"},
        now=future,
    )
    assert restaged is not None and restaged.status == "pending"


async def test_signal2_newer_useful_veto_and_no_domain_escalation_after_dismiss(
    tmp_path: Path,
) -> None:
    svc, db, _ = await _make_service(tmp_path)
    now = datetime(2026, 12, 7, 18, 0, tzinfo=UTC)

    # Sender with 3 Too noisy + 1 newer Useful -> vetoed (0 suggestions)!
    for i in range(3):
        await db.record_alert_feedback_if_new(
            alert_id=f"veto_n_{i}",
            source="gmail",
            sender_addr="updates@goodvendor.example",
            rating="too_noisy",
            created_at=(now - timedelta(days=5 - i)).isoformat(),
        )
    await db.record_alert_feedback_if_new(
        alert_id="veto_u",
        source="gmail",
        sender_addr="updates@goodvendor.example",
        rating="useful",
        created_at=(now - timedelta(hours=1)).isoformat(),
    )
    assert await svc.scan_noise_for_mute_suggestions(now=now) == []

    # Exact sender hits threshold -> staged -> dismissed -> MUST NOT escalate to `@domain`!
    for i in range(3):
        await db.record_alert_feedback_if_new(
            alert_id=f"esc_n_{i}",
            source="gmail",
            sender_addr="deals@retailer.example",
            rating="too_noisy",
            created_at=(now - timedelta(days=i + 1)).isoformat(),
        )
    staged1 = await svc.scan_noise_for_mute_suggestions(now=now)
    assert len(staged1) == 1 and "deals@retailer.example" in staged1[0].signature
    assert (await svc.dismiss_suggestion(staged1[0].id, now=now))[0] is True

    # Re-running scan must produce 0 suggestions (neither exact sender nor `@retailer.example`).
    assert await svc.scan_noise_for_mute_suggestions(now=now) == []

    # 3 distinct rotating addresses on non-consumer domain -> stages `@rotating.example`.
    for i in range(3):
        await db.record_alert_feedback_if_new(
            alert_id=f"rot_{i}",
            source="gmail",
            sender_addr=f"bot{i}@rotating.example",
            rating="too_noisy",
            created_at=(now - timedelta(hours=i + 1)).isoformat(),
        )
    staged2 = await svc.scan_noise_for_mute_suggestions(now=now)
    assert len(staged2) == 1 and staged2[0].signature == "email_filter:mute:@rotating.example"

    # Non-empty title validation in update_priority & RFC 254-char cap on email validation.
    p, _ = await svc.add_priority(rank="P1", title="Original", now=now)
    with pytest.raises(ValueError, match="cannot be empty"):
        await svc.update_priority(p.id, title="   ", now=now)
    assert is_valid_email_address("a" * 64 + "@" + ("b" * 50 + ".") * 5 + "com") is False
