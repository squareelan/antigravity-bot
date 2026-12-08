"""Slack Block Kit feedback cards for proactive alerts and Tier 3 DM suggestion approvals."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from agy_bot.assistant import (
    AssistantService,
    _matches_static_pattern,
    is_valid_email_address,
)
from agy_bot.charts import ChartSpec, render_charts_safe
from agy_bot.db import AlertCardRecord, Database, SuggestionRecord
from agy_bot.slack_format import markdown_to_slack_block_pages
from agy_bot.slack_stream import slack_call_with_retry

logger = logging.getLogger("agy_bot.slack_feedback")

MAX_SECTION_TEXT_CHARS = 2900
MAX_SUGGESTION_CARDS_PER_TURN = 5

ACTION_ALERT_USEFUL_PREFIX = "alert_useful_"
ACTION_ALERT_NOISY_PREFIX = "alert_noisy_"
ACTION_ALERT_MUTE_PREFIX = "alert_mute_"
ACTION_ALERT_UNDO_MUTE_PREFIX = "alert_undo_mute_"
ACTION_SUG_APPROVE_PREFIX = "sug_approve_"
ACTION_SUG_DISMISS_PREFIX = "sug_dismiss_"


def _is_message_not_found_error(exc: Exception) -> bool:
    text = str(exc).lower()
    if "message_not_found" in text or "channel_not_found" in text:
        return True
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        return str(resp.get("error", "")).lower() in ("message_not_found", "channel_not_found")
    return False


def _clip(text: str, limit: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def build_alert_chunk_blocks(
    chunk_text: str,
    *,
    alert_id: str,
    include_actions: bool,
    can_mute_sender: bool,
    status_note: str = "",
    show_only_mute: bool = False,
    show_undo_mute: bool = False,
) -> list[dict[str, Any]]:
    """Build <=2900-char Block Kit section blocks + compact feedback action row."""
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": _clip(chunk_text, MAX_SECTION_TEXT_CHARS)},
        }
    ]
    if status_note:
        blocks.append(
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": _clip(status_note, 500)}],
            }
        )
    if include_actions:
        elements: list[dict[str, Any]] = []
        if show_undo_mute:
            elements.append(
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Undo mute"},
                    "action_id": f"{ACTION_ALERT_UNDO_MUTE_PREFIX}{alert_id}",
                    "value": alert_id,
                }
            )
        elif show_only_mute:
            if can_mute_sender:
                elements.append(
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Mute sender"},
                        "style": "danger",
                        "action_id": f"{ACTION_ALERT_MUTE_PREFIX}{alert_id}",
                        "value": alert_id,
                    }
                )
        else:
            elements.extend(
                [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Useful"},
                        "action_id": f"{ACTION_ALERT_USEFUL_PREFIX}{alert_id}",
                        "value": alert_id,
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Too noisy"},
                        "action_id": f"{ACTION_ALERT_NOISY_PREFIX}{alert_id}",
                        "value": alert_id,
                    },
                ]
            )
            if can_mute_sender:
                elements.append(
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Mute sender"},
                        "action_id": f"{ACTION_ALERT_MUTE_PREFIX}{alert_id}",
                        "value": alert_id,
                    }
                )
        if elements:
            blocks.append({"type": "actions", "elements": elements})
    return blocks


def build_suggestion_card_blocks(
    sug: SuggestionRecord,
    *,
    resolved_note: str = "",
) -> list[dict[str, Any]]:
    """Build a Tier 3 DM suggestion Approve/Dismiss card (or resolved status card)."""
    header = f"*Suggested update* (`{sug.kind}` · `{sug.id}`)"
    body = f"{header}\n*{_clip(sug.title, 140)}*\n{_clip(sug.detail, 600)}"
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": _clip(body, MAX_SECTION_TEXT_CHARS)}}
    ]
    if resolved_note:
        blocks.append(
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": _clip(resolved_note, 500)}],
            }
        )
    if sug.status == "pending":
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Approve"},
                        "style": "primary",
                        "action_id": f"{ACTION_SUG_APPROVE_PREFIX}{sug.id}",
                        "value": sug.id,
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Dismiss"},
                        "action_id": f"{ACTION_SUG_DISMISS_PREFIX}{sug.id}",
                        "value": sug.id,
                    },
                ],
            }
        )
    elif not resolved_note:
        blocks.append(
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": f"Status: `{sug.status}`"}],
            }
        )
    return blocks


class SlackFeedbackController:
    """Posts proactive alert feedback cards + Tier 3 DM suggestion cards & handles clicks."""

    def __init__(
        self,
        *,
        allowed_user_ids: set[str],
        db: Database,
        assistant: AssistantService,
        get_client: Callable[[], Any],
        resolve_channel: Callable[[], Awaitable[str]],
        static_vip_senders: Callable[[], Iterable[str]] = lambda: (),
        on_home_refresh: Callable[[str, Any], Awaitable[None]] | None = None,
    ) -> None:
        self.allowed_user_ids = allowed_user_ids
        self.db = db
        self.assistant = assistant
        self._get_client = get_client
        self._resolve_channel = resolve_channel
        self._static_vip_senders = static_vip_senders
        self._on_home_refresh = on_home_refresh
        self._card_lock = asyncio.Lock()

    def set_home_refresh_callback(
        self, callback: Callable[[str, Any], Awaitable[None]] | None
    ) -> None:
        self._on_home_refresh = callback

    async def upload_charts(
        self,
        *,
        channel: str,
        charts: Sequence[ChartSpec],
        thread_ts: str = "",
    ) -> int:
        """Render and upload PNG charts to Slack via `files_upload_v2` (non-fatal on scope err)."""
        if not charts:
            return 0
        rendered = render_charts_safe(charts)
        if not rendered:
            return 0
        client = self._get_client()
        uploaded = 0
        for filename, title, png_bytes in rendered:
            kwargs: dict[str, Any] = {
                "channel": channel,
                "content": png_bytes,
                "filename": filename,
                "title": title,
            }
            if thread_ts:
                kwargs["thread_ts"] = thread_ts
            try:
                await slack_call_with_retry(client.files_upload_v2, **kwargs)
                uploaded += 1
            except Exception as exc:
                logger.warning("Chart upload failed for %s (%s): %s", filename, channel, exc)
                if "missing_scope" in str(exc).lower():
                    break
        return uploaded

    async def post_proactive_alert(
        self,
        *,
        event_kind: str,
        text: str,
        sender: str = "",
        sender_addr: str = "",
        subject: str = "",
        job_id: str = "",
        channel_id: str = "",
        charts: Sequence[ChartSpec] = (),
    ) -> tuple[str, str, str]:
        """Post a rich Block Kit proactive alert (headers, dividers, tables, charts, feedback).

        Returns `(channel_id, root_ts, alert_id)`.
        """
        client = self._get_client()
        channel = channel_id.strip() or await self._resolve_channel()
        raw_text = text.strip()
        if event_kind == "email.received":
            label = (sender or sender_addr or "Unknown sender").strip()
            subj = (subject or "(no subject)").strip()
            raw_text = f"**New email from {label}** — {subj}\n\n{raw_text}"

        pages = markdown_to_slack_block_pages(
            raw_text,
            max_section_chars=MAX_SECTION_TEXT_CHARS,
            max_blocks_per_page=38,
            max_chars_per_page=MAX_SECTION_TEXT_CHARS,
        )
        if not pages:
            return channel, "", ""

        alert_id = f"alt_{uuid.uuid4().hex[:8]}"
        norm_addr = sender_addr.strip().lower()
        can_mute = is_valid_email_address(norm_addr)

        root_ts = ""
        final_ts = ""
        for idx, (page_blocks, fallback_text) in enumerate(pages):
            is_last = idx == len(pages) - 1
            blocks = list(page_blocks)
            if is_last:
                # Reuse action-row builder cleanly without duplicating section text.
                action_tail = build_alert_chunk_blocks(
                    "placeholder",
                    alert_id=alert_id,
                    include_actions=True,
                    can_mute_sender=can_mute,
                )
                blocks.extend(b for b in action_tail if b.get("type") == "actions")
            kwargs: dict[str, Any] = {
                "channel": channel,
                "text": fallback_text,
                "blocks": blocks,
            }
            if idx > 0 and root_ts:
                kwargs["thread_ts"] = root_ts
            res = await slack_call_with_retry(client.chat_postMessage, **kwargs)
            ts = str(res.get("ts", ""))
            if idx == 0:
                root_ts = ts
            if is_last:
                final_ts = ts

        if charts:
            # Post visual charts directly into the target channel (inline visibility!)
            # when posting to a dedicated channel, or in the thread if it's a multi-page DM.
            chart_thread = "" if channel_id.strip() else (root_ts if len(pages) > 1 else "")
            await self.upload_charts(channel=channel, charts=charts, thread_ts=chart_thread)

        if final_ts:
            await self.db.upsert_alert_card(
                AlertCardRecord(
                    alert_id=alert_id,
                    channel_id=channel,
                    message_ts=final_ts,
                    root_ts=root_ts or final_ts,
                    event_kind=event_kind,
                    sender_addr=norm_addr if can_mute else "",
                    subject=subject[:200],
                    job_id=job_id[:80],
                    rating="",
                    mute_change_id="",
                    status="active",
                    created_at=datetime.now(UTC).isoformat(),
                )
            )
        return channel, root_ts, alert_id

    async def post_suggestion_cards(
        self,
        suggestions: Sequence[SuggestionRecord],
        *,
        max_cards: int = MAX_SUGGESTION_CARDS_PER_TURN,
    ) -> int:
        """Post up to `max_cards` Tier 3 DM Approve/Dismiss suggestion cards and save DM refs."""
        if not suggestions:
            return 0
        client = self._get_client()
        channel = await self._resolve_channel()
        posted = 0
        for sug in list(suggestions)[:max_cards]:
            if sug.status != "pending":
                continue
            blocks = build_suggestion_card_blocks(sug)
            fallback = f"Suggested update ({sug.kind}): {sug.title} — {sug.detail[:200]}"
            res = await slack_call_with_retry(
                client.chat_postMessage,
                channel=channel,
                text=fallback,
                blocks=blocks,
            )
            ts = str(res.get("ts", ""))
            if ts:
                await self.db.update_suggestion_dm_ref(sug.id, channel, ts)
                posted += 1
        return posted

    async def _safe_chat_update(
        self,
        client: Any,
        *,
        channel: str,
        ts: str,
        text: str,
        blocks: list[dict[str, Any]],
    ) -> None:
        if not channel or not ts:
            return
        try:
            await slack_call_with_retry(
                client.chat_update,
                channel=channel,
                ts=ts,
                text=text,
                blocks=blocks,
            )
        except Exception as exc:
            if _is_message_not_found_error(exc):
                logger.debug("Ignoring stale Slack message update for %s/%s", channel, ts)
                return
            logger.warning("Failed updating Slack card %s/%s: %s", channel, ts, exc)

    @staticmethod
    def _extract_body_text(body: dict[str, Any], fallback: str) -> str:
        msg = body.get("message") or {}
        for blk in msg.get("blocks") or []:
            if blk.get("type") == "section":
                txt = str((blk.get("text") or {}).get("text") or "").strip()
                if txt:
                    return txt
        raw = str(msg.get("text") or "").strip()
        return raw or fallback

    def _render_existing_card_blocks(
        self, card: AlertCardRecord, section_text: str
    ) -> list[dict[str, Any]]:
        """Render the current persisted state of an alert card idempotently."""
        if card.status == "muted":
            note = f"Muted `{card.sender_addr}` (`{card.mute_change_id}`)."
            if _matches_static_pattern(card.sender_addr, self._static_vip_senders()):
                note = (
                    f"{note} Note: `{card.sender_addr}` is also listed statically under "
                    "`vip_senders` in `events.yaml`; the learned mute overrides it, or remove it "
                    "from `events.yaml`."
                )
            return build_alert_chunk_blocks(
                section_text,
                alert_id=card.alert_id,
                include_actions=bool(card.mute_change_id),
                can_mute_sender=False,
                show_undo_mute=bool(card.mute_change_id),
                status_note=note,
            )
        if card.status == "unmuted":
            return build_alert_chunk_blocks(
                section_text,
                alert_id=card.alert_id,
                include_actions=False,
                can_mute_sender=False,
                status_note=f"Mute for `{card.sender_addr}` was reverted.",
            )
        if card.rating == "too_noisy":
            can_mute = is_valid_email_address(card.sender_addr)
            return build_alert_chunk_blocks(
                section_text,
                alert_id=card.alert_id,
                include_actions=can_mute,
                can_mute_sender=can_mute,
                show_only_mute=True,
                status_note="Marked *Too noisy* — I'll factor this into noise filtering.",
            )
        if card.rating == "useful":
            return build_alert_chunk_blocks(
                section_text,
                alert_id=card.alert_id,
                include_actions=False,
                can_mute_sender=False,
                status_note="Marked *Useful* — thanks, I'll keep surfacing similar updates.",
            )
        return build_alert_chunk_blocks(
            section_text,
            alert_id=card.alert_id,
            include_actions=True,
            can_mute_sender=is_valid_email_address(card.sender_addr),
        )

    async def handle_alert_useful(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        alert_id = str(((body.get("actions") or [{}])[0] or {}).get("value", "")).strip()
        async with self._card_lock:
            card = await self.db.get_alert_card(alert_id)
            if card is None:
                return
            section_text = self._extract_body_text(body, card.subject or "Alert")
            if card.status != "active" or card.rating:
                blocks = self._render_existing_card_blocks(card, section_text)
            else:
                source = "gmail" if card.event_kind == "email.received" else card.event_kind
                await self.db.record_alert_feedback_if_new(
                    alert_id=card.alert_id,
                    source=source,
                    sender_addr=card.sender_addr,
                    job_id=card.job_id,
                    rating="useful",
                )
                await self.db.update_alert_card(card.alert_id, rating="useful", status="rated")
                blocks = build_alert_chunk_blocks(
                    section_text,
                    alert_id=card.alert_id,
                    include_actions=False,
                    can_mute_sender=False,
                    status_note="Marked *Useful* — thanks, I'll keep surfacing similar updates.",
                )
        await self._safe_chat_update(
            client,
            channel=card.channel_id,
            ts=card.message_ts,
            text=section_text,
            blocks=blocks,
        )

    async def handle_alert_noisy(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        alert_id = str(((body.get("actions") or [{}])[0] or {}).get("value", "")).strip()
        async with self._card_lock:
            card = await self.db.get_alert_card(alert_id)
            if card is None:
                return
            section_text = self._extract_body_text(body, card.subject or "Alert")
            if card.status != "active" or card.rating:
                blocks = self._render_existing_card_blocks(card, section_text)
            else:
                source = "gmail" if card.event_kind == "email.received" else card.event_kind
                await self.db.record_alert_feedback_if_new(
                    alert_id=card.alert_id,
                    source=source,
                    sender_addr=card.sender_addr,
                    job_id=card.job_id,
                    rating="too_noisy",
                )
                await self.db.update_alert_card(card.alert_id, rating="too_noisy", status="rated")
                can_mute = is_valid_email_address(card.sender_addr)
                blocks = build_alert_chunk_blocks(
                    section_text,
                    alert_id=card.alert_id,
                    include_actions=can_mute,
                    can_mute_sender=can_mute,
                    show_only_mute=True,
                    status_note="Marked *Too noisy* — I'll factor this into noise filtering.",
                )
        await self._safe_chat_update(
            client,
            channel=card.channel_id,
            ts=card.message_ts,
            text=section_text,
            blocks=blocks,
        )

    async def handle_alert_mute(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        alert_id = str(((body.get("actions") or [{}])[0] or {}).get("value", "")).strip()
        mutated = False
        async with self._card_lock:
            card = await self.db.get_alert_card(alert_id)
            if card is None or not is_valid_email_address(card.sender_addr):
                return
            section_text = self._extract_body_text(body, card.subject or "Alert")
            if card.status not in ("active", "rated"):
                blocks = self._render_existing_card_blocks(card, section_text)
            else:
                rec, chg, warn = await self.assistant.set_email_filter(
                    kind="mute",
                    raw_pattern=card.sender_addr,
                    tier=2,
                    provenance="alert_mute_button",
                    static_vips=self._static_vip_senders(),
                )
                await self.db.update_alert_card(
                    card.alert_id, status="muted", mute_change_id=chg.change_id
                )
                mutated = True
                note = f"Muted `{rec.pattern}` (`{chg.change_id}`)."
                if warn:
                    note = f"{note} {warn}"
                blocks = build_alert_chunk_blocks(
                    section_text,
                    alert_id=card.alert_id,
                    include_actions=True,
                    can_mute_sender=False,
                    show_undo_mute=True,
                    status_note=note,
                )
        await self._safe_chat_update(
            client,
            channel=card.channel_id,
            ts=card.message_ts,
            text=section_text,
            blocks=blocks,
        )
        if mutated and self._on_home_refresh is not None:
            await self._on_home_refresh(user_id, client)

    async def handle_alert_undo_mute(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        alert_id = str(((body.get("actions") or [{}])[0] or {}).get("value", "")).strip()
        mutated = False
        async with self._card_lock:
            card = await self.db.get_alert_card(alert_id)
            if card is None:
                return
            section_text = self._extract_body_text(body, card.subject or "Alert")
            if card.status == "muted" and card.mute_change_id:
                res = await self.assistant.undo(card.mute_change_id)
                if res.ok:
                    await self.db.update_alert_card(card.alert_id, status="unmuted")
                    mutated = True
                    note = f"Reverted mute for `{card.sender_addr}` (`{card.mute_change_id}`)."
                else:
                    note = res.message
            else:
                note = f"Mute for `{card.sender_addr}` was already reverted."
            blocks = build_alert_chunk_blocks(
                section_text,
                alert_id=card.alert_id,
                include_actions=False,
                can_mute_sender=False,
                status_note=note,
            )
        await self._safe_chat_update(
            client,
            channel=card.channel_id,
            ts=card.message_ts,
            text=section_text,
            blocks=blocks,
        )
        if mutated and self._on_home_refresh is not None:
            await self._on_home_refresh(user_id, client)

    async def resolve_suggestion_and_sync(
        self,
        suggestion_id: str,
        *,
        action: Literal["approve", "dismiss"],
        client: Any,
    ) -> tuple[bool, str]:
        """Atomically approve or dismiss a suggestion and sync its DM card if present."""
        if action == "approve":
            ok, msg, _ = await self.assistant.approve_suggestion(
                suggestion_id,
                static_vips=self._static_vip_senders(),
            )
        else:
            ok, msg = await self.assistant.dismiss_suggestion(suggestion_id)

        sug = await self.db.get_suggestion(suggestion_id.strip())
        if sug is not None and sug.dm_channel and sug.dm_message_ts:
            blocks = build_suggestion_card_blocks(sug, resolved_note=msg)
            await self._safe_chat_update(
                client,
                channel=sug.dm_channel,
                ts=sug.dm_message_ts,
                text=msg,
                blocks=blocks,
            )
        return ok, msg

    async def handle_suggestion_approve(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        sug_id = str(((body.get("actions") or [{}])[0] or {}).get("value", "")).strip()
        if not sug_id:
            return
        await self.resolve_suggestion_and_sync(sug_id, action="approve", client=client)
        if self._on_home_refresh is not None:
            await self._on_home_refresh(user_id, client)

    async def handle_suggestion_dismiss(self, body: dict[str, Any], client: Any) -> None:
        user_id = str((body.get("user") or {}).get("id", ""))
        if user_id not in self.allowed_user_ids:
            return
        sug_id = str(((body.get("actions") or [{}])[0] or {}).get("value", "")).strip()
        if not sug_id:
            return
        await self.resolve_suggestion_and_sync(sug_id, action="dismiss", client=client)
        if self._on_home_refresh is not None:
            await self._on_home_refresh(user_id, client)

    def register_on_gateway(self, gateway: Any) -> None:
        gateway.register_action_pattern(
            rf"^{ACTION_ALERT_USEFUL_PREFIX}[a-zA-Z0-9_]+$", self.handle_alert_useful
        )
        gateway.register_action_pattern(
            rf"^{ACTION_ALERT_NOISY_PREFIX}[a-zA-Z0-9_]+$", self.handle_alert_noisy
        )
        gateway.register_action_pattern(
            rf"^{ACTION_ALERT_MUTE_PREFIX}[a-zA-Z0-9_]+$", self.handle_alert_mute
        )
        gateway.register_action_pattern(
            rf"^{ACTION_ALERT_UNDO_MUTE_PREFIX}[a-zA-Z0-9_]+$", self.handle_alert_undo_mute
        )
        gateway.register_action_pattern(
            rf"^{ACTION_SUG_APPROVE_PREFIX}[a-zA-Z0-9_]+$", self.handle_suggestion_approve
        )
        gateway.register_action_pattern(
            rf"^{ACTION_SUG_DISMISS_PREFIX}[a-zA-Z0-9_]+$", self.handle_suggestion_dismiss
        )
