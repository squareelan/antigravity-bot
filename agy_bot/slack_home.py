"""Slack App Home dashboard and safe Markdown edit modals (T15, ADR-010)."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from agy_bot.assistant import AssistantService
from agy_bot.config import (
    BrowserSiteConfig,
    normalize_site_url,
    suggest_site_id,
    upsert_browser_site,
)
from agy_bot.core import BotCore
from agy_bot.db import Database
from agy_bot.events import GatewayHealth
from agy_bot.memory import MemoryStore
from agy_bot.slack_stream import slack_call_with_retry

logger = logging.getLogger("agy_bot.slack_home")

MAX_MODAL_TEXT_CHARS = 3000
MAX_HOME_ITEM_CHARS = 120

ACTION_TOGGLE_PAUSE = "agy_home_toggle_pause"
ACTION_RUN_HEARTBEAT = "agy_home_run_heartbeat"
ACTION_NEW_DM_SESSION = "agy_home_new_dm"
ACTION_EDIT_SOUL = "agy_home_edit_soul"
ACTION_EDIT_USER = "agy_home_edit_user"
ACTION_EDIT_MEMORY = "agy_home_edit_memory"
ACTION_EDIT_HEARTBEAT = "agy_home_edit_heartbeat"
ACTION_ADD_SITE = "agy_home_add_site"
ACTION_HOME_SUG_APPROVE_PREFIX = "home_sug_approve_"
ACTION_HOME_SUG_DISMISS_PREFIX = "home_sug_dismiss_"
ACTION_HOME_UNDO_PREFIX = "home_undo_"
VIEW_EDIT_FILE = "agy_modal_edit_file"
VIEW_ADD_SITE = "agy_modal_add_site"

_ACTION_TO_FILENAME = {
    ACTION_EDIT_SOUL: "SOUL.md",
    ACTION_EDIT_USER: "USER.md",
    ACTION_EDIT_MEMORY: "MEMORY.md",
    ACTION_EDIT_HEARTBEAT: "HEARTBEAT.md",
}

_FILE_TITLES = {
    "SOUL.md": "Edit persona (SOUL.md)",
    "USER.md": "Edit profile (USER.md)",
    "MEMORY.md": "Edit memory (MEMORY.md)",
    "HEARTBEAT.md": "Edit heartbeat checklist",
}


def _clip_item(text: str, limit: int = MAX_HOME_ITEM_CHARS) -> str:
    cleaned = " ".join(str(text).split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def build_restricted_home_view() -> dict[str, Any]:
    """Minimal view for non-allowlisted workspace members (leaks zero personal data)."""
    return {
        "type": "home",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": "Antigravity Bot"}},
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        "This is a private personal assistant. Only its owner can view "
                        "status or change settings."
                    ),
                },
            },
        ],
    }


def build_owner_home_view(
    *,
    paused: bool,
    gateways: list[GatewayHealth],
    recent_runs: list[Any],
    recent_approvals: list[Any],
    has_heartbeat_trigger: bool,
    sites: list[dict[str, Any]] | None = None,
    can_add_site: bool = False,
    working_memory: list[Any] | None = None,
    priorities: list[Any] | None = None,
    pending_suggestions: list[Any] | None = None,
    recent_changes: list[Any] | None = None,
) -> dict[str, Any]:
    """Render the owner's visual Slack App Home control panel."""
    state_label = "Paused" if paused else "Active"
    pause_btn_label = "Resume proactive checks" if paused else "Pause proactive checks"

    gw_lines = [
        f"• *{gw.name.title()}*: {'Connected' if gw.connected else 'Offline'}"
        + (f" — {gw.detail}" if gw.detail else "")
        for gw in gateways
    ] or ["• *Slack*: Connected"]

    control_buttons: list[dict[str, Any]] = [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": pause_btn_label},
            "action_id": ACTION_TOGGLE_PAUSE,
            "value": "toggle",
        },
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Start new DM session"},
            "action_id": ACTION_NEW_DM_SESSION,
            "value": "new_dm",
        },
    ]
    if has_heartbeat_trigger:
        control_buttons.insert(
            1,
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Run heartbeat now"},
                "style": "primary",
                "action_id": ACTION_RUN_HEARTBEAT,
                "value": "run_now",
            },
        )

    runs_lines = (
        [
            f"• `{r.job_id}` — *{r.status}* ({r.started_at[:16].replace('T', ' ')})"
            + (f": {r.summary[:90]}" if r.summary else "")
            for r in recent_runs[:5]
        ]
        if recent_runs
        else ["_No scheduled runs yet._"]
    )

    approval_lines = (
        [
            f"• `{a.tool_name}` — *{a.decision}* ({a.created_at[:16].replace('T', ' ')})"
            for a in recent_approvals[:5]
        ]
        if recent_approvals
        else ["_No tool approvals recorded yet._"]
    )

    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": "Antigravity Bot"}},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*Proactive checks:* {state_label}\n" + "\n".join(gw_lines),
            },
        },
        {"type": "actions", "elements": control_buttons},
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*Memory and checklist*\nEdit what the bot remembers and monitors.",
            },
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Edit SOUL.md"},
                    "action_id": ACTION_EDIT_SOUL,
                    "value": "SOUL.md",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Edit USER.md"},
                    "action_id": ACTION_EDIT_USER,
                    "value": "USER.md",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Edit MEMORY.md"},
                    "action_id": ACTION_EDIT_MEMORY,
                    "value": "MEMORY.md",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Edit HEARTBEAT.md"},
                    "action_id": ACTION_EDIT_HEARTBEAT,
                    "value": "HEARTBEAT.md",
                },
            ],
        },
    ]

    if (
        working_memory is not None
        or priorities is not None
        or pending_suggestions is not None
        or recent_changes is not None
    ):
        blocks.append({"type": "divider"})
        focus_items = list(working_memory or [])[:5]
        focus_lines = (
            [
                f"• ({w.kind}) {_clip_item(w.text, MAX_HOME_ITEM_CHARS)}"
                for w in focus_items
            ]
            if focus_items
            else ["_No active short-term focus items._"]
        )
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "*Active focus*\n" + "\n".join(focus_lines),
                },
            }
        )

        pri_items = list(priorities or [])[:5]
        pri_lines = (
            [
                f"• *[{p.rank}]* {_clip_item(p.title, MAX_HOME_ITEM_CHARS)}"
                + (f" _(due {p.due_date})_" if getattr(p, "due_date", "") else "")
                for p in pri_items
            ]
            if pri_items
            else ["_No active priorities._"]
        )
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "*Top priorities*\n" + "\n".join(pri_lines),
                },
            }
        )

        sug_items = list(pending_suggestions or [])[:5]
        if sug_items:
            blocks.append(
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"*Pending suggestions ({len(sug_items)})*",
                    },
                }
            )
            for s in sug_items:
                blocks.append(
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": (
                                f"• `{s.kind}` *{_clip_item(s.title, 80)}* — "
                                f"{_clip_item(s.detail, MAX_HOME_ITEM_CHARS)}"
                            ),
                        },
                    }
                )
                blocks.append(
                    {
                        "type": "actions",
                        "elements": [
                            {
                                "type": "button",
                                "text": {"type": "plain_text", "text": "Approve"},
                                "style": "primary",
                                "action_id": f"{ACTION_HOME_SUG_APPROVE_PREFIX}{s.id}",
                                "value": s.id,
                            },
                            {
                                "type": "button",
                                "text": {"type": "plain_text", "text": "Dismiss"},
                                "action_id": f"{ACTION_HOME_SUG_DISMISS_PREFIX}{s.id}",
                                "value": s.id,
                            },
                        ],
                    }
                )

        chg_items = list(recent_changes or [])[:5]
        if chg_items:
            blocks.append(
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": "*Recent learned changes*",
                    },
                }
            )
            for c in chg_items:
                status_tag = " _(undone)_" if getattr(c, "status", "") == "undone" else ""
                sec_block: dict[str, Any] = {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": (
                            f"• `{c.change_id}` [T{c.tier}] "
                            f"{_clip_item(c.summary, MAX_HOME_ITEM_CHARS)}{status_tag}"
                        ),
                    },
                }
                if getattr(c, "status", "applied") == "applied":
                    sec_block["accessory"] = {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Undo"},
                        "action_id": f"{ACTION_HOME_UNDO_PREFIX}{c.change_id}",
                        "value": c.change_id,
                    }
                blocks.append(sec_block)

    if can_add_site or sites:
        site_lines = (
            [
                f"• `{s['site_id']}` ({s['auth_mode']}) — creds: "
                f"{'Set' if s['credentials_set'] else 'Missing'} ({s['base_url']})"
                for s in (sites or [])[:8]
            ]
            if sites
            else ["_No browser sites configured yet._"]
        )
        blocks.extend(
            [
                {"type": "divider"},
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": "*Browser sites*\n" + "\n".join(site_lines),
                    },
                },
            ]
        )
        if can_add_site:
            blocks.append(
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "text": {"type": "plain_text", "text": "Add browser site"},
                            "action_id": ACTION_ADD_SITE,
                            "value": "add_site",
                        }
                    ],
                }
            )

    blocks.extend(
        [
            {"type": "divider"},
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "*Recent scheduled runs*\n" + "\n".join(runs_lines),
                },
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "*Recent tool approvals*\n" + "\n".join(approval_lines),
                },
            },
        ]
    )

    return {"type": "home", "blocks": blocks}


