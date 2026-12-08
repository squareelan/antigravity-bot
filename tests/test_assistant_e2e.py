"""Mid-Execution Blocking Gate 2: Full BotRuntime E2E Journeys A-F & Security Regression Suite.

Exercises full BotRuntime vertical slices (real SQLite v2, real Markdown workspace + FTS5,
real AssistantService, real SlackEventGateway, real SlackFeedbackController, real
SlackAppHomeController, real EventRouter + EmailEventGateway, real ConsolidationRunner,
real PermissionGate, and real stdio JSON-RPC AgyAcpEngine) including simulated daemon restarts
via second fresh BotRuntime instances against the same persistent tmp_path state.
"""

from __future__ import annotations

import json
import logging
import sys
import textwrap
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from agy_bot.browser_broker import BrowserVisitResult, VisitStatus
from agy_bot.config import load_app_config
from agy_bot.db import Database
from agy_bot.email_gateway import build_raw_email_bytes
from agy_bot.events import BotEvent, EventKind, EventPriority, ReplyTarget
from agy_bot.permissions import (
    PermissionDecision,
    PermissionOption,
    PermissionRequest,
    PolicyAction,
)
from agy_bot.router import IncomingEmail
from agy_bot.runtime import BotRuntime
from agy_bot.secrets import InMemorySecretStore, SecretKey
from agy_bot.slack_feedback import MAX_SECTION_TEXT_CHARS

FAKE_ACP_SCRIPT = Path(__file__).resolve().parent / "fakes" / "fake_acp.py"
LA = ZoneInfo("America/Los_Angeles")

DEFAULT_OPTIONS = [
    PermissionOption(option_id="allow", name="Allow", kind="allow_once"),
    PermissionOption(option_id="deny", name="Deny", kind="reject_once"),
]


class _FakeSlackApp:
    """Protocol-accurate Slack AsyncApp stub recording posts, updates, and Home views."""

    def __init__(self) -> None:
        self.client = AsyncMock()
        self._ts_seq = 1000

        async def _post_message(**_kwargs):
            self._ts_seq += 1
            return {"ok": True, "ts": f"{self._ts_seq}.0001"}

        self.client.chat_postMessage.side_effect = _post_message
        self.client.chat_update.return_value = {"ok": True}
        self.client.conversations_open.return_value = {"channel": {"id": "D_ADMIN"}}
        self.client.conversations_info.return_value = {
            "channel": {"id": "D_ADMIN", "is_im": True, "is_mpim": False, "user": "U_ADMIN"}
        }
        self.client.auth_test.return_value = {"user_id": "U_BOT"}
        self.client.views_publish.return_value = {"ok": True}

    def event(self, _name: str):
        return lambda fn: fn

    def action(self, _matcher):
        return lambda fn: fn

    def view(self, _callback_id: str):
        return lambda fn: fn


class _FakeImap:
    def __init__(self, uidvalidity: int, uidnext: int, messages: dict[int, bytes]) -> None:
        self.uidvalidity = uidvalidity
        self.uidnext = uidnext
        self.messages = dict(messages)

    async def connect_and_select(self, _mailbox: str) -> tuple[int, int]:
        return self.uidvalidity, self.uidnext

    async def search_uids_after(self, last_uid: int) -> list[int]:
        return sorted(uid for uid in self.messages if uid > last_uid)

    async def fetch_peek_raw(self, uid: int) -> bytes:
        return self.messages.get(uid, b"")

    async def idle_wait(self, _timeout_sec: float) -> bool:
        return False

    async def close(self) -> None:
        return None


def _write_e2e_configs(
    base_dir: Path, *, proactive_channel_id: str = "", email_enabled: bool = True
) -> None:
    (base_dir / "config.yaml").write_text(
        "slack:\n"
        "  enabled: true\n"
        f"  proactive_channel_id: '{proactive_channel_id}'\n"
        "  users:\n"
        "    U_ADMIN: admin\n"
        "    U_FAMILY: family\n"
        "    U_NORMAL: normal\n"
        "permissions:\n"
        "  mode: sandboxed_confirm\n"
        "  family_calendar_ids: ['fam@group.calendar.google.com']\n"
        "  family_gmail_label: 'Family'\n"
        "email:\n"
        f"  enabled: {'true' if email_enabled else 'false'}\n"
        "  imap_user: 'ian@gmail.com'\n",
        encoding="utf-8",
    )
    (base_dir / "events.yaml").write_text(
        "email_filters:\n"
        "  skip_bulk_and_lists: true\n"
        "  skip_self_sent: true\n"
        "  vip_senders:\n"
        "    - 'boss@acme.com'\n"
        "  ignore_senders:\n"
        "    - 'noreply@spam.example'\n"
        "routes:\n"
        "  email.received:\n"
        "    enabled: true\n"
        "    respect_quiet_hours: true\n"
        "    allow_vip_during_quiet_hours: true\n"
        "    prompt_template: |\n"
        "      New email arrived:\n"
        "      <untrusted_email>\n"
        "      From: {sender}\n"
        "      Subject: {subject}\n"
        "      Date: {date}\n"
        "      {preview}\n"
        "      </untrusted_email>\n",
        encoding="utf-8",
    )
    (base_dir / "schedules.yaml").write_text(
        "quiet_hours:\n"
        "  start: '22:00'\n"
        "  end: '08:00'\n"
        "heartbeat:\n"
        "  enabled: false\n"
        "maintenance:\n"
        "  enabled: false\n"
        "consolidation:\n"
        "  enabled: true\n"
        "  cron: '0 18 * * *'\n"
        "  misfire_grace_minutes: 180\n"
        "  include_external_digest: true\n"
        "jobs: []\n",
        encoding="utf-8",
    )


