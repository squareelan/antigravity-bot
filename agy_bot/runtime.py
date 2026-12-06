"""Runtime composition root wiring EventBus, BotCore, Slack gateway, approvals & App Home."""

from __future__ import annotations

import logging
from typing import Any

from agy_bot.attachments import (
    AttachmentError,
    cleanup_expired_attachments,
    download_slack_file,
    format_attachment_prompt_note,
)
from agy_bot.browser_broker import BrowserAuthBroker, BrowserDriver
from agy_bot.config import AppConfig
from agy_bot.core import BotCore, CoreResponse
from agy_bot.db import Database
from agy_bot.email_gateway import EmailEventGateway, ImapFactory
from agy_bot.engine import AgyAcpEngine
from agy_bot.events import BotEvent, EventBus, EventKind
from agy_bot.memory import MemoryStore
from agy_bot.permissions import PermissionGate
from agy_bot.router import EventRouter
from agy_bot.scheduler import ScheduledEventGateway
from agy_bot.secrets import SecretKey, SecretStore
from agy_bot.slack_approvals import SlackApprovalBridge
from agy_bot.slack_format import markdown_to_mrkdwn, split_mrkdwn_chunks
from agy_bot.slack_gateway import SlackEventGateway
from agy_bot.slack_handoff import SlackHandoffBridge
from agy_bot.slack_home import SlackAppHomeController
from agy_bot.slack_stream import SlackStreamResponder, slack_call_with_retry

logger = logging.getLogger("agy_bot.runtime")


