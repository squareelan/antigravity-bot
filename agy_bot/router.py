"""Declarative EventRouter: deterministic pre-LLM filters, VIP overrides & untrusted framing."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parseaddr

from agy_bot.config import EmailMatchRuleConfig, EventsConfig, QuietHoursConfig
from agy_bot.directives import escape_untrusted_text
from agy_bot.scheduler import is_in_quiet_hours

FilterOverrideProvider = Callable[[], tuple[set[str], set[str]]]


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
    rule_id: str = ""
    target_channel_id: str = ""
    allow_network_read: bool = False
    allow_aside_read: bool = False
    allowed_gsheets_write_ids: tuple[str, ...] = ()


def _escape_untrusted(value: str) -> str:
    """Case-insensitively neutralize closing email delimiters and `<ollie_actions>` tags."""
    return escape_untrusted_text(value, "untrusted_email")


def _domain_pattern(sender_addr: str) -> str:
    addr = sender_addr.strip().lower()
    if "@" not in addr:
        return ""
    return f"@{addr.rsplit('@', 1)[1]}"


class EventRouter:
    """Evaluates pre-LLM filters, live overrides, quiet hours, VIP bypass & safe framing."""

    def __init__(
        self,
        *,
        events_config: EventsConfig,
        quiet_hours: QuietHoursConfig,
        own_email: str = "",
        filter_override_provider: FilterOverrideProvider | None = None,
    ) -> None:
        self.events_config = events_config
        self.quiet_hours = quiet_hours
        self.own_email = own_email.strip().lower()
        self._filter_override_provider = filter_override_provider

    def set_filter_override_provider(self, provider: FilterOverrideProvider | None) -> None:
        self._filter_override_provider = provider

    def static_vip_senders(self) -> tuple[str, ...]:
        return tuple(v.strip() for v in self.events_config.email_filters.vip_senders if v.strip())

    def static_ignore_senders(self) -> tuple[str, ...]:
        return tuple(
            v.strip() for v in self.events_config.email_filters.ignore_senders if v.strip()
        )

    def _get_overrides(self) -> tuple[set[str], set[str]]:
        if self._filter_override_provider is None:
            return set(), set()
        muted, vips = self._filter_override_provider()
        return (
            {m.strip().lower() for m in muted if m.strip()},
            {v.strip().lower() for v in vips if v.strip()},
        )

    def _is_static_vip(self, addr: str) -> bool:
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

    def is_vip_sender(self, sender_addr: str) -> bool:
        """Consistent VIP check honoring live exact/domain mute & VIP precedence."""
        _, parsed = parseaddr(sender_addr)
        addr = (parsed or sender_addr).strip().lower()
        if not addr:
            return False
        dom = _domain_pattern(addr)
        muted, learned_vips = self._get_overrides()

        # Precedence: exact mute > exact VIP > domain mute > domain VIP or static VIP.
        if addr in muted:
            return False
        if addr in learned_vips:
            return True
        if dom and dom in muted:
            return False
        if dom and dom in learned_vips:
            return True
        return self._is_static_vip(addr)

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

    @staticmethod
    def _matches_custom_rule(rule: EmailMatchRuleConfig, email: IncomingEmail) -> bool:
        if not rule.enabled:
            return False
        sender_hay = f"{email.sender} {email.sender_address}".lower()
        subj_hay = email.subject.lower()
        body_hay = email.preview.lower()
        both_hay = f"{subj_hay}\n{body_hay}"
        if rule.from_contains and not any(t.lower() in sender_hay for t in rule.from_contains):
            return False
        if rule.subject_contains and not any(t.lower() in subj_hay for t in rule.subject_contains):
            return False
        if rule.body_contains and not any(t.lower() in body_hay for t in rule.body_contains):
            return False
        if not rule.subject_or_body_contains:
            return True
        return any(t.lower() in both_hay for t in rule.subject_or_body_contains)

    def route_email(self, email: IncomingEmail, *, now: datetime) -> EmailRouteDecision:
        """Deterministically filter or frame an incoming email without spending LLM tokens."""
        sender_addr = email.sender_address
        dom = _domain_pattern(sender_addr)
        filters = self.events_config.email_filters
        muted, learned_vips = self._get_overrides()

        # 1. Self-sent filter always wins.
        if filters.skip_self_sent and self.own_email and sender_addr == self.own_email:
            return EmailRouteDecision(
                should_process=False,
                reason="self_sent",
                is_vip=self.is_vip_sender(sender_addr),
            )

        # 2. Exact learned mute overrides everything (including custom rules and VIPs).
        if sender_addr and sender_addr in muted:
            return EmailRouteDecision(
                should_process=False,
                reason="learned_muted_sender",
                is_vip=False,
            )

        # 3. Exact learned VIP overrides domain learned mute, static ignore, and bulk headers.
        exact_learned_vip = bool(sender_addr and sender_addr in learned_vips)

        # 4. Domain learned mute overrides static `vip_senders` (unless exact learned VIP).
        if not exact_learned_vip and dom and dom in muted:
            return EmailRouteDecision(
                should_process=False,
                reason="learned_muted_domain",
                is_vip=False,
            )

        # 5. Effective VIP status: exact learned VIP > domain learned VIP or static `vip_senders`.
        vip = exact_learned_vip or (bool(dom) and dom in learned_vips) or self._is_static_vip(
            sender_addr
        )

        # 5b. Explicit custom rules (e.g., Seeking Alpha Quant alerts, Robinhood trade fills).
        for rule in self.events_config.custom_rules:
            if not self._matches_custom_rule(rule, email):
                continue
            if (
                not rule.bypass_bulk_filter
                and not vip
                and filters.skip_bulk_and_lists
                and self._is_bulk_or_list(email.headers)
            ):
                return EmailRouteDecision(
                    should_process=False,
                    reason=f"custom_rule_bulk:{rule.id}",
                    is_vip=vip,
                    rule_id=rule.id,
                )
            if rule.respect_quiet_hours and is_in_quiet_hours(now, self.quiet_hours):
                return EmailRouteDecision(
                    should_process=False,
                    reason=f"custom_rule_quiet_hours:{rule.id}",
                    is_vip=vip,
                    rule_id=rule.id,
                )
            prompt = rule.prompt_template.format(
                sender=_escape_untrusted(email.sender),
                subject=_escape_untrusted(email.subject),
                date=_escape_untrusted(email.date),
                preview=_escape_untrusted(email.preview),
            )
            return EmailRouteDecision(
                should_process=True,
                reason=f"custom_rule:{rule.id}",
                is_vip=vip,
                prompt=prompt,
                silence_tokens=tuple(rule.silence_tokens or ["NO_ACTION", "HEARTBEAT_OK"]),
                rule_id=rule.id,
                target_channel_id=rule.target_channel_id,
                allow_network_read=rule.allow_network_read,
                allow_aside_read=rule.allow_aside_read,
                allowed_gsheets_write_ids=tuple(rule.allowed_gsheets_write_ids),
            )

        route = self.events_config.routes.get("email.received")
        if route is None or not route.enabled:
            return EmailRouteDecision(should_process=False, reason="route_disabled")

        # 6. Static ignore_senders and bulk/list headers apply to non-VIP senders.
        if not vip:
            if self._is_ignored_sender(sender_addr):
                return EmailRouteDecision(should_process=False, reason="ignored_sender")
            if filters.skip_bulk_and_lists and self._is_bulk_or_list(email.headers):
                return EmailRouteDecision(should_process=False, reason="bulk_or_list")

        # 7. VIP-only quiet hours gate.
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