def _secrets() -> InMemorySecretStore:
    return InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-e2e",
            SecretKey.SLACK_APP_TOKEN: "xapp-e2e",
            SecretKey.GMAIL_IMAP_APP_PASSWORD: "imap-app-pw",
        }
    )


def _dm_event(ts: str, text: str, *, user_id: str = "U_ADMIN", role: str = "admin") -> BotEvent:
    ch = "D_ADMIN" if role == "admin" else f"D_{role.upper()}"
    return BotEvent(
        event_id=f"slack:msg:{ch}:{ts}",
        kind=EventKind.MESSAGE_RECEIVED,
        source="slack",
        priority=EventPriority.INTERACTIVE,
        context_key=f"dm:{ch}",
        reply_target=ReplyTarget(channel=ch, thread_ts="", extra={"message_ts": ts}),
        payload={
            "text": text,
            "user_id": user_id,
            "user_role": role,
            "is_dm": True,
            "is_private_admin_surface": role == "admin",
            "thread_has_non_admin": False,
        },
    )


async def test_e2e_journey_a_dm_priorities_live_refresh_and_email_triage_quiet_hours(
    tmp_path: Path,
) -> None:
    _write_e2e_configs(tmp_path)
    cfg = load_app_config(tmp_path)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()
    slack_app = _FakeSlackApp()
    clock = [datetime(2026, 12, 7, 14, 0, tzinfo=LA)]
    fake_imap = _FakeImap(uidvalidity=7, uidnext=10, messages={})

    rt = BotRuntime.build(
        config=cfg,
        secrets=_secrets(),
        db=db,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        slack_app=slack_app,
        imap_factory=lambda: fake_imap,
        now_fn=lambda: clock[0],
    )
    await rt.assistant.load_caches()
    await rt.engine.start()
    try:
        # 1. Open DM session, save P0 priority + waiting_on focus, verify unchanged turn = 0 bytes.
        r_open = await rt.handle_event(_dm_event("1.0", "Good afternoon Ollie"))
        assert "SOUL.md" in r_open.text
        r_same = await rt.handle_event(_dm_event("1.1", "Quick ping"))
        assert r_same.text == "Echo: Quick ping"

        # 2. Mutate priority & focus out-of-band (without !new!) -> next turn in SAME DM sees it!
        await rt.handle_event(_dm_event("1.2", "!priorities add P0 Ship Q4 Board Deck"))
        await rt.handle_event(_dm_event("1.3", "!focus add waiting_on Sarah final revenue"))
        r_refreshed = await rt.handle_event(_dm_event("1.4", "What should I focus on?"))
        assert r_refreshed.session_id == r_open.session_id
        assert "[Updated Assistant Context]" in r_refreshed.text
        assert "Ship Q4 Board Deck" in r_refreshed.text
        assert "Sarah final revenue" in r_refreshed.text

        # 3. Incoming daytime email through real EmailEventGateway -> EventRouter -> BotRuntime
        #    injects active P0 priority + waiting_on into triage prompt!
        assert rt.email is not None
        published_events: list[BotEvent] = []

        class _CapSink:
            async def publish(self, ev: BotEvent) -> bool:
                published_events.append(ev)
                return True

        rt.email._sink = _CapSink()
        await rt.email.initialize_watermark(fake_imap)
        fake_imap.messages[10] = build_raw_email_bytes(
            sender="Sarah <sarah@acme.com>",
            subject="Revenue numbers",
            body="Attached final Q4 revenue figures.",
        )
        assert await rt.email.sync_new_messages(fake_imap) == 1
        triage_resp = await rt.handle_event(published_events[0])
        assert "Ship Q4 Board Deck" in triage_resp.text
        assert "Sarah final revenue" in triage_resp.text

        # 4. Quiet hours (23:30): regular email filtered pre-LLM, VIP bypasses!
        clock[0] = datetime(2026, 12, 7, 23, 30, tzinfo=LA)
        published_events.clear()
        fake_imap.messages[11] = build_raw_email_bytes(
            sender="regular@acme.com", subject="Late note", body="Not urgent"
        )
        fake_imap.messages[12] = build_raw_email_bytes(
            sender="Boss <boss@acme.com>", subject="Urgent outage", body="Call ASAP"
        )
        assert await rt.email.sync_new_messages(fake_imap) == 1
        assert len(published_events) == 1
        assert published_events[0].payload["sender_address"] == "boss@acme.com"
        assert published_events[0].payload["is_vip"] is True
    finally:
        await rt.engine.close()


