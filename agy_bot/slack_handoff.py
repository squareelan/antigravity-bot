"""Slack Block Kit handoff cards when a browser site needs manual sign-in or verification."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from agy_bot.browser_broker import BrowserAuthBroker, HandoffDecision, HandoffRequest
from agy_bot.slack_stream import slack_call_with_retry

logger = logging.getLogger("agy_bot.slack_handoff")

ACTION_HANDOFF_OPEN = "agy_handoff_open"
ACTION_HANDOFF_RESUME = "agy_handoff_resume"
ACTION_HANDOFF_CANCEL = "agy_handoff_cancel"


def build_handoff_blocks(handoff_id: str, req: HandoffRequest) -> list[dict[str, Any]]:
    """Build a calm, actionable Block Kit card asking the owner to complete manual sign-in."""
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"*Sign-in needed for `{req.site_id}`*\n"
                    f"{req.reason}\n"
                    f"Page: `{req.current_url or req.login_url}`"
                ),
            },
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Open browser to sign in"},
                    "style": "primary",
                    "action_id": ACTION_HANDOFF_OPEN,
                    "value": handoff_id,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "I've signed in — continue"},
                    "action_id": ACTION_HANDOFF_RESUME,
                    "value": handoff_id,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Cancel"},
                    "style": "danger",
                    "action_id": ACTION_HANDOFF_CANCEL,
                    "value": handoff_id,
                },
            ],
        },
    ]


def build_handoff_resolved_blocks(req: HandoffRequest, status_line: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*Browser sign-in (`{req.site_id}`)* — {status_line}",
            },
        }
    ]


@dataclass
class _PendingHandoff:
    handoff_id: str
    request: HandoffRequest
    future: asyncio.Future[HandoffDecision]
    channel: str = ""
    ts: str = ""


class SlackHandoffBridge:
    """Bridges BrowserAuthBroker manual sign-in handoffs to interactive Slack Block Kit cards."""

    def __init__(
        self,
        *,
        broker: BrowserAuthBroker,
        allowed_user_ids: set[str],
        get_client: Callable[[], Any],
        get_channel: Callable[[], Awaitable[str]],
        timeout_seconds: int = 600,
    ) -> None:
        self.broker = broker
        self.allowed_user_ids = allowed_user_ids
        self._get_client = get_client
        self._get_channel = get_channel
        self.timeout_seconds = timeout_seconds
        self._pending: dict[str, _PendingHandoff] = {}

    def register_on_gateway(self, gateway: Any) -> None:
        for action_id in (ACTION_HANDOFF_OPEN, ACTION_HANDOFF_RESUME, ACTION_HANDOFF_CANCEL):
            gateway.register_action_handler(action_id, self.handle_action)

    async def request_handoff(self, req: HandoffRequest) -> HandoffDecision:
        """Post Slack handoff card and wait (fail-closed) until resume, cancel, or timeout."""
        handoff_id = uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[HandoffDecision] = loop.create_future()
        pending = _PendingHandoff(handoff_id=handoff_id, request=req, future=fut)
        self._pending[handoff_id] = pending

        client = self._get_client()
        channel = await self._get_channel()
        pending.channel = channel
        res = await slack_call_with_retry(
            client.chat_postMessage,
            channel=channel,
            text=f"Sign-in needed for {req.site_id}: {req.reason}",
            blocks=build_handoff_blocks(handoff_id, req),
        )
        pending.ts = str(res.get("ts", ""))

        try:
            decision = await asyncio.wait_for(fut, timeout=float(self.timeout_seconds))
        except TimeoutError:
            decision = HandoffDecision.TIMEOUT
            await self.broker.close_headed_window(req.site_id)
            await self._update_card(
                pending, f"Timed out after {self.timeout_seconds}s without sign-in."
            )
        finally:
            self._pending.pop(handoff_id, None)

        return decision

    async def handle_action(self, body: dict[str, Any], client: Any) -> bool:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            logger.warning("Rejected browser handoff click from unauthorized user %s", user_id)
            return False

        actions = body.get("actions") or []
        if not actions:
            return False
        action_id = str(actions[0].get("action_id", ""))
        handoff_id = str(actions[0].get("value", ""))
        pending = self._pending.get(handoff_id)
        if pending is None or pending.future.done():
            return False

        if action_id == ACTION_HANDOFF_OPEN:
            await self.broker.open_headed_for_manual_login(
                pending.request.site_id,
                url=pending.request.login_url,
            )
            await self._update_card(
                pending,
                f"Opened Chrome window on your Mac for `{pending.request.site_id}`. "
                "Finish signing in there, then click *I've signed in — continue*.",
                keep_buttons=True,
            )
            return True

        if action_id == ACTION_HANDOFF_RESUME:
            pending.future.set_result(HandoffDecision.RESUME)
            await self._update_card(pending, "Resuming with your signed-in session.")
            return True

        if action_id == ACTION_HANDOFF_CANCEL:
            await self.broker.close_headed_window(pending.request.site_id)
            pending.future.set_result(HandoffDecision.CANCEL)
            await self._update_card(pending, "Cancelled by owner.")
            return True

        return False

    async def _update_card(
        self,
        pending: _PendingHandoff,
        status_line: str,
        *,
        keep_buttons: bool = False,
    ) -> None:
        if not pending.channel or not pending.ts:
            return
        client = self._get_client()
        if keep_buttons:
            blocks = build_handoff_blocks(pending.handoff_id, pending.request)
            blocks[0]["text"]["text"] = (
                f"*Sign-in needed for `{pending.request.site_id}`*\n{status_line}"
            )
        else:
            blocks = build_handoff_resolved_blocks(pending.request, status_line)
        await slack_call_with_retry(
            client.chat_update,
            channel=pending.channel,
            ts=pending.ts,
            text=status_line,
            blocks=blocks,
        )