def build_add_site_modal() -> dict[str, Any]:
    """Modal to register a browser site (passwords are never collected through Slack)."""
    return {
        "type": "modal",
        "callback_id": VIEW_ADD_SITE,
        "title": {"type": "plain_text", "text": "Add browser site"},
        "submit": {"type": "plain_text", "text": "Save site"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": "url_block",
                "label": {"type": "plain_text", "text": "Site URL"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "url_input",
                    "placeholder": {"type": "plain_text", "text": "https://app.example.com"},
                },
            },
            {
                "type": "input",
                "block_id": "id_block",
                "optional": True,
                "label": {"type": "plain_text", "text": "Short name (optional)"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "id_input",
                    "placeholder": {"type": "plain_text", "text": "Auto-generated from URL"},
                },
            },
            {
                "type": "input",
                "block_id": "login_url_block",
                "optional": True,
                "label": {"type": "plain_text", "text": "Login URL (optional)"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "login_url_input",
                    "placeholder": {"type": "plain_text", "text": "Defaults to Site URL"},
                },
            },
            {
                "type": "input",
                "block_id": "mode_block",
                "label": {"type": "plain_text", "text": "Sign-in method"},
                "element": {
                    "type": "static_select",
                    "action_id": "mode_input",
                    "initial_option": {
                        "text": {"type": "plain_text", "text": "Password (macOS Keychain)"},
                        "value": "password",
                    },
                    "options": [
                        {
                            "text": {"type": "plain_text", "text": "Password (macOS Keychain)"},
                            "value": "password",
                        },
                        {
                            "text": {"type": "plain_text", "text": "Google or SSO (manual once)"},
                            "value": "manual_sso",
                        },
                    ],
                },
            },
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": (
                            "For security, passwords are never entered in Slack. "
                            "For password sites, run `agy-bot sites set-creds <name>` in Terminal."
                        ),
                    }
                ],
            },
        ],
    }