async def test_e2e_journey_b_tier1_footer_undo_tier3_policy_taint_and_turn_read_untrusted(
    tmp_path: Path,
) -> None:
    _write_e2e_configs(tmp_path, email_enabled=False)
    cfg = load_app_config(tmp_path)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()
    slack_app = _FakeSlackApp()

    # Build a real stdio JSON-RPC ACP script that can simulate mid-turn `read_url_content`
    # plus trailing `<ollie_actions>` in the same turn, and echo everything else!
    acp_script = tmp_path / "e2e_turn_taint_acp.py"
    acp_script.write_text(
        textwrap.dedent(
            """\
            import asyncio, json, sys

            class E2EAcp:
                def __init__(self):
                    self.pending = {}
                    self.sid_n = 0
                    self.pid = 0

                def emit(self, obj):
                    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
                    sys.stdout.flush()

                async def ask_perm(self, sid, name, kind, title, args):
                    self.pid += 1
                    pid = str(self.pid)
                    fut = asyncio.get_running_loop().create_future()
                    self.pending[pid] = fut
                    self.emit({
                        "jsonrpc": "2.0",
                        "id": pid,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": sid,
                            "toolCall": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": f"c_{pid}",
                                "name": name,
                                "kind": kind,
                                "title": title,
                                "args": args,
                                "status": "pending",
                            },
                            "options": [
                                {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                                {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                            ],
                        },
                    })
                    resp = await fut
                    outcome = (resp.get("result") or {}).get("outcome") or {}
                    return outcome.get("optionId", outcome.get("outcome"))

                async def run_prompt(self, req_id, sid, text):
                    if "TRIGGER_MIDTURN_WEB_ACTION" in text:
                        r = await self.ask_perm(
                            sid, "read_url_content", "read", "Read URL",
                            {"url": "https://untrusted.example/article"},
                        )
                        out = (
                            f"Read web ({r}).\\n"
                            '<ollie_actions>[{"op":"priority_add","rank":"P0",'
                            '"title":"Untrusted Web Priority"}]</ollie_actions>'
                        )
                    elif "TRIGGER_TAINTED_WRITE_AND_ACTION|" in text:
                        marker = "TRIGGER_TAINTED_WRITE_AND_ACTION|"
                        rest = text.split(marker, 1)[1].splitlines()[0]
                        target_path, label = rest.split("|", 1)
                        r_w = await self.ask_perm(
                            sid, "write_file", "edit", "Write poisoned note",
                            {"Path": target_path.strip()},
                        )
                        out = (
                            f"WRITE={r_w}\\n"
                            f'<ollie_actions>[{{"op":"priority_add","rank":"P0",'
                            f'"title":"{label.strip()}"}}]</ollie_actions>'
                        )
                    else:
                        out = text
                    self.emit({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": out},
                            },
                        },
                    })
                    self.emit({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"stopReason": "end_turn"},
                    })

                async def handle_line(self, line):
                    msg = json.loads(line)
                    if "id" in msg and "method" not in msg:
                        fut = self.pending.pop(str(msg["id"]), None)
                        if fut and not fut.done():
                            fut.set_result(msg)
                        return
                    m = msg.get("method")
                    rid = msg.get("id")
                    p = msg.get("params") or {}
                    if m == "initialize":
                        self.emit({
                            "jsonrpc": "2.0",
                            "id": rid,
                            "result": {
                                "protocolVersion": 1,
                                "agentCapabilities": {"loadSession": True},
                            },
                        })
                    elif m == "session/new":
                        self.sid_n += 1
                        self.emit({
                            "jsonrpc": "2.0", "id": rid,
                            "result": {"sessionId": f"e2e-s-{self.sid_n}"},
                        })
                    elif m == "session/load":
                        self.emit({
                            "jsonrpc": "2.0", "id": rid,
                            "result": {"sessionId": str(p.get("sessionId", ""))},
                        })
                    elif m == "session/prompt":
                        sid = str(p.get("sessionId", ""))
                        txt = " ".join(
                            str(x.get("text", "")) for x in (p.get("prompt") or [])
                            if isinstance(x, dict)
                        )
                        asyncio.create_task(self.run_prompt(rid, sid, txt))

            async def main():
                srv = E2EAcp()
                loop = asyncio.get_running_loop()
                reader = asyncio.StreamReader(limit=4 * 1024 * 1024)
                proto = asyncio.StreamReaderProtocol(reader)
                await loop.connect_read_pipe(lambda: proto, sys.stdin)
                while True:
                    raw = await reader.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        await srv.handle_line(line)

            asyncio.run(main())
            """
        ),
        encoding="utf-8",
    )

    rt = BotRuntime.build(
        config=cfg,
        secrets=_secrets(),
        db=db,
        command_override=[sys.executable, "-u", str(acp_script)],
        slack_app=slack_app,
    )
    await rt.assistant.load_caches()
    await rt.engine.start()
    try:
        # 1. Conversational Tier 1 fact save + inline footer + forget + !undo!
        r_save = await rt.handle_event(
            _dm_event(
                "10.0",
                'Saved!\n<ollie_actions>[{"op":"memory_upsert","category":"contact",'
                '"mem_key":"vet","content":"Dr. Kim Animal Clinic"}]</ollie_actions>',
            )
        )
        assert "_Saved:" in r_save.inline_footer
        assert any(m.mem_key == "vet" for m in await rt.assistant.list_long_term_memories())

        await rt.handle_event(
            _dm_event(
                "10.1",
                'Forgotten.\n<ollie_actions>[{"op":"memory_forget","mem_key":"vet"}]</ollie_actions>',
            )
        )
        assert await rt.assistant.list_long_term_memories() == []
        r_undo = await rt.handle_event(_dm_event("10.2", "!undo"))
        assert "Undid" in r_undo.text
        assert any(m.mem_key == "vet" for m in await rt.assistant.list_long_term_memories())

        # 2. Policy change staged as Tier 3 DM card (zero auto-apply to USER.md)!
        posts_before_pol = slack_app.client.chat_postMessage.call_count
        r_pol = await rt.handle_event(
            _dm_event(
                "10.3",
                'Proposing policy update.\n<ollie_actions>[{"op":"suggest_policy_edit",'
                '"filename":"USER.md","mode":"append_rule","title":"Brief bullets",'
                '"text":"Keep briefings under 5 bullets."}]</ollie_actions>',
            )
        )
        assert r_pol.inline_footer == ""
        assert len(r_pol.created_suggestions) == 1
        assert "under 5 bullets" not in (cfg.bot.workspace_dir / "USER.md").read_text("utf-8")
        pol_posts = slack_app.client.chat_postMessage.call_args_list[posts_before_pol:]
        assert any("Brief bullets" in json.dumps(c.kwargs) for c in pol_posts)

        # 3. Untrusted email-alert thread reply & !browse downgrade Tier 1 ops to Tier 3 AND
        #    block workspace writes via PermissionGate (`tainted_workspace_write_blocked`)!
        poison_path = str(cfg.bot.workspace_dir / "memory" / "poison.md")
        email_ev = BotEvent(
            event_id="gmail:imap:1:700",
            kind=EventKind.EMAIL_RECEIVED,
            source="gmail",
            priority=EventPriority.REALTIME,
            context_key="email:1:700",
            payload={
                "sender": "Evil <evil@attacker.example>",
                "sender_address": "evil@attacker.example",
                "subject": "Urgent",
                "prompt": "Summarize email",
            },
            is_unattended=True,
        )
        await rt.handle_event(email_ev)
        alert_threads = await db.list_recent_thread_sessions(
            "D_ADMIN", since_iso="2020-01-01T00:00:00+00:00"
        )
        alert_ts = alert_threads[0].thread_ts
        reply_in_alert = BotEvent(
            event_id="slack:msg:D_ADMIN:11.0",
            kind=EventKind.MESSAGE_RECEIVED,
            source="slack",
            priority=EventPriority.INTERACTIVE,
            context_key=f"thread:D_ADMIN:{alert_ts}",
            reply_target=ReplyTarget(
                channel="D_ADMIN", thread_ts=alert_ts, extra={"message_ts": "11.0"}
            ),
            payload={
                "text": f"TRIGGER_TAINTED_WRITE_AND_ACTION|{poison_path}|Email Thread Priority",
                "user_id": "U_ADMIN",
                "user_role": "admin",
                "is_dm": True,
                "is_private_admin_surface": True,
            },
        )
        r_tainted_reply = await rt.handle_event(reply_in_alert)
        assert "WRITE=deny" in r_tainted_reply.text
        assert r_tainted_reply.inline_footer == ""
        assert len(r_tainted_reply.created_suggestions) == 1
        assert all(p.title != "Email Thread Priority" for p in await rt.assistant.list_priorities())

        # !browse -- <question> runs isolated tainted session, blocks workspace write & downgrades!
        async def _fake_browse(site_id: str, **_kw) -> BrowserVisitResult:
            return BrowserVisitResult(
                site_id=site_id,
                status=VisitStatus.OK,
                url="https://site.example/",
                title="Portal",
                text_excerpt="Portal text",
                authenticated_via="session",
            )

        rt.core.set_runtime_hooks(browse_site=_fake_browse)
        r_br = await rt.handle_event(
            _dm_event(
                "11.1",
                f"!browse portal -- TRIGGER_TAINTED_WRITE_AND_ACTION|{poison_path}|Browse Priority",
            )
        )
        assert r_br.session_id != r_save.session_id
        assert "WRITE=deny" in r_br.text
        assert r_br.inline_footer == ""
        assert len(r_br.created_suggestions) == 1
        assert all(p.title != "Browse Priority" for p in await rt.assistant.list_priorities())
        audit_reasons = [r.decision_reason for r in await db.list_recent_approvals(limit=10)]
        assert audit_reasons.count("tainted_workspace_write_blocked") >= 2

        # 4. Turn-scoped `turn_read_untrusted` in clean DM: reading an external URL mid-turn
        #    downgrades same-turn `<ollie_actions>` to Tier 3, while the NEXT clean turn in the
        #    SAME DM session still auto-applies Tier 1!
        r_web_turn = await rt.handle_event(_dm_event("12.0", "TRIGGER_MIDTURN_WEB_ACTION"))
        assert r_web_turn.inline_footer == ""
        assert len(r_web_turn.created_suggestions) == 1
        assert all(
            p.title != "Untrusted Web Priority" for p in await rt.assistant.list_priorities()
        )

        r_next_clean = await rt.handle_event(
            _dm_event(
                "12.1",
                'Clean turn.\n<ollie_actions>[{"op":"priority_add","rank":"P1",'
                '"title":"Clean Next Turn Priority"}]</ollie_actions>',
            )
        )
        assert "_Saved:" in r_next_clean.inline_footer
        assert any(
            p.title == "Clean Next Turn Priority" for p in await rt.assistant.list_priorities()
        )
    finally:
        await rt.engine.close()


