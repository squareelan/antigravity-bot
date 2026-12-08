"""Unit tests for SlackFeedbackController: proactive alert feedback & Tier 3 suggestion cards."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

from agy_bot.assistant import AssistantService
from agy_bot.config import AssistantConfig, MemoryConfig
from agy_bot.db import Database
from agy_bot.memory import MemoryStore
from agy_bot.slack_feedback import (
    MAX_SECTION_TEXT_CHARS,
    SlackFeedbackController,
)


async def _make_feedback_stack(tmp_path: Path):
    db = Database(tmp_path / "data" / "bot.db")
    await db.initialize()
    memory = MemoryStore(tmp_path / "workspace", db, MemoryConfig())
    memory.init_workspace()
    assistant = AssistantService(db=db, memory=memory, config=AssistantConfig())
    await assistant.load_caches()
    client = AsyncMock()
    ts_counter = [100]

    async def _post_msg(**kwargs):
        ts_counter[0] += 1
        return {"ok": True, "ts": f"{ts_counter[0]}.0001"}

    client.chat_postMessage.side_effect = _post_msg
    client.chat_update.return_value = {"ok": True}

    fb = SlackFeedbackController(
        allowed_user_ids={"U_ADMIN"},
        db=db,
        assistant=assistant,
        get_client=lambda: client,
        resolve_channel=AsyncMock(return_value="D_ADMIN"),
        static_vip_senders=lambda: ("boss@acme.com",),
    )
    return fb, db, assistant, client


async def test_proactive_alert_chunking_persistence_across_restart_and_transitions(
    tmp_path: Path,
) -> None:
    fb, db, assistant, client = await _make_feedback_stack(tmp_path)

    # 1. Long proactive alert (>2900 chars) splits cleanly into <=2900-char section blocks,
    #    attaching buttons ONLY on the final chunk, and persists `alert_cards`!
    long_text = ("Important update paragraph.\n\n" * 160).strip()
    assert len(long_text) > MAX_SECTION_TEXT_CHARS
    ch, root_ts, alert_id = await fb.post_proactive_alert(
        event_kind="email.received",
        text=long_text,
        sender="Boss <boss@acme.com>",
        sender_addr="boss@acme.com",
        subject="Q4 Review",
    )
    assert ch == "D_ADMIN" and root_ts and alert_id
    calls = client.chat_postMessage.call_args_list
    assert len(calls) >= 2
    for idx, c in enumerate(calls):
        blocks = c.kwargs["blocks"]
        section = next(b for b in blocks if b["type"] == "section")
        assert len(section["text"]["text"]) <= MAX_SECTION_TEXT_CHARS
        assert c.kwargs["text"]  # plain-text fallback required!
        has_actions = any(b["type"] == "actions" for b in blocks)
        assert has_actions is (idx == len(calls) - 1)
    # Final chunk has Useful, Too noisy, AND Mute sender (valid email).
    final_actions = next(b for b in calls[-1].kwargs["blocks"] if b["type"] == "actions")
    labels = [e["text"]["text"] for e in final_actions["elements"]]
    assert labels == ["Useful", "Too noisy", "Mute sender"]

    # Verify persisted alert_cards row has message_ts == final chunk ts, root_ts == first ts,
    # and non-empty created_at!
    card = await db.get_alert_card(alert_id)
    assert card is not None
    assert card.root_ts == root_ts
    assert card.message_ts != card.root_ts
    assert card.created_at

    # Whitespace-only non-email alert posts zero messages (never sends invalid empty section).
    post_count_before = client.chat_postMessage.call_count
    _, empty_ts, empty_id = await fb.post_proactive_alert(
        event_kind="schedule.heartbeat", text="   \n  "
    )
    assert empty_ts == "" and empty_id == ""
    assert client.chat_postMessage.call_count == post_count_before

    # Non-email alert (invalid/empty sender_addr) omits Mute sender button!
    _, _, hb_alert_id = await fb.post_proactive_alert(
        event_kind="schedule.heartbeat",
        text="Brief heartbeat alert",
        sender_addr="not-an-email",
        job_id="heartbeat",
    )
    hb_blocks = client.chat_postMessage.call_args.kwargs["blocks"]
    hb_actions = next(b for b in hb_blocks if b["type"] == "actions")
    assert [e["text"]["text"] for e in hb_actions["elements"]] == ["Useful", "Too noisy"]

    # 2. Simulate daemon restart (brand-new SlackFeedbackController instance reading SQLite)!
    fb2 = SlackFeedbackController(
        allowed_user_ids={"U_ADMIN"},
        db=db,
        assistant=assistant,
        get_client=lambda: client,
        resolve_channel=AsyncMock(return_value="D_ADMIN"),
        static_vip_senders=lambda: ("boss@acme.com",),
    )

    # Unauthorized click is ignored cleanly.
    await fb2.handle_alert_noisy(
        {"user": {"id": "U_OTHER"}, "actions": [{"value": alert_id}]}, client
    )
    assert client.chat_update.call_count == 0

    # Admin clicks "Too noisy" -> keeps "Mute sender" button!
    await fb2.handle_alert_noisy(
        {
            "user": {"id": "U_ADMIN"},
            "actions": [{"value": alert_id}],
            "message": {"text": "Q4 Review body"},
        },
        client,
    )
    upd1_blocks = client.chat_update.call_args.kwargs["blocks"]
    upd1_actions = next(b for b in upd1_blocks if b["type"] == "actions")
    assert [e["text"]["text"] for e in upd1_actions["elements"]] == ["Mute sender"]

    # Admin clicks "Mute sender" concurrently (double-click race) -> strictly 1 mute audit entry!
    import asyncio

    await asyncio.gather(
        fb2.handle_alert_mute(
            {
                "user": {"id": "U_ADMIN"},
                "actions": [{"value": alert_id}],
                "message": {"text": "Q4 Review body"},
            },
            client,
        ),
        fb2.handle_alert_mute(
            {
                "user": {"id": "U_ADMIN"},
                "actions": [{"value": alert_id}],
                "message": {"text": "Q4 Review body"},
            },
            client,
        ),
    )
    mutes, _ = assistant.get_email_filter_overrides()
    assert "boss@acme.com" in mutes
    mute_audits = [
        a for a in await assistant.list_recent_changes(limit=10) if a.target_type == "email_filter"
    ]
    assert len(mute_audits) == 1
    upd2_json = json.dumps(client.chat_update.call_args.kwargs["blocks"])
    assert "vip_senders" in upd2_json
    assert "Undo mute" in upd2_json

    # Stale "Useful" click after Mute MUST NOT clobber muted status or write contradicting rating!
    await fb2.handle_alert_useful(
        {
            "user": {"id": "U_ADMIN"},
            "actions": [{"value": alert_id}],
            "message": {"text": "Q4 Review body"},
        },
        client,
    )
    card_still_muted = await db.get_alert_card(alert_id)
    assert card_still_muted is not None and card_still_muted.status == "muted"
    assert "Undo mute" in json.dumps(client.chat_update.call_args.kwargs["blocks"])

    # Admin clicks "Undo mute" -> reverts mute cleanly!
    await fb2.handle_alert_undo_mute(
        {
            "user": {"id": "U_ADMIN"},
            "actions": [{"value": alert_id}],
            "message": {"text": "Q4 Review body"},
        },
        client,
    )
    mutes_after, _ = assistant.get_email_filter_overrides()
    assert "boss@acme.com" not in mutes_after

    # Stale "Mute sender" click after Undo mute MUST NOT re-mute!
    await fb2.handle_alert_mute(
        {
            "user": {"id": "U_ADMIN"},
            "actions": [{"value": alert_id}],
            "message": {"text": "Q4 Review body"},
        },
        client,
    )
    mutes_after_stale, _ = assistant.get_email_filter_overrides()
    assert "boss@acme.com" not in mutes_after_stale

    # "Useful" click on heartbeat alert removes all buttons cleanly.
    await fb2.handle_alert_useful(
        {
            "user": {"id": "U_ADMIN"},
            "actions": [{"value": hb_alert_id}],
            "message": {"text": "Heartbeat body"},
        },
        client,
    )
    upd_hb_blocks = client.chat_update.call_args.kwargs["blocks"]
    assert not any(b["type"] == "actions" for b in upd_hb_blocks)


async def test_suggestion_cards_cap_at_5_and_sync_ignoring_message_not_found(
    tmp_path: Path,
) -> None:
    fb, db, assistant, client = await _make_feedback_stack(tmp_path)

    sugs = []
    for i in range(7):
        s = await assistant.stage_suggestion(
            kind="priority",
            signature=f"pri:cap:{i}",
            title=f"Priority {i}",
            detail=f"Detail {i}",
            provenance="email_alert",
            payload={"rank": "P1", "title": f"Priority {i}"},
        )
        assert s is not None
        sugs.append(s)

    posted = await fb.post_suggestion_cards(sugs)
    assert posted == 5

    # Approve via DM button updates DM card and creates priority!
    s0 = sugs[0]
    await fb.handle_suggestion_approve(
        {"user": {"id": "U_ADMIN"}, "actions": [{"value": s0.id}]}, client
    )
    assert any(p.title == "Priority 0" for p in await assistant.list_priorities())
    assert client.chat_update.call_count == 1

    # Syncing when Slack returns message_not_found MUST succeed gracefully without raising!
    client.chat_update.side_effect = RuntimeError("Slack API error: message_not_found")
    ok, _ = await fb.resolve_suggestion_and_sync(sugs[1].id, action="dismiss", client=client)
    assert ok is True
    row1 = await db.get_suggestion(sugs[1].id)
    assert row1 is not None and row1.status == "dismissed"

    # Pre-validation failure keeps DM card Approve/Dismiss buttons intact while showing error!
    client.chat_update.side_effect = None
    client.chat_update.return_value = {"ok": True}
    bad_sug = await assistant.stage_suggestion(
        kind="policy_file",
        signature="pol:bad:match",
        title="Patch USER.md",
        detail="Missing target",
        provenance="test",
        payload={
            "filename": "USER.md",
            "mode": "replace_text",
            "old_text": "NONEXISTENT_SNIPPET",
            "new_text": "replacement",
        },
    )
    assert bad_sug is not None
    await fb.post_suggestion_cards([bad_sug])
    ok_bad, msg_bad = await fb.resolve_suggestion_and_sync(
        bad_sug.id, action="approve", client=client
    )
    assert ok_bad is False and "no longer matches" in msg_bad.lower()
    updated_blocks = client.chat_update.call_args.kwargs["blocks"]
    assert any(b["type"] == "actions" for b in updated_blocks)
    assert any(b["type"] == "context" for b in updated_blocks)


async def test_post_proactive_alert_honors_explicit_target_channel_id(tmp_path: Path) -> None:
    fb, _, _, client = await _make_feedback_stack(tmp_path)
    ch, ts, _ = await fb.post_proactive_alert(
        event_kind="schedule.cron",
        text="Pre-market stock brief",
        job_id="stock_pre_market",
        channel_id="C_INVESTING",
    )
    assert ch == "C_INVESTING"
    assert ts == "101.0001"
    assert client.chat_postMessage.call_args.kwargs["channel"] == "C_INVESTING"