def build_edit_modal(filename: str, content: str, mtime_ns: int) -> dict[str, Any]:
    """Build a full editor modal (<=3000 chars) or safe append modal (>3000 chars)."""
    title = _FILE_TITLES.get(filename, f"Edit {filename}")[:24]
    if len(content) <= MAX_MODAL_TEXT_CHARS:
        metadata = json.dumps({"filename": filename, "mode": "replace", "mtime_ns": mtime_ns})
        return {
            "type": "modal",
            "callback_id": VIEW_EDIT_FILE,
            "private_metadata": metadata,
            "title": {"type": "plain_text", "text": title},
            "submit": {"type": "plain_text", "text": "Save changes"},
            "close": {"type": "plain_text", "text": "Cancel"},
            "blocks": [
                {
                    "type": "input",
                    "block_id": "content_block",
                    "label": {"type": "plain_text", "text": filename},
                    "element": {
                        "type": "plain_text_input",
                        "action_id": "content_input",
                        "multiline": True,
                        "initial_value": content,
                        "max_length": MAX_MODAL_TEXT_CHARS,
                    },
                }
            ],
        }

    # File exceeds Slack's 3,000-character modal input cap: never truncate!
    # Offer a safe Append Note modal with a tail preview and local path.
    metadata = json.dumps({"filename": filename, "mode": "append", "mtime_ns": mtime_ns})
    tail_preview = content[-600:].replace("```", "'''")
    return {
        "type": "modal",
        "callback_id": VIEW_EDIT_FILE,
        "private_metadata": metadata,
        "title": {"type": "plain_text", "text": f"Append to {filename}"[:24]},
        "submit": {"type": "plain_text", "text": "Append note"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"`{filename}` is {len(content):,} characters, which exceeds Slack's "
                        "3,000-character editor limit. Add a new note below to append it safely, "
                        f"or edit `workspace/{filename}` directly on your Mac."
                    ),
                },
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*Latest lines*\n```{tail_preview}```"},
            },
            {
                "type": "input",
                "block_id": "content_block",
                "label": {"type": "plain_text", "text": "Note to append"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "content_input",
                    "multiline": True,
                    "max_length": 2500,
                },
            },
        ],
    }