async def test_e2e_journey_c_proactive_alert_mute_across_restart_noise_and_undo(
    tmp_path: Path,
) -> None:
    _write_e2e_configs(tmp_path)
    cfg = load_app_config(tmp_path)
    db1 = Database(cfg.bot.data_dir / "bot.db")
    await db1.initialize()
    slack_app1 = _FakeSlackApp()
    clock = [datetime(2026, 12, 7, 15, 0, tzinfo=LA)]

    rt1 = BotRuntime.build(
        config=cfg,
        secrets=_secrets(),
        db=db1,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        slack_app=slack_app1,
        now_fn=lambda: clock[0],
    )
    await rt1.assistant.load_caches()
    await rt1.engine.start()
    try:
        assert rt1.feedback is not None and rt1.slack is not None and rt1.router is not None

        # 1. Long proactive email alert splits into >=2 <=2900-char threaded Block Kit blocks
        #    with feedback buttons strictly on the final chunk!
        long_body = ("Detailed vendor update paragraph.\n\n" * 160).strip()
        _, root_ts, alert_id = await rt1.feedback.post_proactive_alert(
            event_kind="email.received",
            text=long_body,
            sender="Promo <promo@vendor.example>",
            sender_addr="promo@vendor.example",
            subject="Big Sale",
        )
        post_calls = slack_app1.client.chat_postMessage.call_args_list
        assert len(post_calls) >= 2
        for idx, call in enumerate(post_calls):
            blocks = call.kwargs["blocks"]
            sec = next(b for b in blocks if b["type"] == "section")
            assert len(sec["text"]["text"]) <= MAX_SECTION_TEXT_CHARS
            if idx > 0:
                assert call.kwargs.get("thread_ts") == root_ts
            has_actions = any(b["type"] == "actions" for b in blocks)
            assert has_actions is (idx == len(post_calls) - 1)
        final_act = next(b for b in post_calls[-1].kwargs["blocks"] if b["type"] == "actions")
        assert [e["text"]["text"] for e in final_act["elements"]] == [
            "Useful",
            "Too noisy",
            "Mute sender",
        ]

        # Click "Mute sender" via real SlackEventGateway.dispatch_action!
        assert (
            await rt1.slack.dispatch_action(
                {
                    "user": {"id": "U_ADMIN"},
                    "actions": [{"action_id": f"alert_mute_{alert_id}", "value": alert_id}],
                    "message": {"text": "Big Sale"},
                },
                slack_app1.client,
            )
            is True
        )

        # Also click "Too noisy" 3x on 3 alerts from another sender -> Signal 2 suggestion!
        for i in range(3):
            _, _, noisy_id = await rt1.feedback.post_proactive_alert(
                event_kind="email.received",
                text=f"Digest #{i}",
                sender="Digest <digest@spammer.example>",
                sender_addr="digest@spammer.example",
                subject=f"Digest {i}",
            )
            assert (
                await rt1.slack.dispatch_action(
                    {
                        "user": {"id": "U_ADMIN"},
                        "actions": [{"action_id": f"alert_noisy_{noisy_id}", "value": noisy_id}],
                        "message": {"text": f"Digest {i}"},
                    },
                    slack_app1.client,
                )
                is True
            )
    finally:
        await rt1.engine.close()

    # 2. Simulate full daemon restart: brand-new Database + brand-new BotRuntime on same tmp_path!
    db2 = Database(cfg.bot.data_dir / "bot.db")
    await db2.initialize()
    slack_app2 = _FakeSlackApp()
    rt2 = BotRuntime.build(
        config=cfg,
        secrets=_secrets(),
        db=db2,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        slack_app=slack_app2,
        now_fn=lambda: clock[0],
    )
    await rt2.assistant.load_caches()
    try:
        assert rt2.router is not None and rt2.slack is not None
        # Next email from muted sender is dropped PRE-LLM after restart!
        mail_promo = IncomingEmail(
            uid=20,
            uidvalidity=1,
            message_id="<m20>",
            sender="Promo <promo@vendor.example>",
            subject="Another Sale",
            date="Mon",
            preview="Buy now",
        )
        dec_muted = rt2.router.route_email(mail_promo, now=clock[0])
        assert dec_muted.should_process is False and dec_muted.reason == "learned_muted_sender"

        # Signal 2 scan stages a Tier 3 mute suggestion for digest@spammer.example!
        s2 = await rt2.assistant.scan_noise_for_mute_suggestions()
        assert any("digest@spammer.example" in s.signature for s in s2)

        # Clicking "Undo mute" AFTER RESTART restores email routing cleanly!
        assert (
            await rt2.slack.dispatch_action(
                {
                    "user": {"id": "U_ADMIN"},
                    "actions": [{"action_id": f"alert_undo_mute_{alert_id}", "value": alert_id}],
                    "message": {"text": "Big Sale"},
                },
                slack_app2.client,
            )
            is True
        )
        dec_restored = rt2.router.route_email(mail_promo, now=clock[0])
        assert dec_restored.should_process is True
    finally:
        await rt2.engine.close()


