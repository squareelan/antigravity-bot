"""Slack Block Kit interactive approvals and in-flight turn cancellation (T13)."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from agy_bot.permissions import PermissionDecision, PermissionGate, PermissionRequest
from agy_bot.slack_stream import ACTION_CANCEL_TURN, slack_call_with_retry

logger = logging.getLogger("agy_bot.slack_approvals")

ACTION_ALLOW_ONCE = "agy_perm_allow_once"
ACTION_ALLOW_SESSION = "agy_perm_allow_session"
ACTION_DENY = "agy_perm_deny"

_ACTION_TO_DECISION = {
    ACTION_ALLOW_ONCE: (PermissionDecision.ALLOW_ONCE, "Approved once"),
    ACTION_ALLOW_SESSION: (PermissionDecision.ALLOW_SESSION, "Allowed for this session"),
    ACTION_DENY: (PermissionDecision.DENY, "Denied"),
}


@dataclass(frozen=True)
class _PostedCard:
    channel: str
    message_ts: str
    tool_name: str
    summary: str


def build_approval_blocks(approval_id: str, req: PermissionRequest) -> list[dict[str, Any]]:
    """Build a calm, concrete Block Kit permission card."""
    summary = req.summary().replace("```", "'''")
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*Approval needed*\nTool: `{req.tool_name}`\n```{summary}```",
            },
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Approve once"},
                    "style": "primary",
                    "action_id": ACTION_ALLOW_ONCE,
                    "value": approval_id,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Allow for session"},
                    "action_id": ACTION_ALLOW_SESSION,
                    "value": approval_id,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Deny"},
                    "style": "danger",
                    "action_id": ACTION_DENY,
                    "value": approval_id,
                },
            ],
        },
    ]


def build_resolved_blocks(tool_name: str, summary: str, status_text: str) -> list[dict[str, Any]]:
    safe_summary = summary.replace("```", "'''")
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"*{status_text}*\nTool: `{tool_name}`\n```{safe_summary}```"
                ),
            },
        }
    ]


CancelTurnCallback = Callable[[str], Awaitable[None]]


class SlackApprovalBridge:
    """Connects PermissionGate interactive prompts and Stop buttons to Slack Block Kit."""

    def __init__(
        self,
        *,
        permissions: PermissionGate,
        allowed_user_ids: set[str],
        get_client: Callable[[], Any],
        get_fallback_channel: Callable[[], Awaitable[str]],
        on_cancel_turn: CancelTurnCallback | None = None,
    ) -> None:
        self.permissions = permissions
        self.allowed_user_ids = allowed_user_ids
        self._get_client = get_client
        self._get_fallback_channel = get_fallback_channel
        self._on_cancel_turn = on_cancel_turn

        self._session_targets: dict[str, tuple[str, str]] = {}
        self._cards: dict[str, _PostedCard] = {}

    def bind_session_target(self, session_id: str, channel: str, thread_ts: str = "") -> None:
        if session_id and channel:
            self._session_targets[session_id] = (channel, thread_ts)

    async def on_permission_prompt(self, approval_id: str, req: PermissionRequest) -> None:
        """Post an interactive Block Kit approval card into the active Slack thread."""
        target = self._session_targets.get(req.session_id)
        if target is not None:
            channel, thread_ts = target
        else:
            channel = await self._get_fallback_channel()
            thread_ts = ""

        kwargs: dict[str, Any] = {
            "channel": channel,
            "text": f"Approval needed for {req.tool_name}",
            "blocks": build_approval_blocks(approval_id, req),
        }
        if thread_ts:
            kwargs["thread_ts"] = thread_ts

        resp = await slack_call_with_retry(self._get_client().chat_postMessage, **kwargs)
        self._cards[approval_id] = _PostedCard(
            channel=channel,
            message_ts=str(resp.get("ts", "")),
            tool_name=req.tool_name,
            summary=req.summary(),
        )

    async def on_permission_timeout(self, approval_id: str, req: PermissionRequest) -> None:
        """Update the Block Kit card when an approval request times out."""
        card = self._cards.pop(approval_id, None)
        if card is None or not card.message_ts:
            return
        with contextlib.suppress(Exception):
            await slack_call_with_retry(
                self._get_client().chat_update,
                channel=card.channel,
                ts=card.message_ts,
                text=f"Timed out — denied ({card.tool_name})",
                blocks=build_resolved_blocks(card.tool_name, card.summary, "Timed out — denied"),
            )

    async def handle_approval_action(self, body: dict[str, Any], client: Any) -> bool:
        """Handle Approve once / Allow for session / Deny clicks idempotently."""
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            logger.warning("Blocked unauthorized approval click from user %s", user_id)
            return False

        actions = body.get("actions") or []
        if not actions:
            return False
        action = actions[0]
        action_id = str(action.get("action_id", ""))
        approval_id = str(action.get("value", ""))
        mapping = _ACTION_TO_DECISION.get(action_id)
        if mapping is None or not approval_id:
            return False

        decision, label = mapping
        applied = self.permissions.resolve(approval_id, decision, decided_by=user_id)
        card = self._cards.pop(approval_id, None)

        channel = (
            card.channel
            if card is not None
            else str((body.get("channel") or {}).get("id", ""))
        )
        msg_ts = (
            card.message_ts
            if card is not None
            else str((body.get("message") or {}).get("ts", ""))
        )

        if channel and msg_ts:
            if applied and card is not None:
                blocks = build_resolved_blocks(card.tool_name, card.summary, label)
                text = f"{label}: {card.tool_name}"
            else:
                # Duplicate click or stale button from before a bot restart.
                tool_name = card.tool_name if card else "tool"
                summary = card.summary if card else "Request is no longer active."
                status_text = "Expired — request no longer active"
                blocks = build_resolved_blocks(tool_name, summary, status_text)
                text = status_text

            with contextlib.suppress(Exception):
                await slack_call_with_retry(
                    client.chat_update,
                    channel=channel,
                    ts=msg_ts,
                    text=text,
                    blocks=blocks,
                )
        return applied

    async def handle_cancel_action(self, body: dict[str, Any], client: Any) -> bool:
        """Handle in-flight Stop button clicks."""
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            logger.warning("Blocked unauthorized cancel click from user %s", user_id)
            return False

        actions = body.get("actions") or []
        if not actions:
            return False
        context_key = str(actions[0].get("value", ""))
        if not context_key:
            return False

        if self._on_cancel_turn is not None:
            await self._on_cancel_turn(context_key)

        channel = str((body.get("channel") or {}).get("id", ""))
        msg_ts = str((body.get("message") or {}).get("ts", ""))
        if channel and msg_ts:
            with contextlib.suppress(Exception):
                await slack_call_with_retry(
                    client.chat_update,
                    channel=channel,
                    ts=msg_ts,
                    text="_Stopping..._",
                    blocks=[],
                )
        return True

    def register_on_gateway(self, gateway: Any) -> None:
        gateway.register_action_handler(ACTION_ALLOW_ONCE, self.handle_approval_action)
        gateway.register_action_handler(ACTION_ALLOW_SESSION, self.handle_approval_action)
        gateway.register_action_handler(ACTION_DENY, self.handle_approval_action)
        gateway.register_action_handler(ACTION_CANCEL_TURN, self.handle_cancel_action)