GatewayHealthProvider = Callable[[], Awaitable[list[GatewayHealth]]]
HeartbeatTrigger = Callable[[], Awaitable[None]]
NotifyUserCallback = Callable[[str], Awaitable[None]]


class SlackAppHomeController:
    """Manages Slack App Home publishing, quick actions, and safe Markdown modal saves."""

    def __init__(
        self,
        *,
        allowed_user_ids: set[str],
        core: BotCore,
        memory: MemoryStore,
        db: Database,
        get_gateway_health: GatewayHealthProvider,
        trigger_heartbeat: HeartbeatTrigger | None = None,
        notify_user: NotifyUserCallback | None = None,
        resolve_dm_channel: Callable[[], Awaitable[str]] | None = None,
        browser: Any | None = None,
        assistant: AssistantService | None = None,
        feedback: Any | None = None,
    ) -> None:
        self.allowed_user_ids = allowed_user_ids
        self.core = core
        self.memory = memory
        self.db = db
        self._get_gateway_health = get_gateway_health
        self._trigger_heartbeat = trigger_heartbeat
        self._notify_user = notify_user
        self._resolve_dm_channel = resolve_dm_channel
        self._browser = browser
        self.assistant = assistant
        self._feedback = feedback

    def set_browser_broker(self, browser: Any) -> None:
        self._browser = browser

    def set_heartbeat_trigger(self, trigger: HeartbeatTrigger) -> None:
        self._trigger_heartbeat = trigger

    def set_assistant(
        self, assistant: AssistantService | None, feedback: Any | None = None
    ) -> None:
        self.assistant = assistant
        if feedback is not None:
            self._feedback = feedback

    async def publish_home(self, user_id: str, client: Any) -> None:
        if user_id not in self.allowed_user_ids:
            await slack_call_with_retry(
                client.views_publish,
                user_id=user_id,
                view=build_restricted_home_view(),
            )
            return

        gateways = await self._get_gateway_health()
        recent_runs = await self.db.list_recent_job_runs(limit=5)
        recent_approvals = await self.db.list_recent_approvals(limit=5)
        sites = self._browser.list_sites_status() if self._browser is not None else None
        working_memory = None
        priorities = None
        pending_suggestions = None
        recent_changes = None
        if self.assistant is not None:
            working_memory = await self.assistant.list_working_memory(status="active")
            priorities = await self.assistant.list_priorities()
            pending_suggestions = await self.assistant.list_pending_suggestions(limit=5)
            recent_changes = await self.assistant.list_recent_changes(limit=5)

        view = build_owner_home_view(
            paused=self.core.paused,
            gateways=gateways,
            recent_runs=recent_runs,
            recent_approvals=recent_approvals,
            has_heartbeat_trigger=self._trigger_heartbeat is not None,
            sites=sites,
            can_add_site=self._browser is not None,
            working_memory=working_memory,
            priorities=priorities,
            pending_suggestions=pending_suggestions,
            recent_changes=recent_changes,
        )
        await slack_call_with_retry(client.views_publish, user_id=user_id, view=view)

    async def handle_toggle_pause(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        self.core.paused = not self.core.paused
        await self.publish_home(user_id, client)

    async def handle_run_heartbeat(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        if self._trigger_heartbeat is not None:
            await self._trigger_heartbeat()
        await self.publish_home(user_id, client)

    async def handle_new_dm_session(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        if self._resolve_dm_channel is not None:
            dm_channel = await self._resolve_dm_channel()
            await self.core.handle_message(context_key=f"dm:{dm_channel}", text="!new")
            if self._notify_user is not None:
                await self._notify_user(
                    "Started a fresh DM session and cleared session tool approvals."
                )
        await self.publish_home(user_id, client)

    async def handle_open_edit_modal(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        actions = body.get("actions") or []
        trigger_id = str(body.get("trigger_id", ""))
        if not actions or not trigger_id:
            return
        action_id = str(actions[0].get("action_id", ""))
        filename = _ACTION_TO_FILENAME.get(action_id)
        if not filename:
            return

        content, mtime_ns = self.memory.read_editable_file(filename)
        modal = build_edit_modal(filename, content, mtime_ns)
        await slack_call_with_retry(client.views_open, trigger_id=trigger_id, view=modal)

    async def handle_modal_submission(self, body: dict[str, Any], client: Any) -> bool:
        """Persist modal edits safely with optimistic mtime check and instant FTS5 re-index."""
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return False

        view = body.get("view") or {}
        meta = json.loads(str(view.get("private_metadata") or "{}"))
        filename = str(meta.get("filename", ""))
        mode = str(meta.get("mode", "replace"))
        expected_mtime = meta.get("mtime_ns")

        values = (view.get("state") or {}).get("values") or {}
        submitted_text = str(
            ((values.get("content_block") or {}).get("content_input") or {}).get("value") or ""
        )

        try:
            if mode == "append":
                if submitted_text.strip():
                    current, cur_mtime = self.memory.read_editable_file(filename)
                    sep = "\n" if current and not current.endswith("\n") else ""
                    new_content = f"{current}{sep}\n- {submitted_text.strip()}\n"
                    await self.memory.save_editable_file(
                        filename, new_content, expected_mtime_ns=cur_mtime
                    )
            else:
                await self.memory.save_editable_file(
                    filename,
                    submitted_text,
                    expected_mtime_ns=int(expected_mtime) if expected_mtime is not None else None,
                )
        except FileExistsError:
            logger.warning("Optimistic lock conflict saving %s from Slack modal", filename)
            if self._notify_user is not None:
                await self._notify_user(
                    f"Couldn't save changes to `{filename}` because the file changed on disk "
                    "while the editor was open. Reopen it from Home to edit the latest version."
                )
            return False

        if self.assistant is not None:
            await self.assistant.bump_state_rev(curated=True)

        await self.publish_home(user_id, client)
        return True

    async def handle_home_suggestion_approve(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        sug_id = str(((body.get("actions") or [{}])[0] or {}).get("value", "")).strip()
        ok = True
        msg = ""
        if sug_id and self._feedback is not None:
            ok, msg = await self._feedback.resolve_suggestion_and_sync(
                sug_id, action="approve", client=client
            )
        elif sug_id and self.assistant is not None:
            ok, msg, _ = await self.assistant.approve_suggestion(
                sug_id,
                static_vips=self.core.config.events.email_filters.vip_senders,
            )
        if not ok and msg and self._notify_user is not None:
            sug = await self.db.get_suggestion(sug_id) if sug_id else None
            if sug is not None and sug.status == "pending":
                await self._notify_user(msg)
        await self.publish_home(user_id, client)

    async def handle_home_suggestion_dismiss(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        sug_id = str(((body.get("actions") or [{}])[0] or {}).get("value", "")).strip()
        if sug_id and self._feedback is not None:
            await self._feedback.resolve_suggestion_and_sync(
                sug_id, action="dismiss", client=client
            )
        elif sug_id and self.assistant is not None:
            await self.assistant.dismiss_suggestion(sug_id)
        await self.publish_home(user_id, client)

    async def handle_home_undo(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        change_id = str(((body.get("actions") or [{}])[0] or {}).get("value", "")).strip()
        if change_id and self.assistant is not None:
            res = await self.assistant.undo(change_id)
            if not res.ok and res.conflict and self._notify_user is not None:
                await self._notify_user(res.message)
        await self.publish_home(user_id, client)

    async def handle_open_add_site_modal(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        trigger_id = str(body.get("trigger_id", ""))
        if user_id not in self.allowed_user_ids or not trigger_id:
            return
        await slack_call_with_retry(
            client.views_open, trigger_id=trigger_id, view=build_add_site_modal()
        )

    async def handle_add_site_submission(self, body: dict[str, Any], client: Any) -> bool:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return False

        values = ((body.get("view") or {}).get("state") or {}).get("values") or {}
        raw_url = str(((values.get("url_block") or {}).get("url_input") or {}).get("value") or "")
        raw_id = str(((values.get("id_block") or {}).get("id_input") or {}).get("value") or "")
        raw_login = str(
            ((values.get("login_url_block") or {}).get("login_url_input") or {}).get("value") or ""
        )
        mode = str(
            (
                ((values.get("mode_block") or {}).get("mode_input") or {}).get("selected_option")
                or {}
            ).get("value")
            or "password"
        )

        try:
            base_url = normalize_site_url(raw_url)
            login_url = normalize_site_url(raw_login) if raw_login.strip() else base_url
            site_id = raw_id.strip() or suggest_site_id(base_url)
            site_cfg = BrowserSiteConfig(
                base_url=base_url,
                login_url=login_url,
                auth_mode=mode,  # type: ignore[arg-type]
            )
            saved_id, validated_site = upsert_browser_site(
                self.core.config.base_dir, site_id, site_cfg
            )
            if self._browser is not None:
                self._browser.config.sites[saved_id] = validated_site
        except ValueError as exc:
            if self._notify_user is not None:
                await self._notify_user(f"Could not add browser site: {exc}")
            return False

        if self._notify_user is not None:
            if mode == "password":
                await self._notify_user(
                    f"Added site `{saved_id}` ({base_url}). "
                    f"Store its password in Keychain from Terminal:\n"
                    f"`cd {self.core.config.base_dir} && "
                    f".venv/bin/agy-bot sites set-creds {saved_id}`"
                )
            else:
                await self._notify_user(
                    f"Added SSO site `{saved_id}` ({base_url}). "
                    f"Run `!browse {saved_id}` to sign in once and save your session."
                )

        await self.publish_home(user_id, client)
        return True

    def register_on_gateway(self, gateway: Any) -> None:
        gateway.set_home_handler(self.publish_home)
        gateway.register_action_handler(ACTION_TOGGLE_PAUSE, self.handle_toggle_pause)
        gateway.register_action_handler(ACTION_RUN_HEARTBEAT, self.handle_run_heartbeat)
        gateway.register_action_handler(ACTION_NEW_DM_SESSION, self.handle_new_dm_session)
        gateway.register_action_handler(ACTION_EDIT_SOUL, self.handle_open_edit_modal)
        gateway.register_action_handler(ACTION_EDIT_USER, self.handle_open_edit_modal)
        gateway.register_action_handler(ACTION_EDIT_MEMORY, self.handle_open_edit_modal)
        gateway.register_action_handler(ACTION_EDIT_HEARTBEAT, self.handle_open_edit_modal)
        gateway.register_action_handler(ACTION_ADD_SITE, self.handle_open_add_site_modal)
        if hasattr(gateway, "register_action_pattern"):
            gateway.register_action_pattern(
                rf"^{ACTION_HOME_SUG_APPROVE_PREFIX}[a-zA-Z0-9_]+$",
                self.handle_home_suggestion_approve,
            )
            gateway.register_action_pattern(
                rf"^{ACTION_HOME_SUG_DISMISS_PREFIX}[a-zA-Z0-9_]+$",
                self.handle_home_suggestion_dismiss,
            )
            gateway.register_action_pattern(
                rf"^{ACTION_HOME_UNDO_PREFIX}[a-zA-Z0-9_]+$",
                self.handle_home_undo,
            )
        gateway.register_view_handler(VIEW_EDIT_FILE, self.handle_modal_submission)
        gateway.register_view_handler(VIEW_ADD_SITE, self.handle_add_site_submission)