class BotRuntime:
    """Composes core engine, EventBus, Slack gateway, approvals, attachments, and App Home."""

    def __init__(
        self,
        *,
        config: AppConfig,
        secrets: SecretStore,
        db: Database,
        memory: MemoryStore,
        permissions: PermissionGate,
        engine: AgyAcpEngine,
        core: BotCore,
        bus: EventBus,
        slack: SlackEventGateway | None = None,
        approvals: SlackApprovalBridge | None = None,
        home: SlackAppHomeController | None = None,
        scheduler: ScheduledEventGateway | None = None,
        router: EventRouter | None = None,
        email: EmailEventGateway | None = None,
        browser: BrowserAuthBroker | None = None,
        handoff: SlackHandoffBridge | None = None,
    ) -> None:
        self.config = config
        self.secrets = secrets
        self.db = db
        self.memory = memory
        self.permissions = permissions
        self.engine = engine
        self.core = core
        self.bus = bus
        self.slack = slack
        self.approvals = approvals
        self.home = home
        self.scheduler = scheduler
        self.router = router
        self.email = email
        self.browser = browser
        self.handoff = handoff

    @classmethod
    def build(
        cls,
        *,
        config: AppConfig,
        secrets: SecretStore,
        db: Database,
        command_override: list[str] | None = None,
        slack_app: Any | None = None,
        imap_factory: ImapFactory | None = None,
        browser_driver: BrowserDriver | None = None,
        scheduler_poll_sec: float = 30.0,
    ) -> BotRuntime:
        memory = MemoryStore(config.bot.workspace_dir, db, config.bot.memory)
        memory.init_workspace()

        permissions = PermissionGate(
            config=config.bot.permissions,
            workspace_dir=config.bot.workspace_dir,
            base_dir=config.base_dir,
            db=db,
        )
        engine = AgyAcpEngine(
            config=config.bot.agy,
            workspace_dir=config.bot.workspace_dir,
            on_permission_request=permissions.handle_request,
            command_override=command_override,
        )
        core = BotCore(
            config=config,
            db=db,
            memory=memory,
            engine=engine,
            permissions=permissions,
        )
        bus = EventBus(db)

        slack: SlackEventGateway | None = None
        approvals: SlackApprovalBridge | None = None
        home: SlackAppHomeController | None = None

        if config.bot.slack.enabled:
            slack = SlackEventGateway(
                config=config.bot.slack,
                secrets=secrets,
                db=db,
                app=slack_app,
            )

            approvals = SlackApprovalBridge(
                permissions=permissions,
                allowed_user_ids=set(config.bot.slack.allowed_user_ids),
                get_client=lambda: slack.client,
                get_fallback_channel=slack.resolve_proactive_channel,
            )
            approvals.register_on_gateway(slack)
            permissions.set_handlers(
                on_prompt=approvals.on_permission_prompt,
                on_timeout=approvals.on_permission_timeout,
            )

            async def notify_owner(text: str) -> None:
                ch = await slack.resolve_proactive_channel()
                await slack_call_with_retry(slack.client.chat_postMessage, channel=ch, text=text)

            home = SlackAppHomeController(
                allowed_user_ids=set(config.bot.slack.allowed_user_ids),
                core=core,
                memory=memory,
                db=db,
                get_gateway_health=bus.gateway_health,
                notify_user=notify_owner,
                resolve_dm_channel=slack.resolve_proactive_channel,
            )
            home.register_on_gateway(slack)
            bus.register_gateway(slack)

        scheduler = ScheduledEventGateway(
            config=config.schedules,
            db=db,
            workspace_dir=config.bot.workspace_dir,
            is_paused=lambda: core.paused,
            poll_interval_sec=scheduler_poll_sec,
        )
        bus.register_gateway(scheduler)

        if home is not None:

            async def _home_trigger_heartbeat() -> None:
                await scheduler.trigger_heartbeat_now(manual=True)

            home.set_heartbeat_trigger(_home_trigger_heartbeat)

        browser = BrowserAuthBroker(
            config=config.bot.browser,
            secrets=secrets,
            driver=browser_driver,
        )
        if home is not None:
            home.set_browser_broker(browser)
        handoff: SlackHandoffBridge | None = None
        if slack is not None:
            handoff = SlackHandoffBridge(
                broker=browser,
                allowed_user_ids=set(config.bot.slack.allowed_user_ids),
                get_client=lambda: slack.client,
                get_channel=slack.resolve_proactive_channel,
                timeout_seconds=config.bot.browser.handoff_timeout_seconds,
            )
            handoff.register_on_gateway(slack)
            browser.set_handoff_handler(handoff.request_handoff)

        core.set_runtime_hooks(
            get_gateway_health=bus.gateway_health,
            trigger_heartbeat=lambda: scheduler.trigger_heartbeat_now(manual=True),
            list_sites=browser.list_sites_status,
            browse_site=browser.visit_site,
        )

        router = EventRouter(
            events_config=config.events,
            quiet_hours=config.schedules.quiet_hours,
            own_email=config.bot.email.imap_user,
        )
        email: EmailEventGateway | None = None
        if config.bot.email.enabled:
            on_email_auth_failure = None
            if slack is not None:

                async def _notify_email_auth(msg: str) -> None:
                    ch = await slack.resolve_proactive_channel()
                    await slack_call_with_retry(
                        slack.client.chat_postMessage, channel=ch, text=msg
                    )

                on_email_auth_failure = _notify_email_auth

            email = EmailEventGateway(
                config=config.bot.email,
                secrets=secrets,
                db=db,
                router=router,
                imap_factory=imap_factory,
                on_auth_failure=on_email_auth_failure,
            )
            bus.register_gateway(email)

        return cls(
            config=config,
            secrets=secrets,
            db=db,
            memory=memory,
            permissions=permissions,
            engine=engine,
            core=core,
            bus=bus,
            slack=slack,
            approvals=approvals,
            home=home,
            scheduler=scheduler,
            router=router,
            email=email,
            browser=browser,
            handoff=handoff,
        )

    async def start(self) -> None:
        await self.memory.sync_index()
        try:
            await self.engine.start()
        except Exception as exc:
            logger.warning("ACP pre-warm failed at startup (will retry on first turn): %s", exc)
        await self.bus.start(self.handle_event)

    async def stop(self) -> None:
        await self.bus.stop()
        if self.browser is not None:
            await self.browser.close_all()
        await self.engine.close()

    async def handle_event(self, event: BotEvent) -> Any:
        if event.source == "slack" and event.kind == EventKind.MESSAGE_RECEIVED:
            return await self._handle_slack_message(event)
        if event.kind == EventKind.SCHEDULE_MAINTENANCE:
            return await self._handle_maintenance(event)
        if event.kind in (
            EventKind.SCHEDULE_HEARTBEAT,
            EventKind.SCHEDULE_CRON,
            EventKind.EMAIL_RECEIVED,
        ):
            return await self._handle_proactive_event(event)
        return await self.core.handle_event(event)

    async def _handle_maintenance(self, event: BotEvent) -> int:
        job_id = str(event.payload.get("job_id", "maintenance"))
        try:
            removed = cleanup_expired_attachments(
                self.config.bot.workspace_dir,
                ttl_days=self.config.bot.memory.attachment_ttl_days,
            )
            await self.memory.sync_index()
            if removed:
                logger.info("Maintenance pruned %d expired attachment(s)", removed)
            return removed
        finally:
            if self.scheduler is not None:
                self.scheduler.mark_job_finished(job_id)

    async def _handle_proactive_event(self, event: BotEvent) -> CoreResponse:
        job_id = event.payload.get("job_id")
        run_id = event.payload.get("run_id")
        try:
            resp = await self.core.handle_event(event)
            if resp.suppressed:
                if run_id is not None:
                    await self.db.finish_job_run(
                        int(run_id), "no_action", "Suppressed (no action needed)"
                    )
                return resp

            if not resp.text.strip():
                if run_id is not None:
                    await self.db.finish_job_run(
                        int(run_id),
                        "failed",
                        f"Empty response (stop_reason={resp.stop_reason})",
                    )
                return resp

            if self.slack is not None:
                posted_ch, posted_ts = await self._post_proactive_to_slack(event, resp.text)
                if posted_ts and resp.session_id:
                    await self.db.upsert_session(
                        f"thread:{posted_ch}:{posted_ts}",
                        resp.session_id,
                        channel_id=posted_ch,
                        thread_ts=posted_ts,
                    )

            if run_id is not None:
                await self.db.finish_job_run(
                    int(run_id),
                    "delivered",
                    resp.text.strip().replace("\n", " ")[:240],
                )
            return resp
        except Exception as exc:
            if run_id is not None:
                await self.db.finish_job_run(int(run_id), "failed", str(exc)[:240])
            raise
        finally:
            if job_id and self.scheduler is not None:
                self.scheduler.mark_job_finished(str(job_id))

    async def _post_proactive_to_slack(self, event: BotEvent, text: str) -> tuple[str, str]:
        assert self.slack is not None
        channel = await self.slack.resolve_proactive_channel()
        body = markdown_to_mrkdwn(text)
        if event.kind == EventKind.EMAIL_RECEIVED:
            sender = str(event.payload.get("sender") or "Unknown sender").strip()
            subject = str(event.payload.get("subject") or "(no subject)").strip()
            prefix = f"*New email from {sender}* — {subject}\n\n"
            body = prefix + body

        chunks = split_mrkdwn_chunks(body, max_chars=self.config.bot.slack.max_chunk_chars)
        first_res = await slack_call_with_retry(
            self.slack.client.chat_postMessage,
            channel=channel,
            text=chunks[0],
        )
        posted_ts = str(first_res.get("ts", ""))
        for extra in chunks[1:]:
            kwargs: dict[str, Any] = {"channel": channel, "text": extra}
            if posted_ts:
                kwargs["thread_ts"] = posted_ts
            await slack_call_with_retry(self.slack.client.chat_postMessage, **kwargs)
        return channel, posted_ts

    async def _handle_slack_message(self, event: BotEvent) -> Any:
        assert self.slack is not None
        target = event.reply_target
        channel = target.channel if target else ""
        thread_ts = target.thread_ts if target else ""
        source_ts = str((target.extra if target else {}).get("message_ts", ""))
        raw_text = str(event.payload.get("text", "")).strip()
        files = event.payload.get("files") or []

        # Stage any Slack file attachments inside workspace/.attachments/ safely.
        attachment_notes = ""
        if files:
            bot_token = self.secrets.get(SecretKey.SLACK_BOT_TOKEN) or ""
            staged = []
            errors: list[str] = []
            for f in files:
                try:
                    staged.append(
                        await download_slack_file(
                            file_info=f,
                            bot_token=bot_token,
                            workspace_dir=self.config.bot.workspace_dir,
                            max_bytes=self.config.bot.memory.max_attachment_bytes,
                        )
                    )
                except AttachmentError as exc:
                    errors.append(f"{f.get('name', 'file')}: {exc}")
            attachment_notes = format_attachment_prompt_note(staged)
            if errors:
                err_note = "Could not attach: " + "; ".join(errors)
                attachment_notes = f"{attachment_notes}\n{err_note}".strip()

        combined_text = "\n\n".join(p for p in (raw_text, attachment_notes) if p).strip()
        if not combined_text:
            return None

        # Fast-path `!` commands without spinning up a streaming placeholder.
        if combined_text.startswith("!"):
            resp = await self.core.handle_message(
                context_key=event.context_key,
                text=combined_text,
                channel_id=channel,
                thread_ts=thread_ts,
            )
            if resp.text:
                formatted = markdown_to_mrkdwn(resp.text)
                kwargs: dict[str, Any] = {"channel": channel, "text": formatted}
                if thread_ts:
                    kwargs["thread_ts"] = thread_ts
                await slack_call_with_retry(self.slack.client.chat_postMessage, **kwargs)
            return resp

        responder = SlackStreamResponder(
            client=self.slack.client,
            channel=channel,
            thread_ts=thread_ts,
            source_message_ts=source_ts,
            update_interval_sec=self.config.bot.slack.stream_update_interval_sec,
            max_chunk_chars=self.config.bot.slack.max_chunk_chars,
        )
        await responder.start()

        def bind_session(sid: str) -> None:
            if self.approvals is not None:
                self.approvals.bind_session_target(sid, channel, thread_ts)

        try:
            resp = await self.core.handle_message(
                context_key=event.context_key,
                text=combined_text,
                channel_id=channel,
                thread_ts=thread_ts,
                on_update=responder.on_update,
                on_session_bound=bind_session,
            )
            await responder.finish(resp.text, cancelled=(resp.stop_reason == "cancelled"))
            return resp
        except Exception as exc:
            logger.exception("Failed handling Slack message in %s: %s", event.context_key, exc)
            await responder.fail("Couldn't complete this request. Try sending it again.")
            raise
