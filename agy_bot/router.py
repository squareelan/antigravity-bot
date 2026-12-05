"""Declarative EventRouter: deterministic pre-LLM filters, VIP bypass & untrusted framing."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parseaddr

from agy_bot.config import EventsConfig, QuietHoursConfig
from agy_bot.scheduler import is_in_quiet_hours


@dataclass(frozen=True)
class IncomingEmail:
    uid: int
    uidvalidity: int
    message_id: str
    sender: str
    subject: str
    date: str
    preview: str
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def sender_address(self) -> str:
        _, addr = parseaddr(self.sender)
        return (addr or self.sender).strip().lower()


@dataclass(frozen=True)
class EmailRouteDecision:
    should_process: bool
    reason: str
    is_vip: bool = False
    prompt: str = ""
    silence_tokens: tuple[str, ...] = ("NO_ACTION", "HEARTBEAT_OK")


def _escape_untrusted(value: str) -> str:
    """Prevent untrusted email text from breaking out of <untrusted_email> delimiters."""
    return value.replace("</untrusted_email>", "&lt;/untrusted_email&gt;")


class EventRouter:
    """Evaluates pre-LLM filters, quiet hours, VIP overrides, and safe prompt framing."""

    def __init__(
        self,
        *,
        events_config: EventsConfig,
        quiet_hours: QuietHoursConfig,
        own_email: str = "",
    ) -> None:
        self.events_config = events_config
        self.quiet_hours = quiet_hours
        self.own_email = own_email.strip().lower()

    def is_vip_sender(self, sender_addr: str) -> bool:
        addr = sender_addr.strip().lower()
        if not addr:
            return False
        return any(
            v.strip().lower() in addr
            for v in self.events_config.email_filters.vip_senders
            if v.strip()
        )

    def _is_ignored_sender(self, sender_addr: str) -> bool:
        addr = sender_addr.strip().lower()
        return any(
            ign.strip().lower() in addr
            for ign in self.events_config.email_filters.ignore_senders
            if ign.strip()
        )

    @staticmethod
    def _is_bulk_or_list(headers: dict[str, str]) -> bool:
        lowered = {k.lower(): v.strip().lower() for k, v in headers.items()}
        auto_sub = lowered.get("auto-submitted", "")
        if auto_sub and auto_sub != "no":
            return True
        if "list-unsubscribe" in lowered or "list-id" in lowered:
            return True
        precedence = lowered.get("precedence", "")
        if precedence in ("bulk", "list", "junk", "auto_reply"):
            return True
        return "x-auto-response-suppress" in lowered

    def route_email(self, email: IncomingEmail, *, now: datetime) -> EmailRouteDecision:
        """Deterministically filter or frame an incoming email without spending LLM tokens."""
        route = self.events_config.routes.get("email.received")
        if route is None or not route.enabled:
            return EmailRouteDecision(should_process=False, reason="route_disabled")

        sender_addr = email.sender_address
        vip = self.is_vip_sender(sender_addr)
        filters = self.events_config.email_filters

        if filters.skip_self_sent and self.own_email and sender_addr == self.own_email:
            return EmailRouteDecision(should_process=False, reason="self_sent", is_vip=vip)

        if not vip:
            if self._is_ignored_sender(sender_addr):
                return EmailRouteDecision(should_process=False, reason="ignored_sender")
            if filters.skip_bulk_and_lists and self._is_bulk_or_list(email.headers):
                return EmailRouteDecision(should_process=False, reason="bulk_or_list")

        if (
            route.respect_quiet_hours
            and is_in_quiet_hours(now, self.quiet_hours)
            and not (vip and route.allow_vip_during_quiet_hours)
        ):
            return EmailRouteDecision(should_process=False, reason="quiet_hours", is_vip=vip)

        prompt = route.prompt_template.format(
            sender=_escape_untrusted(email.sender),
            subject=_escape_untrusted(email.subject),
            date=_escape_untrusted(email.date),
            preview=_escape_untrusted(email.preview),
        )
        return EmailRouteDecision(
            should_process=True,
            reason="vip_match" if vip else "matched",
            is_vip=vip,
            prompt=prompt,
            silence_tokens=tuple(route.silence_tokens or ["NO_ACTION", "HEARTBEAT_OK"]),
        )
