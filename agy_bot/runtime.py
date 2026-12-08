"""Runtime composition root wiring EventBus, AssistantService, BotCore, Slack & Consolidation."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

from agy_bot.assistant import AssistantService
from agy_bot.attachments import (
    AttachmentError,
    cleanup_expired_attachments,
    download_slack_file,
    format_attachment_prompt_note,
)
from agy_bot.browser_broker import BrowserAuthBroker, BrowserDriver
from agy_bot.config import AppConfig, UserRole
from agy_bot.consolidation import ConsolidationRunner, ExternalDigestProvider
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
from agy_bot.slack_feedback import SlackFeedbackController
from agy_bot.slack_format import markdown_to_mrkdwn, split_mrkdwn_chunks
from agy_bot.slack_gateway import SlackEventGateway
from agy_bot.slack_handoff import SlackHandoffBridge
from agy_bot.slack_home import SlackAppHomeController
from agy_bot.slack_stream import SlackStreamResponder, slack_call_with_retry

logger = logging.getLogger("agy_bot.runtime")


class BotRuntime:
    """Composes core engine, AssistantService, EventBus, Slack UX, consolidation & gateways."""

    def __init__(
        self,
        *,
        config: AppConfig,
        secrets: SecretStore,
        db: Database,
        memory: MemoryStore,
        assistant: AssistantService,
        permissions: PermissionGate,
        engine: AgyAcpEngine,
        core: BotCore,
        bus: EventBus,
        consolidation: ConsolidationRunner,
        slack: SlackEventGateway | None = None,
        approvals: SlackApprovalBridge | None = None,
        feedback: SlackFeedbackController | None = None,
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
        self.assistant = assistant
        self.permissions = permissions
        self.engine = engine
        self.core = core
        self.bus = bus
        self.consolidation = consolidation
        self.slack = slack
        self.approvals = approvals
        self.feedback = feedback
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
        external_digest_provider: ExternalDigestProvider | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> BotRuntime:
        memory = MemoryStore(config.bot.workspace_dir, db, config.bot.memory)
        memory.init_workspace()
        assistant = AssistantService(
            db=db,
            memory=memory,
            config=config.bot.assistant,
        )

        permissions = PermissionGate(
            config=config.bot.permissions,
            workspace_dir=config.bot.workspace_dir,
            base_dir=config.base_dir,
            db=db,
            learned_allowlist_provider=assistant.get_active_learned_allowlist,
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
            assistant=assistant,
        )
        bus = EventBus(db)

        router = EventRouter(
            events_config=config.events,
            quiet_hours=config.schedules.quiet_hours,
            own_email=config.bot.email.imap_user,
            filter_override_provider=assistant.get_email_filter_overrides,
        )

        effective_now = now_fn or (lambda: datetime.now().astimezone())
        consolidation = ConsolidationRunner(
            config=config.schedules.consolidation,
            quiet_hours=config.schedules.quiet_hours,
            db=db,
            memory=memory,
            assistant=assistant,
            engine=engine,
            static_read_tools=config.bot.permissions.auto_approve_read_tools,
            external_digest_provider=external_digest_provider,
            now_fn=effective_now,
        )

        slack: SlackEventGateway | None = None
        approvals: SlackApprovalBridge | None = None
        feedback: SlackFeedbackController | None = None
        home: SlackAppHomeController | None = None

        if config.bot.slack.enabled:
            admin_users = set(config.bot.slack.admin_user_ids())
            slack = SlackEventGateway(
                config=config.bot.slack,
                secrets=secrets,
                db=db,
                app=slack_app,
            )

            approvals = SlackApprovalBridge(
                permissions=permissions,
                allowed_user_ids=admin_users,
                get_client=lambda: slack.client,
                get_fallback_channel=slack.resolve_proactive_channel,
            )
            approvals.register_on_gateway(slack)
            permissions.set_handlers(
                on_prompt=approvals.on_permission_prompt,
                on_timeout=approvals.on_permission_timeout,
            )

            feedback = SlackFeedbackController(
                allowed_user_ids=admin_users,
                db=db,
                assistant=assistant,
                get_client=lambda: slack.client,
                resolve_channel=slack.resolve_proactive_channel,
                static_vip_senders=router.static_vip_senders,
            )
            feedback.register_on_gateway(slack)

            async def notify_owner(text: str) -> None:
                ch = await slack.resolve_proactive_channel()
                await slack_call_with_retry(slack.client.chat_postMessage, channel=ch, text=text)

            home = SlackAppHomeController(
                allowed_user_ids=admin_users,
                core=core,
                memory=memory,
                db=db,
                get_gateway_health=bus.gateway_health,
                notify_user=notify_owner,
                resolve_dm_channel=slack.resolve_proactive_channel,
                assistant=assistant,
                feedback=feedback,
            )
            feedback.set_home_refresh_callback(home.publish_home)
            home.register_on_gateway(slack)
            bus.register_gateway(slack)

        scheduler = ScheduledEventGateway(
            config=config.schedules,
            db=db,
            workspace_dir=config.bot.workspace_dir,
            is_paused=lambda: core.paused,
            now_fn=effective_now,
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
                allowed_user_ids=set(config.bot.slack.admin_user_ids()),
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
            run_consolidation=consolidation.run,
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
                now_fn=effective_now,
            )
            bus.register_gateway(email)

        return cls(
            config=config,
            secrets=secrets,
            db=db,
            memory=memory,
            assistant=assistant,
            permissions=permissions,
            engine=engine,
            core=core,
            bus=bus,
            consolidation=consolidation,
            slack=slack,
            approvals=approvals,
            feedback=feedback,
            home=home,
            scheduler=scheduler,
            router=router,
            email=email,
            browser=browser,
            handoff=handoff,
        )

    async def start(self) -> None:
        # Hydrate persisted email filter overrides and Signal 4 allowlist caches BEFORE
        # starting gateways/bus so the very first email or turn sees live rules!
        await self.assistant.load_caches()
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
        if event.kind == EventKind.SCHEDULE_CONSOLIDATION:
            return await self._handle_consolidation_event(event)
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

    async def _handle_consolidation_event(self, event: BotEvent) -> Any:
        job_id = str(event.payload.get("job_id", "consolidation"))
        run_id = event.payload.get("run_id")
        manual = bool(event.payload.get("manual", False))
        try:
            report = await self.consolidation.run(manual=manual)
            if report.should_notify and self.slack is not None:
                if report.summary_text:
                    ch = await self.slack.resolve_proactive_channel()
                    await slack_call_with_retry(
                        self.slack.client.chat_postMessage,
                        channel=ch,
                        text=markdown_to_mrkdwn(report.summary_text),
                    )
                if self.feedback is not None and report.all_created_suggestions:
                    await self.feedback.post_suggestion_cards(
                        report.all_created_suggestions,
                        max_cards=self.config.bot.assistant.max_dm_suggestion_cards_per_turn,
                    )

            if run_id is not None:
                if report.quiet_suppressed:
                    await self.db.finish_job_run(
                        int(run_id),
                        "quiet_suppressed",
                        "Updates persisted to App Home (DM suppressed during quiet hours)",
                    )
                elif report.should_notify:
                    await self.db.finish_job_run(
                        int(run_id),
                        "delivered",
                        report.summary_text.replace("\n", " ")[:240],
                    )
                else:
                    await self.db.finish_job_run(
                        int(run_id),
                        "no_action",
                        "Consolidation completed with no new updates",
                    )
            return report
        except Exception as exc:
            if run_id is not None:
                await self.db.finish_job_run(int(run_id), "failed", str(exc)[:240])
            raise
        finally:
            if self.scheduler is not None:
                self.scheduler.mark_job_finished(job_id)

    async def _handle_proactive_event(self, event: BotEvent) -> CoreResponse:
        job_id = event.payload.get("job_id")
        run_id = event.payload.get("run_id")
        if event.kind == EventKind.EMAIL_RECEIVED:
            source_kind = "email_alert"
        elif event.kind == EventKind.SCHEDULE_HEARTBEAT:
            source_kind = "heartbeat"
        else:
            source_kind = str(job_id or "cron")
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
                target_channel = str(event.payload.get("target_channel_id") or "").strip()
                if self.feedback is not None:
                    posted_ch, posted_ts, _ = await self.feedback.post_proactive_alert(
                        event_kind=event.kind.value,
                        text=resp.text,
                        sender=str(event.payload.get("sender") or ""),
                        sender_addr=str(event.payload.get("sender_address") or ""),
                        subject=str(event.payload.get("subject") or ""),
                        job_id=str(job_id or event.payload.get("rule_id") or ""),
                        channel_id=target_channel,
                        charts=resp.charts,
                    )
                else:
                    posted_ch, posted_ts = await self._post_proactive_to_slack(
                        event, resp.text, channel_id=target_channel
                    )
                if posted_ts and resp.session_id:
                    await self.db.upsert_session(
                        f"thread:{posted_ch}:{posted_ts}",
                        resp.session_id,
                        channel_id=posted_ch,
                        thread_ts=posted_ts,
                        is_tainted=True,
                        source_kind=source_kind,
                    )
                if self.feedback is not None and resp.created_suggestions:
                    await self.feedback.post_suggestion_cards(
                    resp.created_suggestions,
                    max_cards=self.config.bot.assistant.max_dm_suggestion_cards_per_turn,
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

    async def _post_proactive_to_slack(
        self, event: BotEvent, text: str, *, channel_id: str = ""
    ) -> tuple[str, str]:
        assert self.slack is not None
        channel = channel_id.strip() or await self.slack.resolve_proactive_channel()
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
        raw_role = str(event.payload.get("user_role", UserRole.ADMIN.value))
        try:
            user_role = UserRole(raw_role)
        except ValueError:
            user_role = UserRole.NORMAL

        if "is_private_admin_surface" in event.payload:
            is_private_admin = bool(event.payload["is_private_admin_surface"])
        else:
            is_private_admin = user_role == UserRole.ADMIN and bool(
                event.payload.get("is_dm", True)
            )
        is_tainted = bool(
            event.payload.get("is_tainted", False)
            or event.payload.get("thread_has_non_admin", False)
        )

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
                user_role=user_role,
                is_private_admin_surface=is_private_admin,
                is_tainted=is_tainted,
            )
            if resp.text:
                formatted = markdown_to_mrkdwn(resp.text)
                kwargs: dict[str, Any] = {"channel": channel, "text": formatted}
                if thread_ts:
                    kwargs["thread_ts"] = thread_ts
                await slack_call_with_retry(self.slack.client.chat_postMessage, **kwargs)
            if self.feedback is not None and resp.created_suggestions:
                await self.feedback.post_suggestion_cards(
                    resp.created_suggestions,
                    max_cards=self.config.bot.assistant.max_dm_suggestion_cards_per_turn,
                )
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
                user_role=user_role,
                is_private_admin_surface=is_private_admin,
                is_tainted=is_tainted,
            )
            await responder.finish(resp.text, cancelled=(resp.stop_reason == "cancelled"))
            if self.feedback is not None and resp.charts:
                await self.feedback.upload_charts(
                    channel=channel,
                    charts=resp.charts,
                    thread_ts=thread_ts,
                )
            if self.feedback is not None and resp.created_suggestions:
                await self.feedback.post_suggestion_cards(
                    resp.created_suggestions,
                    max_cards=self.config.bot.assistant.max_dm_suggestion_cards_per_turn,
                )
            return resp
        except Exception as exc:
            logger.exception("Failed handling Slack message in %s: %s", event.context_key, exc)
            await responder.fail("Couldn't complete this request. Try sending it again.")
            raise