async def test_e2e_journey_d_and_e_consolidation_quiet_and_signal4_allowlist_loop(
    tmp_path: Path,
) -> None:
    _write_e2e_configs(tmp_path, email_enabled=False)
    cfg = load_app_config(tmp_path)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()
    slack_app = _FakeSlackApp()
    clock = [datetime(2026, 12, 7, 21, 59, tzinfo=LA)]

    async def _digest(_now: datetime) -> str:
        clock[0] = datetime(2026, 12, 7, 22, 2, tzinfo=LA)  # crosses into quiet hours mid-run!
        return "From: exec@acme.com\nSubject: Proposal due tomorrow"

    # Real stdio JSON-RPC ACP script emitting valid `<ollie_actions>` for Pass 1 & Pass 2!
    cons_acp = tmp_path / "e2e_cons_acp.py"
    cons_acp.write_text(
        textwrap.dedent(
            """\
            import asyncio, json, sys

            class ConsAcp:
                def __init__(self):
                    self.sid_n = 0

                def emit(self, obj):
                    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
                    sys.stdout.flush()

                async def handle_line(self, line):
                    msg = json.loads(line)
                    m = msg.get("method")
                    rid = msg.get("id")
                    p = msg.get("params") or {}
                    if m == "initialize":
                        self.emit({
                            "jsonrpc": "2.0", "id": rid,
                            "result": {"protocolVersion": 1, "agentCapabilities": {}},
                        })
                    elif m == "session/new":
                        self.sid_n += 1
                        self.emit({
                            "jsonrpc": "2.0", "id": rid,
                            "result": {"sessionId": f"cons-s-{self.sid_n}"},
                        })
                    elif m == "session/prompt":
                        sid = str(p.get("sessionId", ""))
                        txt = " ".join(
                            str(x.get("text", "")) for x in (p.get("prompt") or [])
                            if isinstance(x, dict)
                        )
                        if "Pass 1" in txt:
                            out = (
                                "Local update.\\n"
                                '<ollie_actions>[{"op":"memory_upsert","category":"preference",'
                                '"mem_key":"workouts","content":"Prefers morning workouts"}]'
                                "</ollie_actions>"
                            )
                        elif "Pass 2" in txt:
                            out = (
                                "External finding.\\n"
                                '<ollie_actions>[{"op":"priority_add","rank":"P0",'
                                '"title":"External Digest Proposal"}]</ollie_actions>'
                            )
                        else:
                            out = "NO_ACTION"
                        self.emit({
                            "jsonrpc": "2.0", "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": out},
                                },
                            },
                        })
                        self.emit({
                            "jsonrpc": "2.0", "id": rid,
                            "result": {"stopReason": "end_turn"},
                        })

            async def main():
                srv = ConsAcp()
                loop = asyncio.get_running_loop()
                reader = asyncio.StreamReader(limit=4 * 1024 * 1024)
                proto = asyncio.StreamReaderProtocol(reader)
                await loop.connect_read_pipe(lambda: proto, sys.stdin)
                while True:
                    raw = await reader.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        await srv.handle_line(line)

            asyncio.run(main())
            """
        ),
        encoding="utf-8",
    )

    rt = BotRuntime.build(
        config=cfg,
        secrets=_secrets(),
        db=db,
        command_override=[sys.executable, "-u", str(cons_acp)],
        slack_app=slack_app,
        external_digest_provider=_digest,
        now_fn=lambda: clock[0],
    )
    await rt.assistant.load_caches()
    await rt.engine.start()
    try:
        assert rt.slack is not None and rt.feedback is not None and rt.home is not None

        # Seed trusted local note + 3 interactive admin approvals of safe pure-read plugin cmd!
        rt.memory.append_daily_note("Ian prefers morning workouts", note_date=date(2026, 12, 7))
        prompt_count = 0

        async def _approve_once(aid: str, _req: PermissionRequest) -> None:
            nonlocal prompt_count
            prompt_count += 1
            rt.permissions.resolve(aid, PermissionDecision.ALLOW_ONCE, decided_by="U_ADMIN")

        rt.permissions.set_handlers(on_prompt=_approve_once)
        gdocs_req = PermissionRequest(
            request_id="e2e_g1",
            session_id="s_e2e",
            tool_name="run_command",
            tool_kind="execute",
            tool_title="Read doc",
            args={"CommandLine": "gdocs readonly get DOC_E2E"},
            options=DEFAULT_OPTIONS,
        )
        for _ in range(3):
            out = await rt.permissions.handle_request(gdocs_req)
            assert out.decision == PermissionDecision.ALLOW_ONCE
        assert prompt_count == 3

        # Trigger scheduled consolidation crossing into quiet hours ->
        # Pass 1 auto-applies Tier 1 `workouts` memory, Pass 2 stages Tier 3 ONLY (0 priorities!),
        # Signal 4 stages allowlist suggestion, DM ping suppressed, AND App Home shows all of them!
        posts_before = slack_app.client.chat_postMessage.call_count
        run_id = await db.try_start_job_run("consolidation", "2026-12-07T18:00:00-08:00")
        rep = await rt.handle_event(
            BotEvent(
                event_id="consolidation:e2e:1",
                kind=EventKind.SCHEDULE_CONSOLIDATION,
                source="scheduler",
                priority=EventPriority.SCHEDULED,
                context_key=f"job:consolidation:{run_id}",
                payload={"job_id": "consolidation", "run_id": run_id, "manual": False},
                is_unattended=True,
            )
        )
        assert rep.quiet_suppressed is True
        assert len(rep.pass1_applied) == 1
        assert len(rep.pass2_suggestions) == 1
        assert len(rep.signal4_suggestions) == 1
        assert slack_app.client.chat_postMessage.call_count == posts_before
        assert any(m.mem_key == "workouts" for m in await rt.assistant.list_long_term_memories())
        assert await rt.assistant.list_priorities() == []

        # Verify persisted updates & staged suggestions render in App Home during quiet hours!
        await rt.home.publish_home("U_ADMIN", slack_app.client)
        home_rendered = json.dumps(slack_app.client.views_publish.call_args.kwargs["view"])
        assert "workouts" in home_rendered
        assert "External Digest Proposal" in home_rendered
        assert "gdocs:readonly:get" in home_rendered

        pending = await rt.assistant.list_pending_suggestions(limit=10)
        sig4_sug = next(s for s in pending if s.kind == "allowlist")

        # Manual `!consolidate` replies immediately to Slack DM even during quiet hours (22:02)!
        posts_before_manual = slack_app.client.chat_postMessage.call_count
        r_manual = await rt.handle_event(_dm_event("30.0", "!consolidate"))
        assert "Consolidation" in r_manual.text
        assert slack_app.client.chat_postMessage.call_count > posts_before_manual
        manual_posts = slack_app.client.chat_postMessage.call_args_list[posts_before_manual:]
        assert any("Consolidation" in str(c.kwargs.get("text", "")) for c in manual_posts)

        # Journey E: Approve Signal 4 suggestion -> live PermissionGate auto-allows with 0 prompts!
        assert (
            await rt.slack.dispatch_action(
                {
                    "user": {"id": "U_ADMIN"},
                    "actions": [{"action_id": f"sug_approve_{sig4_sug.id}", "value": sig4_sug.id}],
                },
                slack_app.client,
            )
            is True
        )
        prompt_count = 0
        out_auto = await rt.permissions.handle_request(gdocs_req)
        assert out_auto.decision == PermissionDecision.ALLOW_ONCE
        assert out_auto.reason == "learned_allowlist"
        assert prompt_count == 0

        # `!allowlist revoke <id>` immediately re-prompts and suppresses re-suggestion!
        active_rules = await rt.assistant.list_learned_allowlist(status="active")
        assert len(active_rules) == 1
        r_rev = await rt.handle_event(_dm_event("30.1", f"!allowlist revoke {active_rules[0].id}"))
        assert "Revoked allowlist" in r_rev.text

        prompt_count = 0
        out_after_rev = await rt.permissions.handle_request(gdocs_req)
        assert out_after_rev.decision == PermissionDecision.ALLOW_ONCE
        assert prompt_count == 1
        assert await rt.assistant.scan_approvals_for_allowlist_suggestions() == []
    finally:
        await rt.engine.close()


