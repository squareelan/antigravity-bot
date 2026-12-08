"""Unit tests for T15: Slack App Home dashboard, restricted view & safe edit modals."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

from agy_bot.config import load_app_config
from agy_bot.core import BotCore
from agy_bot.db import Database
from agy_bot.engine import AgyAcpEngine
from agy_bot.events import GatewayHealth
from agy_bot.memory import MemoryStore
from agy_bot.permissions import PermissionGate
from agy_bot.slack_home import (
    ACTION_EDIT_MEMORY,
    SlackAppHomeController,
    build_edit_modal,
)

FAKE_ACP_SCRIPT = Path(__file__).resolve().parent / "fakes" / "fake_acp.py"


async def _make_home_controller(tmp_path: Path):
    cfg = load_app_config(tmp_path)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()
    memory = MemoryStore(cfg.bot.workspace_dir, db, cfg.bot.memory)
    memory.init_workspace()
    await memory.sync_index()
    perms = PermissionGate(
        config=cfg.bot.permissions,
        workspace_dir=cfg.bot.workspace_dir,
        base_dir=tmp_path,
        db=db,
    )
    engine = AgyAcpEngine(
        config=cfg.bot.agy,
        workspace_dir=cfg.bot.workspace_dir,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
    )
    core = BotCore(config=cfg, db=db, memory=memory, engine=engine, permissions=perms)
    notices: list[str] = []

    async def get_health() -> list[GatewayHealth]:
        return [
            GatewayHealth(name="slack", connected=True, detail="Socket Mode"),
            GatewayHealth(name="gmail", connected=True, detail="IMAP IDLE"),
        ]

    async def notify(msg: str) -> None:
        notices.append(msg)

    controller = SlackAppHomeController(
        allowed_user_ids={"U_IAN"},
        core=core,
        memory=memory,
        db=db,
        get_gateway_health=get_health,
        notify_user=notify,
        resolve_dm_channel=AsyncMock(return_value="D_IAN"),
    )
    return controller, core, memory, db, notices


async def test_app_home_restricts_unauthorized_and_renders_owner_dashboard(tmp_path: Path) -> None:
    controller, core, _, db, _ = await _make_home_controller(tmp_path)
    client = AsyncMock()

    # Non-owner sees only restricted notice (no gateway/run/approval details).
    await controller.publish_home("U_OTHER", client)
    restricted_view = client.views_publish.call_args.kwargs["view"]
    rendered_other = json.dumps(restricted_view)
    assert "private personal assistant" in rendered_other
    assert "MEMORY.md" not in rendered_other

    # Owner sees status, gateways, controls, and recent DB records.
    await db.record_approval(
        session_id="s1",
        tool_name="run_command",
        tool_summary="echo hi",
        decision="allow_once",
        decided_by="U_IAN",
    )
    await controller.publish_home("U_IAN", client)
    owner_view = client.views_publish.call_args.kwargs["view"]
    rendered_owner = json.dumps(owner_view)
    assert "Active" in rendered_owner
    assert "Gmail" in rendered_owner
    assert "Edit MEMORY.md" in rendered_owner
    assert "run_command" in rendered_owner

    # Toggle pause updates core.paused and republishes Home.
    await controller.handle_toggle_pause({"user": {"id": "U_IAN"}}, client)
    assert core.paused is True
    assert "Paused" in json.dumps(client.views_publish.call_args.kwargs["view"])


async def test_modal_edit_reindexes_fts_and_blocks_optimistic_conflict(tmp_path: Path) -> None:
    controller, _, memory, _, notices = await _make_home_controller(tmp_path)
    client = AsyncMock()

    # Open edit modal for MEMORY.md.
    await controller.handle_open_edit_modal(
        {
            "user": {"id": "U_IAN"},
            "trigger_id": "TRIG_1",
            "actions": [{"action_id": ACTION_EDIT_MEMORY}],
        },
        client,
    )
    modal = client.views_open.call_args.kwargs["view"]
    assert modal["submit"]["text"] == "Save changes"
    meta = modal["private_metadata"]

    # Submit updated content -> saved atomically + immediately searchable via FTS5.
    saved = await controller.handle_modal_submission(
        {
            "user": {"id": "U_IAN"},
            "view": {
                "private_metadata": meta,
                "state": {
                    "values": {
                        "content_block": {
                            "content_input": {"value": "# Memory\n\nFavorite matcha is Uji.\n"}
                        }
                    }
                },
            },
        },
        client,
    )
    assert saved is True
    hits = await memory.search("Uji matcha")
    assert any(h.path == "MEMORY.md" for h in hits)

    # Re-submitting with stale private_metadata (old mtime_ns) must NOT clobber disk!
    stale_ok = await controller.handle_modal_submission(
        {
            "user": {"id": "U_IAN"},
            "view": {
                "private_metadata": meta,
                "state": {
                    "values": {
                        "content_block": {"content_input": {"value": "CLOBBERED"}}
                    }
                },
            },
        },
        client,
    )
    assert stale_ok is False
    assert "Uji" in (tmp_path / "workspace" / "MEMORY.md").read_text(encoding="utf-8")
    assert any("changed on disk" in n for n in notices)


async def test_large_file_modal_uses_safe_append_never_truncates(tmp_path: Path) -> None:
    controller, _, memory, _, _ = await _make_home_controller(tmp_path)
    client = AsyncMock()

    big_text = "# Big Memory\n\n" + ("Line of important history.\n" * 200)
    assert len(big_text) > 3000
    (tmp_path / "workspace" / "MEMORY.md").write_text(big_text, encoding="utf-8")
    _, mtime_ns = memory.read_editable_file("MEMORY.md")

    modal = build_edit_modal("MEMORY.md", big_text, mtime_ns)
    assert modal["submit"]["text"] == "Append note"
    meta = json.loads(modal["private_metadata"])
    assert meta["mode"] == "append"

    ok = await controller.handle_modal_submission(
        {
            "user": {"id": "U_IAN"},
            "view": {
                "private_metadata": modal["private_metadata"],
                "state": {
                    "values": {
                        "content_block": {
                            "content_input": {"value": "Brand new appended milestone fact"}
                        }
                    }
                },
            },
        },
        client,
    )
    assert ok is True
    updated = (tmp_path / "workspace" / "MEMORY.md").read_text(encoding="utf-8")
    assert updated.startswith("# Big Memory")
    assert "Brand new appended milestone fact" in updated
    assert len(updated) > len(big_text)


async def test_app_home_m6_assistant_sections_unique_actions_stale_sync_and_modal_rev_bump(
    tmp_path: Path,
) -> None:
    from agy_bot.assistant import AssistantService
    from agy_bot.config import AssistantConfig
    from agy_bot.slack_feedback import SlackFeedbackController

    controller, _, memory, db, _ = await _make_home_controller(tmp_path)
    assistant = AssistantService(db=db, memory=memory, config=AssistantConfig())
    await assistant.load_caches()
    client = AsyncMock()
    client.chat_postMessage.return_value = {"ok": True, "ts": "777.0001"}
    feedback = SlackFeedbackController(
        allowed_user_ids={"U_IAN"},
        db=db,
        assistant=assistant,
        get_client=lambda: client,
        resolve_channel=AsyncMock(return_value="D_IAN"),
    )
    controller.set_assistant(assistant, feedback=feedback)

    # Seed >5 items per section to prove bounded rendering (<=5) and unique action_ids!
    for i in range(7):
        await assistant.add_working_memory(kind="focus", text=f"Focus item {i} " + ("x" * 150))
        await assistant.add_priority(rank="P1", title=f"Priority {i} " + ("y" * 150))
        s = await assistant.stage_suggestion(
            kind="memory",
            signature=f"mem:home:{i}",
            title=f"Mem {i}",
            detail=f"Detail {i} " + ("z" * 150),
            provenance="email_alert",
            payload={"category": "fact", "mem_key": f"k_{i}", "content": f"val_{i}"},
        )
        assert s is not None
        if i == 0:
            await feedback.post_suggestion_cards([s])

    await controller.publish_home("U_IAN", client)
    view = client.views_publish.call_args.kwargs["view"]
    blocks = view["blocks"]
    assert len(blocks) < 100
    for blk in blocks:
        if blk.get("type") == "section":
            assert len(blk["text"]["text"]) <= 3000

    # Verify bounded rendering: <=5 items per section and <=120-char item clipping!
    focus_sec = next(
        b["text"]["text"]
        for b in blocks
        if b.get("type") == "section" and "*Active focus*" in b["text"]["text"]
    )
    assert focus_sec.count("\n• ") == 5
    for line in focus_sec.splitlines()[1:]:
        assert len(line) <= 145 and line.endswith("…")

    pri_sec = next(
        b["text"]["text"]
        for b in blocks
        if b.get("type") == "section" and "*Top priorities*" in b["text"]["text"]
    )
    assert pri_sec.count("\n• ") == 5
    for line in pri_sec.splitlines()[1:]:
        assert len(line) <= 145 and line.endswith("…")

    home_sug_approve_ids = [
        el["action_id"]
        for b in blocks
        if b.get("type") == "actions"
        for el in b.get("elements") or []
        if el["action_id"].startswith("home_sug_approve_")
    ]
    assert len(home_sug_approve_ids) == 5
    home_undo_ids = [
        b["accessory"]["action_id"]
        for b in blocks
        if isinstance(b.get("accessory"), dict)
        and b["accessory"]["action_id"].startswith("home_undo_")
    ]
    assert len(home_undo_ids) == 5

    # Verify all action_ids across the entire Home view are strictly unique!
    action_ids: list[str] = []
    for blk in blocks:
        if blk.get("type") == "actions":
            for el in blk.get("elements") or []:
                action_ids.append(el["action_id"])
        acc = blk.get("accessory")
        if isinstance(acc, dict) and "action_id" in acc:
            action_ids.append(acc["action_id"])
    assert len(action_ids) == len(set(action_ids))

    # Verify register_on_gateway anchored regex dispatch via SlackEventGateway.dispatch_action!
    from agy_bot.config import SlackConfig
    from agy_bot.secrets import InMemorySecretStore
    from agy_bot.slack_gateway import SlackEventGateway

    gw = SlackEventGateway(
        config=SlackConfig(enabled=True, allowed_user_ids=["U_IAN"]),
        secrets=InMemorySecretStore(),
        db=db,
    )
    controller.register_on_gateway(gw)
    feedback.register_on_gateway(gw)

    # Approving suggestion via gateway regex dispatch syncs its DM card AND republishes Home!
    pending = await assistant.list_pending_suggestions(limit=10)
    sug_with_dm = next(s for s in pending if s.dm_message_ts)
    dispatched = await gw.dispatch_action(
        {
            "user": {"id": "U_IAN"},
            "actions": [
                {"action_id": f"home_sug_approve_{sug_with_dm.id}", "value": sug_with_dm.id}
            ],
        },
        client,
    )
    assert dispatched is True
    assert client.chat_update.call_count == 1
    assert any(m.mem_key == "k_0" for m in await assistant.list_long_term_memories())

    # Stale click on already-approved suggestion resolves idempotently and republishes Home!
    pub_before = client.views_publish.call_count
    await controller.handle_home_suggestion_approve(
        {"user": {"id": "U_IAN"}, "actions": [{"value": sug_with_dm.id}]}, client
    )
    assert client.views_publish.call_count == pub_before + 1

    # Unauthorized user clicking Home Undo is ignored!
    recent = await assistant.list_recent_changes(limit=5)
    target_chg = recent[0].change_id
    await controller.handle_home_undo(
        {"user": {"id": "U_OTHER"}, "actions": [{"value": target_chg}]}, client
    )
    assert (await db.get_audit_log(target_chg)).status == "applied"

    # Authorized admin clicking Home Undo reverts change & republishes Home!
    await controller.handle_home_undo(
        {"user": {"id": "U_IAN"}, "actions": [{"value": target_chg}]}, client
    )
    assert (await db.get_audit_log(target_chg)).status == "undone"

    # Modal save bumps state_rev AND curated_memory_rev immediately!
    rev_before = await assistant.get_state_rev()
    cur_before = await assistant.get_curated_memory_rev()
    _, mtime_ns = memory.read_editable_file("USER.md")
    meta = json.dumps({"filename": "USER.md", "mode": "replace", "mtime_ns": mtime_ns})
    saved = await controller.handle_modal_submission(
        {
            "user": {"id": "U_IAN"},
            "view": {
                "private_metadata": meta,
                "state": {
                    "values": {
                        "content_block": {
                            "content_input": {"value": "# User\nUpdated from Home modal.\n"}
                        }
                    }
                },
            },
        },
        client,
    )
    assert saved is True
    assert (await assistant.get_state_rev()) > rev_before
    assert (await assistant.get_curated_memory_rev()) > cur_before