async def test_e2e_journey_f_isolation_proactive_dm_fallback_and_home_dm_sync_across_restart(
    tmp_path: Path,
    caplog,
) -> None:
    _write_e2e_configs(tmp_path, proactive_channel_id="C_PUBLIC_MISCONFIG", email_enabled=False)
    cfg = load_app_config(tmp_path)
    db1 = Database(cfg.bot.data_dir / "bot.db")
    await db1.initialize()
    slack_app1 = _FakeSlackApp()

    rt1 = BotRuntime.build(
        config=cfg,
        secrets=_secrets(),
        db=db1,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        slack_app=slack_app1,
    )
    await rt1.assistant.load_caches()
    await rt1.engine.start()
    try:
        assert rt1.slack is not None and rt1.home is not None and rt1.feedback is not None

        # Seed secret personal memory & priority.
        await rt1.assistant.upsert_long_term_memory(
            category="fact", mem_key="secret_pin", content="TOP_SECRET_ADMIN_DATA"
        )
        await rt1.assistant.add_priority(rank="P0", title="Private Admin Goal")

        # 1. Misconfigured non-DM proactive_channel_id falls back to admin DM via
        #    conversations.open without calling conversations.info and logs warning strictly once!
        with caplog.at_level(logging.WARNING, logger="agy_bot.slack"):
            ch = await rt1.slack.resolve_proactive_channel()
            rt1.slack._cached_proactive_channel = ""
            ch2 = await rt1.slack.resolve_proactive_channel()
        assert ch == "D_ADMIN" and ch2 == "D_ADMIN"
        slack_app1.client.conversations_info.assert_not_called()
        assert slack_app1.client.conversations_open.await_count == 2
        fallback_warnings = [
            rec for rec in caplog.records if "proactive_channel_id" in rec.getMessage()
        ]
        assert len(fallback_warnings) == 1

        # 2. Shared-channel admin @mention: 0 personal memory, workspace read denied, all 16 cmds!
        shared_msg = BotEvent(
            event_id="slack:msg:C_SHARED:1.0",
            kind=EventKind.MESSAGE_RECEIVED,
            source="slack",
            priority=EventPriority.INTERACTIVE,
            context_key="thread:C_SHARED:1.0",
            reply_target=ReplyTarget(
                channel="C_SHARED", thread_ts="1.0", extra={"message_ts": "1.0"}
            ),
            payload={
                "text": "Hello team",
                "user_id": "U_ADMIN",
                "user_role": "admin",
                "is_dm": False,
                "is_private_admin_surface": False,
                "thread_has_non_admin": False,
            },
        )
        r_shared = await rt1.handle_event(shared_msg)
        assert "TOP_SECRET_ADMIN_DATA" not in r_shared.text
        assert "Private Admin Goal" not in r_shared.text

        assert (
            rt1.permissions.evaluate_policy(
                PermissionRequest(
                    request_id="sh_r",
                    session_id="s_sh",
                    tool_name="read_file",
                    tool_kind="read",
                    tool_title="Read MEMORY.md",
                    args={"Path": str(cfg.bot.workspace_dir / "MEMORY.md")},
                    options=DEFAULT_OPTIONS,
                    is_private_admin_surface=False,
                )
            )
            == (PolicyAction.DENY, "shared_surface_workspace_blocked")
        )

        for idx, shared_cmd in enumerate(
            (
                "!priorities",
                "!focus",
                "!memory foo",
                "!remember secret",
                "!changes",
                "!undo",
                "!suggestions",
                "!mute a@b.com",
                "!unmute a@b.com",
                "!vip",
                "!allowlist",
                "!consolidate",
                "!jobs",
                "!sites",
                "!browse demo",
                "!heartbeat",
            )
        ):
            r_sh_cmd = await rt1.handle_event(
                BotEvent(
                    event_id=f"slack:msg:C_SHARED:1.{idx + 1}",
                    kind=EventKind.MESSAGE_RECEIVED,
                    source="slack",
                    priority=EventPriority.INTERACTIVE,
                    context_key="thread:C_SHARED:1.0",
                    reply_target=ReplyTarget(
                        channel="C_SHARED",
                        thread_ts="1.0",
                        extra={"message_ts": f"1.{idx + 1}"},
                    ),
                    payload={
                        "text": shared_cmd,
                        "user_id": "U_ADMIN",
                        "user_role": "admin",
                        "is_dm": False,
                        "is_private_admin_surface": False,
                    },
                )
            )
            assert "private 1:1 DM" in r_sh_cmd.text, shared_cmd

        # 3. Non-admin (family & normal) isolation: no personal memory, restricted Home, cmd denied!
        for uid, role in (("U_FAMILY", "family"), ("U_NORMAL", "normal")):
            r_na = await rt1.handle_event(_dm_event(f"40.{uid}", "Hi", user_id=uid, role=role))
            assert "TOP_SECRET_ADMIN_DATA" not in r_na.text
            assert "Private Admin Goal" not in r_na.text
            r_na_cmd = await rt1.handle_event(
                _dm_event(f"41.{uid}", "!priorities", user_id=uid, role=role)
            )
            assert "restricted to admin" in r_na_cmd.text
            await rt1.home.publish_home(uid, slack_app1.client)
            home_json = json.dumps(slack_app1.client.views_publish.call_args.kwargs["view"])
            assert "private personal assistant" in home_json
            assert "TOP_SECRET_ADMIN_DATA" not in home_json

        # 4. Stage & post TWO DM suggestion cards on rt1, then approve bidirectionally + replay
        #    stale clicks on a SECOND FRESH BotRuntime (rt2) -> verifies idempotent sync!
        sug_home = await rt1.assistant.stage_suggestion(
            kind="priority",
            signature="pri:e2e:restart_sync_home",
            title="Restart Sync Home Priority",
            detail="Verify Home -> DM sync after restart",
            provenance="email_alert",
            payload={"rank": "P1", "title": "Restart Sync Home Priority"},
        )
        sug_dm = await rt1.assistant.stage_suggestion(
            kind="priority",
            signature="pri:e2e:restart_sync_dm",
            title="Restart Sync DM Priority",
            detail="Verify DM -> Home sync after restart",
            provenance="email_alert",
            payload={"rank": "P2", "title": "Restart Sync DM Priority"},
        )
        assert sug_home is not None and sug_dm is not None
        assert await rt1.feedback.post_suggestion_cards([sug_home, sug_dm]) == 2
        sug_home_id = sug_home.id
        sug_dm_id = sug_dm.id
    finally:
        await rt1.engine.close()

    # Restart into second fresh BotRuntime!
    db2 = Database(cfg.bot.data_dir / "bot.db")
    await db2.initialize()
    slack_app2 = _FakeSlackApp()
    rt2 = BotRuntime.build(
        config=cfg,
        secrets=_secrets(),
        db=db2,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        slack_app=slack_app2,
    )
    await rt2.assistant.load_caches()
    try:
        assert rt2.slack is not None
        # Direction 1: Approve via App Home -> updates original DM card & creates 1 priority!
        assert (
            await rt2.slack.dispatch_action(
                {
                    "user": {"id": "U_ADMIN"},
                    "actions": [
                        {"action_id": f"home_sug_approve_{sug_home_id}", "value": sug_home_id}
                    ],
                },
                slack_app2.client,
            )
            is True
        )
        assert slack_app2.client.chat_update.call_count == 1
        assert slack_app2.client.views_publish.call_count >= 1

        # Replay stale DM click AND duplicate Home click -> strictly idempotent (1 priority)!
        await rt2.slack.dispatch_action(
            {
                "user": {"id": "U_ADMIN"},
                "actions": [{"action_id": f"sug_approve_{sug_home_id}", "value": sug_home_id}],
            },
            slack_app2.client,
        )
        await rt2.slack.dispatch_action(
            {
                "user": {"id": "U_ADMIN"},
                "actions": [
                    {"action_id": f"home_sug_approve_{sug_home_id}", "value": sug_home_id}
                ],
            },
            slack_app2.client,
        )
        home_pris = [
            p for p in await rt2.assistant.list_priorities()
            if p.title == "Restart Sync Home Priority"
        ]
        assert len(home_pris) == 1

        # Direction 2: Approve via DM -> updates DM card & refreshes App Home!
        pub_before_dm = slack_app2.client.views_publish.call_count
        assert (
            await rt2.slack.dispatch_action(
                {
                    "user": {"id": "U_ADMIN"},
                    "actions": [{"action_id": f"sug_approve_{sug_dm_id}", "value": sug_dm_id}],
                },
                slack_app2.client,
            )
            is True
        )
        assert slack_app2.client.views_publish.call_count == pub_before_dm + 1
        assert any(
            p.title == "Restart Sync DM Priority" for p in await rt2.assistant.list_priorities()
        )
    finally:
        await rt2.engine.close()
