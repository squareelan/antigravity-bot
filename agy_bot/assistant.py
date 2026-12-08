"""Adaptive assistant service: memory, priorities, Undo, filters & learning signals."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import re
import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from agy_bot.config import AssistantConfig
from agy_bot.db import (
    AuditLogRecord,
    Database,
    EmailFilterOverrideRecord,
    LearnedAllowlistRecord,
    LongTermMemoryRecord,
    PriorityRecord,
    SuggestionRecord,
    SuggestionSuppressionRecord,
    WorkingMemoryRecord,
)
from agy_bot.directives import TIER1_OPS, AgentAction
from agy_bot.memory import (
    POLICY_EDITABLE_FILES,
    MemoryStore,
    sanitize_managed_entry,
)
from agy_bot.permissions import is_valid_learned_allowlist_entry

logger = logging.getLogger("agy_bot.assistant")

META_STATE_REV = "state_rev"
META_CURATED_MEMORY_REV = "curated_memory_rev"
META_MANAGED_MEMORY_SHA = "managed_memory_md_sha256"
META_LAST_CONSOLIDATION = "last_consolidation_at"

VALID_WORKING_KINDS = frozenset({"focus", "waiting_on", "context"})
VALID_PRIORITY_RANKS = frozenset({"P0", "P1", "P2"})
VALID_PRIORITY_STATUSES = frozenset({"active", "waiting", "done", "archived"})
VALID_LTM_CATEGORIES = frozenset({"fact", "contact", "project", "preference", "lesson"})

CONSUMER_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "icloud.com",
        "me.com",
        "proton.me",
        "protonmail.com",
    }
)

_LOCAL_PART_RE = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}$")
_DOMAIN_PART_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
_MEM_KEY_CLEAN_RE = re.compile(r"[^a-z0-9_.:-]+")


class WorkingMemoryFullError(ValueError):
    """Raised when active working memory is full of focus/waiting_on items."""


@dataclass(frozen=True)
class UndoResult:
    ok: bool
    message: str
    change_id: str = ""
    conflict: bool = False


@dataclass(frozen=True)
class ActionApplyResult:
    applied_changes: list[AuditLogRecord] = field(default_factory=list)
    created_suggestions: list[SuggestionRecord] = field(default_factory=list)
    skipped_notes: list[str] = field(default_factory=list)


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)


def _utc_iso(now: datetime | None = None) -> str:
    return _utc_now(now).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _canonical_json(obj: Any) -> str:
    if obj is None:
        return "null"
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        obj = dataclasses.asdict(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _canonical_hash(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def normalize_mem_key(raw: str) -> str:
    cleaned = _MEM_KEY_CLEAN_RE.sub("_", raw.strip().lower()).strip("_.")
    if not cleaned:
        raise ValueError("Memory key cannot be empty")
    return cleaned[:80]


def is_valid_email_address(raw: str) -> bool:
    """Return True if `raw` is a strict single-`@` normalized email address."""
    s = raw.strip().lower()
    if not s or len(s) > 254 or any(ch.isspace() or ord(ch) < 32 for ch in s):
        return False
    if s.count("@") != 1:
        return False
    local, domain = s.split("@", 1)
    if len(domain) > 253:
        return False
    if not _LOCAL_PART_RE.match(local) or local.startswith(".") or local.endswith("."):
        return False
    if ".." in local:
        return False
    return bool(_DOMAIN_PART_RE.match(domain))


def normalize_and_validate_email_pattern(raw: str) -> str:
    """Validate and normalize an exact email address or `@domain.tld` pattern.

    Rejects empty strings, arbitrary substrings, malformed addresses, and bare consumer domains
    such as `@gmail.com` or `@yahoo.com`.
    """
    s = raw.strip().lower()
    if not s or len(s) > 254 or any(ch.isspace() or ord(ch) < 32 for ch in s):
        raise ValueError(f"Invalid email or domain pattern: {raw!r}")
    if s.startswith("@"):
        domain = s[1:]
        if len(domain) > 253 or not _DOMAIN_PART_RE.match(domain):
            raise ValueError(f"Invalid domain pattern: {raw!r} (expected @domain.tld)")
        if domain in CONSUMER_EMAIL_DOMAINS:
            raise ValueError(
                f"Cannot apply a blanket filter to consumer domain `@{domain}`; "
                "specify a full email address instead."
            )
        return f"@{domain}"
    if not is_valid_email_address(s):
        raise ValueError(
            f"Invalid email address: {raw!r} (expected user@domain.tld or @domain.tld)"
        )
    return s


def _matches_static_pattern(pattern: str, static_entries: Iterable[str]) -> bool:
    """Check whether `pattern` overlaps any static `events.yaml` sender entry."""
    norm = pattern.strip().lower()
    for raw in static_entries:
        entry = raw.strip().lower()
        if not entry:
            continue
        if norm == entry:
            return True
        if norm.startswith("@") and entry.endswith(norm):
            return True
        if entry.startswith("@") and norm.endswith(entry):
            return True
        if "@" not in entry and entry in norm:
            return True
    return False


def _parse_iso_dt(raw: str) -> datetime | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        # Handle YYYY-MM-DD date-only expiry as end-of-day UTC.
        if re.match(r"^\d{4}-\d{2}-\d{2}$", cleaned):
            try:
                return datetime.fromisoformat(f"{cleaned}T23:59:59+00:00")
            except ValueError:
                return None
        return None


class AssistantService:
    """Owns short-term memory, priorities, curated long-term memory, audit/Undo & signals."""

    def __init__(
        self,
        *,
        db: Database,
        memory: MemoryStore,
        config: AssistantConfig | None = None,
    ) -> None:
        self.db = db
        self.memory = memory
        self.config = config or AssistantConfig()
        self._muted_patterns: set[str] = set()
        self._vip_patterns: set[str] = set()
        self._learned_allowlist: set[tuple[str, str]] = set()
        self._mutation_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Live Synchronous Caches (Hydrated at Startup) & State Revisions
    # ------------------------------------------------------------------

    async def load_caches(self) -> None:
        """Hydrate in-memory email filter and Signal 4 allowlist caches from SQLite."""
        overrides = await self.db.list_email_filter_overrides()
        self._muted_patterns = {o.pattern for o in overrides if o.kind == "mute"}
        self._vip_patterns = {o.pattern for o in overrides if o.kind == "vip"}

        rules = await self.db.list_learned_allowlist(status="active")
        self._learned_allowlist = {
            (r.kind, r.pattern)
            for r in rules
            if is_valid_learned_allowlist_entry(r.kind, r.pattern)
        }

    def get_email_filter_overrides(self) -> tuple[set[str], set[str]]:
        """Synchronous accessor for `EventRouter`: returns `(muted_patterns, vip_patterns)`."""
        return set(self._muted_patterns), set(self._vip_patterns)

    def get_active_learned_allowlist(self) -> set[tuple[str, str]]:
        """Synchronous accessor for `PermissionGate`: returns active `(kind, pattern)` pairs."""
        return set(self._learned_allowlist)

    async def get_state_rev(self) -> int:
        raw = await self.db.get_meta(META_STATE_REV)
        return int(raw) if raw and raw.isdigit() else 0

    async def get_curated_memory_rev(self) -> int:
        raw = await self.db.get_meta(META_CURATED_MEMORY_REV)
        return int(raw) if raw and raw.isdigit() else 0

    async def bump_state_rev(self, *, curated: bool = False) -> int:
        rev = await self.db.bump_meta_int(META_STATE_REV)
        if curated:
            await self.db.set_meta(META_CURATED_MEMORY_REV, str(rev))
        return rev

    # ------------------------------------------------------------------
    # Short-Term Working Memory (Cap 15 + Overflow + Expiry)
    # ------------------------------------------------------------------

    async def expire_overdue_working_memory(self, *, now: datetime | None = None) -> int:
        ref = _utc_now(now)
        active = await self.db.list_working_memory(status="active")
        expired_count = 0
        for item in active:
            exp_dt = _parse_iso_dt(item.expires_at)
            if exp_dt is not None and exp_dt <= ref:
                updated = dataclasses.replace(item, status="expired", updated_at=_utc_iso(ref))
                await self.db.upsert_working_memory(updated)
                expired_count += 1
        if expired_count:
            await self.bump_state_rev()
        return expired_count

    async def list_working_memory(
        self, *, status: str | None = "active", now: datetime | None = None
    ) -> list[WorkingMemoryRecord]:
        if status == "active":
            await self.expire_overdue_working_memory(now=now)
        return await self.db.list_working_memory(status=status)

    async def add_working_memory(
        self,
        *,
        kind: str,
        text: str,
        due_at: str = "",
        expires_at: str = "",
        tier: int = 1,
        provenance: str = "admin_chat",
        now: datetime | None = None,
    ) -> tuple[WorkingMemoryRecord, AuditLogRecord]:
        async with self._mutation_lock:
            return await self._add_working_memory_unlocked(
                kind=kind,
                text=text,
                due_at=due_at,
                expires_at=expires_at,
                tier=tier,
                provenance=provenance,
                now=now,
            )

    async def _add_working_memory_unlocked(
        self,
        *,
        kind: str,
        text: str,
        due_at: str = "",
        expires_at: str = "",
        tier: int = 1,
        provenance: str = "admin_chat",
        now: datetime | None = None,
    ) -> tuple[WorkingMemoryRecord, AuditLogRecord]:
        norm_kind = kind.strip().lower()
        if norm_kind not in VALID_WORKING_KINDS:
            raise ValueError(f"Unsupported working_memory kind: {kind!r}")
        cleaned = text.strip()[:400]
        if not cleaned:
            raise ValueError("Working memory text cannot be empty")

        await self.expire_overdue_working_memory(now=now)
        active = await self.db.list_working_memory(status="active")
        if len(active) >= self.config.max_working_memory_items:
            context_items = [item for item in active if item.kind == "context"]
            if context_items:
                oldest = context_items[0]
                archived = dataclasses.replace(
                    oldest, status="expired", updated_at=_utc_iso(now)
                )
                await self.db.upsert_working_memory(archived)
            else:
                raise WorkingMemoryFullError(
                    f"Working memory is full ({self.config.max_working_memory_items} active "
                    "focus/waiting-on items). Close an item with `!focus done <id>` first."
                )

        ts = _utc_iso(now)
        rec = WorkingMemoryRecord(
            id=_new_id("wm"),
            kind=norm_kind,
            text=cleaned,
            status="active",
            provenance=provenance,
            due_at=due_at.strip()[:64],
            expires_at=expires_at.strip()[:64],
            created_at=ts,
            updated_at=ts,
        )
        saved = await self.db.upsert_working_memory(rec)
        audit = await self._record_audit(
            tier=tier,
            provenance=provenance,
            target_type="working_memory",
            target_id=saved.id,
            summary=f"{norm_kind}: {cleaned[:80]}",
            before=None,
            after=saved,
            now=now,
        )
        await self.bump_state_rev()
        return saved, audit

    async def complete_working_memory(
        self,
        id_or_text: str,
        *,
        tier: int = 1,
        provenance: str = "admin_chat",
        now: datetime | None = None,
    ) -> tuple[WorkingMemoryRecord, AuditLogRecord] | None:
        needle = id_or_text.strip()
        if not needle:
            return None
        target = await self.db.get_working_memory(needle)
        if target is None:
            low = needle.lower()
            for item in await self.db.list_working_memory(status="active"):
                if low in item.text.lower():
                    target = item
                    break
        if target is None or target.status != "active":
            return None
        updated = dataclasses.replace(target, status="done", updated_at=_utc_iso(now))
        saved = await self.db.upsert_working_memory(updated)
        audit = await self._record_audit(
            tier=tier,
            provenance=provenance,
            target_type="working_memory",
            target_id=saved.id,
            summary=f"Done {saved.kind}: {saved.text[:70]}",
            before=target,
            after=saved,
            now=now,
        )
        await self.bump_state_rev()
        return saved, audit

    async def clear_working_memory(
        self,
        *,
        kind: str | None = None,
        tier: int = 2,
        provenance: str = "admin_command",
        now: datetime | None = None,
    ) -> list[AuditLogRecord]:
        active = await self.db.list_working_memory(status="active")
        audits: list[AuditLogRecord] = []
        for item in active:
            if kind is not None and item.kind != kind:
                continue
            res = await self.complete_working_memory(
                item.id, tier=tier, provenance=provenance, now=now
            )
            if res is not None:
                audits.append(res[1])
        return audits

    # ------------------------------------------------------------------
    # First-Class Priorities (P0 / P1 / P2)
    # ------------------------------------------------------------------

    async def list_priorities(
        self, *, statuses: tuple[str, ...] | None = ("active", "waiting")
    ) -> list[PriorityRecord]:
        return await self.db.list_priorities(statuses=statuses)

    async def add_priority(
        self,
        *,
        rank: str,
        title: str,
        notes: str = "",
        due_date: str = "",
        tags: Iterable[str] = (),
        status: str = "active",
        tier: int = 1,
        provenance: str = "admin_chat",
        now: datetime | None = None,
    ) -> tuple[PriorityRecord, AuditLogRecord]:
        norm_rank = rank.strip().upper()
        if norm_rank not in VALID_PRIORITY_RANKS:
            raise ValueError(f"Priority rank must be P0, P1, or P2 (got {rank!r})")
        norm_status = status.strip().lower()
        if norm_status not in VALID_PRIORITY_STATUSES:
            raise ValueError(f"Invalid priority status: {status!r}")
        cleaned_title = title.strip()[:200]
        if not cleaned_title:
            raise ValueError("Priority title cannot be empty")
        norm_tags = [str(t).strip()[:40] for t in tags if str(t).strip()][:10]
        ts = _utc_iso(now)
        rec = PriorityRecord(
            id=_new_id("pri"),
            rank=norm_rank,
            title=cleaned_title,
            notes=notes.strip()[:500],
            due_date=due_date.strip()[:32],
            status=norm_status,
            tags_json=json.dumps(norm_tags),
            provenance=provenance,
            created_at=ts,
            updated_at=ts,
        )
        saved = await self.db.upsert_priority(rec)
        audit = await self._record_audit(
            tier=tier,
            provenance=provenance,
            target_type="priority",
            target_id=saved.id,
            summary=f'{saved.rank} "{saved.title[:70]}"',
            before=None,
            after=saved,
            now=now,
        )
        await self.bump_state_rev()
        return saved, audit

    async def update_priority(
        self,
        priority_id: str,
        *,
        rank: str | None = None,
        title: str | None = None,
        notes: str | None = None,
        due_date: str | None = None,
        status: str | None = None,
        tier: int = 1,
        provenance: str = "admin_chat",
        now: datetime | None = None,
    ) -> tuple[PriorityRecord, AuditLogRecord] | None:
        existing = await self.db.get_priority(priority_id.strip())
        if existing is None:
            return None
        new_rank = existing.rank
        if rank is not None:
            new_rank = rank.strip().upper()
            if new_rank not in VALID_PRIORITY_RANKS:
                raise ValueError(f"Priority rank must be P0, P1, or P2 (got {rank!r})")
        new_status = existing.status
        if status is not None:
            new_status = status.strip().lower()
            if new_status not in VALID_PRIORITY_STATUSES:
                raise ValueError(f"Invalid priority status: {status!r}")
        new_title = existing.title
        if title is not None:
            new_title = title.strip()[:200]
            if not new_title:
                raise ValueError("Priority title cannot be empty")
        updated = dataclasses.replace(
            existing,
            rank=new_rank,
            title=new_title,
            notes=(notes.strip()[:500] if notes is not None else existing.notes),
            due_date=(due_date.strip()[:32] if due_date is not None else existing.due_date),
            status=new_status,
            updated_at=_utc_iso(now),
        )
        saved = await self.db.upsert_priority(updated)
        audit = await self._record_audit(
            tier=tier,
            provenance=provenance,
            target_type="priority",
            target_id=saved.id,
            summary=f'Updated {saved.rank} "{saved.title[:60]}" ({saved.status})',
            before=existing,
            after=saved,
            now=now,
        )
        await self.bump_state_rev()
        return saved, audit

    async def complete_priority(
        self,
        id_or_title: str,
        *,
        tier: int = 1,
        provenance: str = "admin_chat",
        now: datetime | None = None,
    ) -> tuple[PriorityRecord, AuditLogRecord] | None:
        needle = id_or_title.strip()
        if not needle:
            return None
        target = await self.db.get_priority(needle)
        if target is None:
            low = needle.lower()
            for item in await self.db.list_priorities():
                if low in item.title.lower():
                    target = item
                    break
        if target is None:
            return None
        return await self.update_priority(
            target.id, status="done", tier=tier, provenance=provenance, now=now
        )

    async def remove_priority(
        self,
        priority_id: str,
        *,
        tier: int = 2,
        provenance: str = "admin_command",
        now: datetime | None = None,
    ) -> tuple[PriorityRecord, AuditLogRecord] | None:
        return await self.update_priority(
            priority_id, status="archived", tier=tier, provenance=provenance, now=now
        )

    # ------------------------------------------------------------------
    # Curated Long-Term Memory + Lossless MEMORY.md Managed Mirror
    # ------------------------------------------------------------------

    async def list_long_term_memories(
        self, *, status: str | None = "active"
    ) -> list[LongTermMemoryRecord]:
        return await self.db.list_long_term_memories(status=status)

    def _render_managed_memory_markdown(self, items: list[LongTermMemoryRecord]) -> str:
        if not items:
            return ""
        grouped: dict[str, list[LongTermMemoryRecord]] = defaultdict(list)
        for item in items:
            grouped[item.category].append(item)
        labels = {
            "project": "Active Projects",
            "contact": "Key Contacts",
            "preference": "Workflow & Communication Preferences",
            "fact": "Durable Facts",
            "lesson": "Learned Patterns & Lessons",
        }
        lines = ["## Learned Long-Term Memory (Managed by Ollie)"]
        for cat in ("project", "contact", "preference", "fact", "lesson"):
            entries = grouped.get(cat)
            if not entries:
                continue
            lines.append(f"\n### {labels[cat]}")
            for rec in entries:
                safe_key = sanitize_managed_entry(rec.mem_key)
                safe_content = sanitize_managed_entry(rec.content)
                lines.append(f"- **{safe_key}**: {safe_content}")
        return "\n".join(lines).strip()

    async def _sync_managed_memory_md(self) -> str:
        active = await self.db.list_long_term_memories(status="active")
        rendered = self._render_managed_memory_markdown(active)
        prev_sha = await self.db.get_meta(META_MANAGED_MEMORY_SHA) or ""
        new_sha = await self.memory.sync_managed_memory_section(
            rendered, expected_prev_sha256=prev_sha
        )
        await self.db.set_meta(META_MANAGED_MEMORY_SHA, new_sha)
        return new_sha

    async def upsert_long_term_memory(
        self,
        *,
        category: str,
        mem_key: str,
        content: str,
        tier: int = 1,
        provenance: str = "admin_chat",
        now: datetime | None = None,
    ) -> tuple[LongTermMemoryRecord, AuditLogRecord]:
        async with self._mutation_lock:
            return await self._upsert_long_term_memory_unlocked(
                category=category,
                mem_key=mem_key,
                content=content,
                tier=tier,
                provenance=provenance,
                now=now,
            )

    async def _upsert_long_term_memory_unlocked(
        self,
        *,
        category: str,
        mem_key: str,
        content: str,
        tier: int = 1,
        provenance: str = "admin_chat",
        now: datetime | None = None,
    ) -> tuple[LongTermMemoryRecord, AuditLogRecord]:
        norm_cat = category.strip().lower()
        if norm_cat not in VALID_LTM_CATEGORIES:
            norm_cat = "fact"
        norm_key = normalize_mem_key(mem_key)
        cleaned = sanitize_managed_entry(content)[:800]
        if not cleaned:
            raise ValueError("Memory content cannot be empty")

        before = await self.db.get_long_term_memory_by_key(norm_key)
        ts = _utc_iso(now)
        candidate = LongTermMemoryRecord(
            id=(before.id if before is not None else _new_id("ltm")),
            category=norm_cat,
            mem_key=norm_key,
            content=cleaned,
            status="active",
            provenance=provenance,
            created_at=(before.created_at if before is not None else ts),
            updated_at=ts,
        )
        saved = await self.db.upsert_long_term_memory(candidate)
        await self._sync_managed_memory_md()
        audit = await self._record_audit(
            tier=tier,
            provenance=provenance,
            target_type="long_term_memory",
            target_id=saved.id,
            summary=f"Memory `{saved.mem_key}`: {saved.content[:65]}",
            before=before,
            after=saved,
            now=now,
        )
        await self.bump_state_rev(curated=True)
        return saved, audit

    async def forget_long_term_memory(
        self,
        key_or_id: str,
        *,
        tier: int = 1,
        provenance: str = "admin_chat",
        now: datetime | None = None,
    ) -> tuple[LongTermMemoryRecord, AuditLogRecord] | None:
        async with self._mutation_lock:
            raw = key_or_id.strip()
            if not raw:
                return None
            target = await self.db.get_long_term_memory(raw)
            if target is None:
                try:
                    target = await self.db.get_long_term_memory_by_key(normalize_mem_key(raw))
                except ValueError:
                    target = None
            if target is None or target.status != "active":
                return None
            updated = dataclasses.replace(target, status="forgotten", updated_at=_utc_iso(now))
            saved = await self.db.upsert_long_term_memory(updated)
            await self._sync_managed_memory_md()
            audit = await self._record_audit(
                tier=tier,
                provenance=provenance,
                target_type="long_term_memory",
                target_id=saved.id,
                summary=f"Forgot `{saved.mem_key}`",
                before=target,
                after=saved,
                now=now,
            )
            await self.bump_state_rev(curated=True)
            return saved, audit

    # ------------------------------------------------------------------
    # Email Filter Overrides (Signal 2 — Mute / VIP)
    # ------------------------------------------------------------------

    async def list_email_filters(
        self, *, kind: str | None = None
    ) -> list[EmailFilterOverrideRecord]:
        return await self.db.list_email_filter_overrides(kind=kind)

    async def set_email_filter(
        self,
        *,
        kind: str,
        raw_pattern: str,
        tier: int = 2,
        provenance: str = "admin_command",
        static_vips: Iterable[str] = (),
        now: datetime | None = None,
    ) -> tuple[EmailFilterOverrideRecord, AuditLogRecord, str]:
        norm_kind = kind.strip().lower()
        if norm_kind not in ("mute", "vip"):
            raise ValueError(f"Email filter kind must be 'mute' or 'vip' (got {kind!r})")
        pattern = normalize_and_validate_email_pattern(raw_pattern)
        before = await self.db.get_email_filter_override(pattern)
        ts = _utc_iso(now)
        rec = EmailFilterOverrideRecord(
            pattern=pattern,
            kind=norm_kind,
            source=provenance,
            created_at=(before.created_at if before is not None else ts),
            updated_at=ts,
        )
        saved = await self.db.upsert_email_filter_override(rec)
        await self.load_caches()
        audit = await self._record_audit(
            tier=tier,
            provenance=provenance,
            target_type="email_filter",
            target_id=saved.pattern,
            summary=f"{norm_kind.upper()} `{saved.pattern}`",
            before=before,
            after=saved,
            now=now,
        )
        warning = ""
        if norm_kind == "mute" and _matches_static_pattern(pattern, static_vips):
            warning = (
                f"Note: `{pattern}` is also listed statically under `vip_senders` in "
                "`events.yaml`; the learned mute overrides it, or remove it from `events.yaml`."
            )
        return saved, audit, warning

    async def remove_email_filter(
        self,
        *,
        kind: str,
        raw_pattern: str,
        tier: int = 2,
        provenance: str = "admin_command",
        static_ignores: Iterable[str] = (),
        now: datetime | None = None,
    ) -> tuple[bool, AuditLogRecord | None, str]:
        norm_kind = kind.strip().lower()
        if norm_kind not in ("mute", "vip"):
            raise ValueError(f"Email filter kind must be 'mute' or 'vip' (got {kind!r})")
        pattern = normalize_and_validate_email_pattern(raw_pattern)
        warning = ""
        if norm_kind == "mute" and _matches_static_pattern(pattern, static_ignores):
            warning = (
                f"Note: `{pattern}` is still listed statically under `ignore_senders` in "
                "`events.yaml` and will remain ignored until removed there."
            )
        before = await self.db.get_email_filter_override(pattern)
        if before is None or before.kind != norm_kind:
            return False, None, warning
        await self.db.delete_email_filter_override(pattern)
        await self.load_caches()
        audit = await self._record_audit(
            tier=tier,
            provenance=provenance,
            target_type="email_filter",
            target_id=pattern,
            summary=f"Removed {norm_kind.upper()} `{pattern}`",
            before=before,
            after=None,
            now=now,
        )
        return True, audit, warning

    # ------------------------------------------------------------------
    # Signal 4 Learned Read-Only Allowlist
    # ------------------------------------------------------------------

    async def list_learned_allowlist(
        self, *, status: str | None = "active"
    ) -> list[LearnedAllowlistRecord]:
        return await self.db.list_learned_allowlist(status=status)

    async def activate_learned_allowlist(
        self,
        *,
        kind: str,
        pattern: str,
        summary: str,
        tier: int = 3,
        provenance: str = "approved_suggestion",
        now: datetime | None = None,
    ) -> tuple[LearnedAllowlistRecord, AuditLogRecord]:
        if not is_valid_learned_allowlist_entry(kind, pattern):
            raise ValueError(f"Ineligible Signal 4 allowlist entry: {kind}:{pattern}")
        existing_all = await self.db.list_learned_allowlist(status=None)
        before = next((r for r in existing_all if r.pattern == pattern), None)
        ts = _utc_iso(now)
        rec = LearnedAllowlistRecord(
            id=(before.id if before is not None else _new_id("alw")),
            kind=kind,
            pattern=pattern,
            summary=summary.strip()[:200] or f"Allow {pattern}",
            status="active",
            created_at=(before.created_at if before is not None else ts),
            revoked_at=None,
        )
        saved = await self.db.upsert_learned_allowlist(rec)
        await self.load_caches()
        audit = await self._record_audit(
            tier=tier,
            provenance=provenance,
            target_type="learned_allowlist",
            target_id=saved.id,
            summary=f"Allowlist `{saved.kind}:{saved.pattern}`",
            before=before,
            after=saved,
            now=now,
        )
        return saved, audit

    async def revoke_learned_allowlist(
        self,
        rule_id: str,
        *,
        tier: int = 2,
        provenance: str = "admin_command",
        now: datetime | None = None,
    ) -> tuple[LearnedAllowlistRecord, AuditLogRecord] | None:
        before = await self.db.get_learned_allowlist(rule_id.strip())
        if before is None or before.status != "active":
            return None
        saved = await self.db.set_learned_allowlist_status(before.id, "revoked")
        assert saved is not None
        await self.load_caches()
        await self._suppress_signature(
            f"allowlist:{saved.kind}:{saved.pattern}",
            reason="revoked",
            now=now,
        )
        audit = await self._record_audit(
            tier=tier,
            provenance=provenance,
            target_type="learned_allowlist",
            target_id=saved.id,
            summary=f"Revoked allowlist `{saved.kind}:{saved.pattern}`",
            before=before,
            after=saved,
            now=now,
        )
        return saved, audit

    # ------------------------------------------------------------------
    # Staged Tier 3 Suggestions Lifecycle
    # ------------------------------------------------------------------

    async def _suppress_signature(
        self, signature: str, *, reason: str, now: datetime | None = None
    ) -> None:
        ref = _utc_now(now)
        until = ref + timedelta(days=self.config.suggestion_dismiss_cooldown_days)
        await self.db.upsert_suppression(
            SuggestionSuppressionRecord(
                signature=signature,
                reason=reason,
                suppressed_until=until.isoformat(),
                created_at=ref.isoformat(),
            )
        )

    async def expire_overdue_suggestions(self, *, now: datetime | None = None) -> int:
        return await self.db.expire_overdue_suggestions(_utc_iso(now))

    async def list_pending_suggestions(
        self, *, limit: int = 20, now: datetime | None = None
    ) -> list[SuggestionRecord]:
        await self.expire_overdue_suggestions(now=now)
        return await self.db.list_suggestions(status="pending", limit=limit)

    async def stage_suggestion(
        self,
        *,
        kind: str,
        signature: str,
        title: str,
        detail: str,
        provenance: str,
        payload: dict[str, Any],
        now: datetime | None = None,
    ) -> SuggestionRecord | None:
        """Stage a deduplicated Tier 3 suggestion unless currently suppressed or already pending."""
        ref = _utc_now(now)
        sig = signature[:160]
        await self.expire_overdue_suggestions(now=ref)
        if await self.db.get_active_suppression(sig, ref.isoformat()) is not None:
            return None
        expires = ref + timedelta(days=self.config.suggestion_expiry_days)
        rec = SuggestionRecord(
            id=_new_id("sug"),
            signature=sig,
            kind=kind,
            title=title.strip()[:140],
            detail=detail.strip()[:600],
            provenance=provenance.strip()[:80],
            payload_json=json.dumps(payload, sort_keys=True, ensure_ascii=False),
            status="pending",
            dm_channel="",
            dm_message_ts="",
            created_at=ref.isoformat(),
            expires_at=expires.isoformat(),
            resolved_at=None,
        )
        return await self.db.insert_suggestion_if_new(rec)

    async def approve_suggestion(
        self,
        suggestion_id: str,
        *,
        static_vips: Iterable[str] = (),
        now: datetime | None = None,
    ) -> tuple[bool, str, AuditLogRecord | None]:
        """Atomically approve and apply a pending Tier 3 suggestion."""
        async with self._mutation_lock:
            await self.expire_overdue_suggestions(now=now)
            sug = await self.db.get_suggestion(suggestion_id.strip())
            if sug is None:
                return False, f"Suggestion `{suggestion_id}` not found.", None
            if sug.status != "pending":
                return False, f"Suggestion `{sug.id}` is already `{sug.status}`.", None

            try:
                payload = json.loads(sug.payload_json)
                if not isinstance(payload, dict):
                    return False, f"Suggestion `{sug.id}` has invalid payload.", None
            except json.JSONDecodeError:
                return False, f"Suggestion `{sug.id}` has malformed JSON payload.", None

            # Pre-validate ALL suggestion kinds BEFORE transitioning status so invalid or
            # capacity-blocked suggestions stay `pending` rather than being lost.
            err = await self._prevalidate_suggestion_payload(sug, payload, now=now)
            if err:
                return False, err, None

            if not await self.db.transition_suggestion_status(sug.id, "approved"):
                current = await self.db.get_suggestion(sug.id)
                st = current.status if current else "resolved"
                return False, f"Suggestion `{sug.id}` is already `{st}`.", None

            prov = f"approved_suggestion:{sug.provenance}"
            if sug.kind == "memory":
                _, audit = await self._upsert_long_term_memory_unlocked(
                    category=str(payload.get("category", "fact")),
                    mem_key=str(payload.get("mem_key", sug.title)),
                    content=str(payload.get("content", sug.detail)),
                    tier=3,
                    provenance=prov,
                    now=now,
                )
                return True, f"Approved `{sug.id}`: {audit.summary}", audit

            if sug.kind == "priority":
                _, audit = await self.add_priority(
                    rank=str(payload.get("rank", "P1")),
                    title=str(payload.get("title", sug.title)),
                    notes=str(payload.get("notes", "")),
                    due_date=str(payload.get("due_date", "")),
                    tags=payload.get("tags") or (),
                    tier=3,
                    provenance=prov,
                    now=now,
                )
                return True, f"Approved `{sug.id}`: {audit.summary}", audit

            if sug.kind == "working_memory":
                _, audit = await self._add_working_memory_unlocked(
                    kind=str(payload.get("kind", "context")),
                    text=str(payload.get("text", sug.detail)),
                    due_at=str(payload.get("due_at", "")),
                    expires_at=str(payload.get("expires_at", "")),
                    tier=3,
                    provenance=prov,
                    now=now,
                )
                return True, f"Approved `{sug.id}`: {audit.summary}", audit

            if sug.kind == "email_filter":
                _, audit, warn = await self.set_email_filter(
                    kind=str(payload.get("kind", "mute")),
                    raw_pattern=str(payload.get("pattern", "")),
                    tier=3,
                    provenance=prov,
                    static_vips=static_vips,
                    now=now,
                )
                msg = f"Approved `{sug.id}`: {audit.summary}"
                if warn:
                    msg = f"{msg}\n{warn}"
                return True, msg, audit

            if sug.kind == "allowlist":
                _, audit = await self.activate_learned_allowlist(
                    kind=str(payload.get("kind", "")),
                    pattern=str(payload.get("pattern", "")),
                    summary=str(payload.get("summary", sug.title)),
                    tier=3,
                    provenance=prov,
                    now=now,
                )
                return True, f"Approved `{sug.id}`: {audit.summary}", audit

            if sug.kind == "policy_file":
                filename = str(payload.get("filename", ""))
                before_text, after_text, after_sha = await self.memory.apply_policy_file_patch(
                    filename,
                    mode=str(payload.get("mode", "")),
                    text=str(payload.get("text", "")),
                    old_text=str(payload.get("old_text", "")),
                    new_text=str(payload.get("new_text", "")),
                )
                audit = await self._record_audit(
                    tier=3,
                    provenance=prov,
                    target_type="policy_file",
                    target_id=filename,
                    summary=f"Patched `{filename}`: {sug.title[:60]}",
                    before={"content": before_text},
                    after={"content": after_text},
                    target_hash_override=after_sha,
                    now=now,
                )
                await self.bump_state_rev(curated=True)
                return True, f"Approved `{sug.id}`: {audit.summary}", audit

            return False, f"Unsupported suggestion kind: {sug.kind}", None

    async def _prevalidate_suggestion_payload(
        self,
        sug: SuggestionRecord,
        payload: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> str | None:
        kind = sug.kind
        if kind == "memory":
            try:
                normalize_mem_key(str(payload.get("mem_key", sug.title)))
            except ValueError as exc:
                return str(exc)
            if not sanitize_managed_entry(str(payload.get("content", sug.detail))):
                return "Memory content cannot be empty."
            return None
        if kind == "priority":
            rank = str(payload.get("rank", "P1")).strip().upper()
            if rank not in VALID_PRIORITY_RANKS:
                return f"Priority rank must be P0, P1, or P2 (got {rank!r})."
            if not str(payload.get("title", sug.title)).strip():
                return "Priority title cannot be empty."
            return None
        if kind == "working_memory":
            wkind = str(payload.get("kind", "context")).strip().lower()
            if wkind not in VALID_WORKING_KINDS:
                return f"Unsupported working_memory kind: {wkind!r}."
            if not str(payload.get("text", sug.detail)).strip():
                return "Working memory text cannot be empty."
            await self.expire_overdue_working_memory(now=now)
            active = await self.db.list_working_memory(status="active")
            if len(active) >= self.config.max_working_memory_items and not any(
                item.kind == "context" for item in active
            ):
                return (
                    f"Working memory is full ({self.config.max_working_memory_items} active "
                    "focus/waiting-on items). Close one with `!focus done <id>` first."
                )
            return None
        if kind == "email_filter":
            try:
                normalize_and_validate_email_pattern(str(payload.get("pattern", "")))
                if str(payload.get("kind", "")).strip().lower() not in ("mute", "vip"):
                    return "Invalid email filter kind."
            except ValueError as exc:
                return str(exc)
            return None
        if kind == "allowlist":
            k = str(payload.get("kind", ""))
            p = str(payload.get("pattern", ""))
            if not is_valid_learned_allowlist_entry(k, p):
                return f"Ineligible Signal 4 allowlist entry: `{k}:{p}`."
            return None
        if kind == "policy_file":
            return self._validate_policy_payload(payload)
        return f"Unsupported suggestion kind: {kind!r}."

    def _validate_policy_payload(self, payload: dict[str, Any]) -> str | None:
        filename = str(payload.get("filename", ""))
        if filename not in POLICY_EDITABLE_FILES:
            return f"Policy edits are restricted to {sorted(POLICY_EDITABLE_FILES)}."
        mode = str(payload.get("mode", ""))
        if mode == "append_rule":
            if not str(payload.get("text", "")).strip():
                return "append_rule requires non-empty text."
            return None
        if mode == "replace_text":
            old_text = str(payload.get("old_text", ""))
            if not old_text:
                return "replace_text requires non-empty old_text."
            current, _ = self.memory.read_editable_file(filename)
            if current.count(old_text) != 1:
                return (
                    f"Cannot apply patch to `{filename}`: target snippet no longer matches "
                    "uniquely."
                )
            return None
        return f"Unsupported policy patch mode: {mode!r}."

    async def dismiss_suggestion(
        self, suggestion_id: str, *, now: datetime | None = None
    ) -> tuple[bool, str]:
        await self.expire_overdue_suggestions(now=now)
        sug = await self.db.get_suggestion(suggestion_id.strip())
        if sug is None:
            return False, f"Suggestion `{suggestion_id}` not found."
        if sug.status != "pending":
            return False, f"Suggestion `{sug.id}` is already `{sug.status}`."
        if not await self.db.transition_suggestion_status(sug.id, "dismissed"):
            current = await self.db.get_suggestion(sug.id)
            st = current.status if current else "resolved"
            return False, f"Suggestion `{sug.id}` is already `{st}`."
        await self._suppress_signature(sug.signature, reason="dismissed", now=now)
        days = self.config.suggestion_dismiss_cooldown_days
        return True, f"Dismissed `{sug.id}` (suppressed for {days}d)."

    # ------------------------------------------------------------------
    # Audit Log & State-Matched Chained Undo
    # ------------------------------------------------------------------

    async def list_recent_changes(self, *, limit: int = 10) -> list[AuditLogRecord]:
        return await self.db.list_audit_log(limit=limit)

    async def _record_audit(
        self,
        *,
        tier: int,
        provenance: str,
        target_type: str,
        target_id: str,
        summary: str,
        before: Any,
        after: Any,
        target_hash_override: str | None = None,
        now: datetime | None = None,
    ) -> AuditLogRecord:
        rec = AuditLogRecord(
            change_id=_new_id("chg"),
            created_at=_utc_iso(now),
            tier=tier,
            provenance=provenance,
            target_type=target_type,
            target_id=target_id,
            summary=summary[:160],
            before_json=_canonical_json(before),
            after_json=_canonical_json(after),
            target_hash_after=(
                target_hash_override
                if target_hash_override is not None
                else _canonical_hash(after)
            ),
            status="applied",
            undone_at=None,
        )
        return await self.db.insert_audit_log(rec)

    async def _current_target_hash(self, target_type: str, target_id: str) -> str:
        if target_type == "working_memory":
            return _canonical_hash(await self.db.get_working_memory(target_id))
        if target_type == "priority":
            return _canonical_hash(await self.db.get_priority(target_id))
        if target_type == "long_term_memory":
            return _canonical_hash(await self.db.get_long_term_memory(target_id))
        if target_type == "email_filter":
            return _canonical_hash(await self.db.get_email_filter_override(target_id))
        if target_type == "learned_allowlist":
            return _canonical_hash(await self.db.get_learned_allowlist(target_id))
        if target_type == "policy_file":
            content, _ = self.memory.read_editable_file(target_id)
            return hashlib.sha256(content.encode("utf-8")).hexdigest()
        return ""

    async def undo(
        self, change_id: str | None = None, *, now: datetime | None = None
    ) -> UndoResult:
        """Safely undo an applied change if target still matches post-change state."""
        async with self._mutation_lock:
            if change_id:
                audit = await self.db.get_audit_log(change_id.strip())
            else:
                applied = await self.db.list_audit_log(status="applied", limit=1)
                audit = applied[0] if applied else None

            if audit is None:
                return UndoResult(ok=False, message="No undoable change found.")
            if audit.status != "applied":
                return UndoResult(
                    ok=False,
                    change_id=audit.change_id,
                    message=f"Change `{audit.change_id}` was already undone.",
                )

            current_hash = await self._current_target_hash(audit.target_type, audit.target_id)
            if current_hash != audit.target_hash_after:
                return UndoResult(
                    ok=False,
                    change_id=audit.change_id,
                    conflict=True,
                    message=(
                        f"Cannot undo `{audit.change_id}`: `{audit.target_type}` "
                        f"(`{audit.target_id}`) was modified by a newer change or manual edit. "
                        "Undo newer changes first."
                    ),
                )

            if audit.target_type == "long_term_memory":
                expected_block_sha = await self.db.get_meta(META_MANAGED_MEMORY_SHA) or ""
                actual_block_sha = self.memory.get_managed_memory_block_sha256()
                if actual_block_sha != expected_block_sha:
                    return UndoResult(
                        ok=False,
                        change_id=audit.change_id,
                        conflict=True,
                        message=(
                            f"Cannot undo `{audit.change_id}`: the managed section of `MEMORY.md` "
                            "was manually edited on disk or in App Home. Refusing to overwrite."
                        ),
                    )

            if not await self.db.mark_audit_undone(audit.change_id):
                return UndoResult(
                    ok=False,
                    change_id=audit.change_id,
                    message=f"Change `{audit.change_id}` was already undone.",
                )

            before = json.loads(audit.before_json)
            tt = audit.target_type
            if tt == "working_memory":
                if before is None:
                    await self.db.delete_working_memory(audit.target_id)
                else:
                    await self.db.upsert_working_memory(WorkingMemoryRecord(**before))
                await self.bump_state_rev()
            elif tt == "priority":
                if before is None:
                    await self.db.delete_priority(audit.target_id)
                else:
                    await self.db.upsert_priority(PriorityRecord(**before))
                await self.bump_state_rev()
            elif tt == "long_term_memory":
                if before is None:
                    await self.db.delete_long_term_memory(audit.target_id)
                else:
                    await self.db.restore_long_term_memory(LongTermMemoryRecord(**before))
                await self._sync_managed_memory_md()
                await self.bump_state_rev(curated=True)
            elif tt == "email_filter":
                if before is None:
                    await self.db.delete_email_filter_override(audit.target_id)
                else:
                    await self.db.upsert_email_filter_override(EmailFilterOverrideRecord(**before))
                await self.load_caches()
            elif tt == "learned_allowlist":
                after_obj = json.loads(audit.after_json)
                if before is None:
                    await self.db.set_learned_allowlist_status(audit.target_id, "revoked")
                else:
                    await self.db.upsert_learned_allowlist(LearnedAllowlistRecord(**before))
                if isinstance(after_obj, dict) and after_obj.get("status") == "active":
                    await self._suppress_signature(
                        f"allowlist:{after_obj.get('kind', '')}:{after_obj.get('pattern', '')}",
                        reason="undone",
                        now=now,
                    )
                await self.load_caches()
            elif tt == "policy_file":
                try:
                    await self.memory.restore_policy_file(
                        audit.target_id,
                        expected_sha256=audit.target_hash_after,
                        before_text=str((before or {}).get("content", "")),
                    )
                except FileExistsError as exc:
                    return UndoResult(
                        ok=False, change_id=audit.change_id, conflict=True, message=str(exc)
                    )
                await self.bump_state_rev(curated=True)
            else:
                return UndoResult(
                    ok=False,
                    change_id=audit.change_id,
                    message=f"Unsupported undo target type: {tt}",
                )

            return UndoResult(
                ok=True,
                change_id=audit.change_id,
                message=f"Undid `{audit.change_id}` ({audit.summary}).",
            )

    # ------------------------------------------------------------------
    # 3-Tier Agent Action Router (Taint & Surface Firewall)
    # ------------------------------------------------------------------

    async def apply_agent_actions(
        self,
        actions: list[AgentAction],
        *,
        is_tainted: bool,
        is_private_admin_surface: bool,
        provenance: str = "admin_chat",
        now: datetime | None = None,
    ) -> ActionApplyResult:
        """Apply or stage `<ollie_actions>` strictly enforcing surface, tier, and taint rules."""
        if not is_private_admin_surface or not actions:
            return ActionApplyResult()

        result = ActionApplyResult()
        bounded = actions[: self.config.max_actions_per_turn]

        for act in bounded:
            op = act.op
            d = act.data
            try:
                if op in TIER1_OPS and not is_tainted:
                    await self._apply_tier1_action(op, d, provenance, result, now=now)
                else:
                    # Tainted Tier-1 ops and all Tier-3 ops MUST stage as Tier 3 suggestions!
                    await self._stage_action_as_tier3(op, d, provenance, result, now=now)
            except (ValueError, WorkingMemoryFullError) as exc:
                logger.debug("Skipped agent action %s: %s", op, exc)
                result.skipped_notes.append(f"{op}: {exc}")
        return result

    async def _apply_tier1_action(
        self,
        op: str,
        d: dict[str, Any],
        provenance: str,
        result: ActionApplyResult,
        *,
        now: datetime | None,
    ) -> None:
        if op == "working_add":
            _, audit = await self.add_working_memory(
                kind=str(d.get("kind", "context")),
                text=str(d.get("text", "")),
                due_at=str(d.get("due_at", "")),
                expires_at=str(d.get("expires_at", "")),
                tier=1,
                provenance=provenance,
                now=now,
            )
            result.applied_changes.append(audit)
        elif op == "working_done":
            res = await self.complete_working_memory(
                str(d.get("id") or d.get("text") or ""),
                tier=1,
                provenance=provenance,
                now=now,
            )
            if res is not None:
                result.applied_changes.append(res[1])
        elif op == "priority_add":
            _, audit = await self.add_priority(
                rank=str(d.get("rank", "P1")),
                title=str(d.get("title", "")),
                notes=str(d.get("notes", "")),
                due_date=str(d.get("due_date", "")),
                tags=d.get("tags") if isinstance(d.get("tags"), list) else (),
                tier=1,
                provenance=provenance,
                now=now,
            )
            result.applied_changes.append(audit)
        elif op == "priority_update":
            res = await self.update_priority(
                str(d.get("id", "")),
                rank=(str(d["rank"]) if "rank" in d and d["rank"] else None),
                title=(str(d["title"]) if "title" in d and d["title"] else None),
                notes=(str(d["notes"]) if "notes" in d else None),
                due_date=(str(d["due_date"]) if "due_date" in d else None),
                status=(str(d["status"]) if "status" in d and d["status"] else None),
                tier=1,
                provenance=provenance,
                now=now,
            )
            if res is not None:
                result.applied_changes.append(res[1])
        elif op == "priority_done":
            res = await self.complete_priority(
                str(d.get("id") or d.get("title") or ""),
                tier=1,
                provenance=provenance,
                now=now,
            )
            if res is not None:
                result.applied_changes.append(res[1])
        elif op == "memory_upsert":
            _, audit = await self.upsert_long_term_memory(
                category=str(d.get("category", "fact")),
                mem_key=str(d.get("mem_key", "")),
                content=str(d.get("content", "")),
                tier=1,
                provenance=provenance,
                now=now,
            )
            result.applied_changes.append(audit)
        elif op == "memory_forget":
            res = await self.forget_long_term_memory(
                str(d.get("mem_key") or d.get("id") or ""),
                tier=1,
                provenance=provenance,
                now=now,
            )
            if res is not None:
                result.applied_changes.append(res[1])

    async def _stage_action_as_tier3(
        self,
        op: str,
        d: dict[str, Any],
        provenance: str,
        result: ActionApplyResult,
        *,
        now: datetime | None,
    ) -> None:
        sug: SuggestionRecord | None = None
        if op in ("memory_upsert", "suggest_memory"):
            key = normalize_mem_key(str(d.get("mem_key") or d.get("title") or "note"))
            content = sanitize_managed_entry(str(d.get("content") or d.get("detail") or ""))
            if not content:
                return
            cat = str(d.get("category", "fact")).strip().lower()
            sug = await self.stage_suggestion(
                kind="memory",
                signature=f"memory:{key}:{hashlib.sha256(content.encode()).hexdigest()[:12]}",
                title=f"Remember `{key}`",
                detail=f"[{provenance}] {content}",
                provenance=provenance,
                payload={"category": cat, "mem_key": key, "content": content},
                now=now,
            )
        elif op in ("priority_add", "suggest_priority"):
            title = str(d.get("title", "")).strip()
            if not title:
                return
            rank = str(d.get("rank", "P1")).strip().upper()
            if rank not in VALID_PRIORITY_RANKS:
                rank = "P1"
            due = str(d.get("due_date", "")).strip()
            notes = str(d.get("notes", "")).strip()
            raw_tags = d.get("tags") if isinstance(d.get("tags"), list) else []
            tags = [str(t).strip()[:40] for t in raw_tags if str(t).strip()][:10]
            sug = await self.stage_suggestion(
                kind="priority",
                signature=f"priority:{rank}:{title.lower()[:80]}",
                title=f"Add {rank} priority: {title[:80]}",
                detail=f"[{provenance}] {notes or title}" + (f" (due {due})" if due else ""),
                provenance=provenance,
                payload={
                    "rank": rank,
                    "title": title,
                    "due_date": due,
                    "notes": notes,
                    "tags": tags,
                },
                now=now,
            )
        elif op == "working_add":
            text = str(d.get("text", "")).strip()
            if not text:
                return
            kind = str(d.get("kind", "context")).strip().lower()
            if kind not in VALID_WORKING_KINDS:
                kind = "context"
            sug = await self.stage_suggestion(
                kind="working_memory",
                signature=f"wm:{kind}:{text.lower()[:80]}",
                title=f"Track {kind}: {text[:80]}",
                detail=f"[{provenance}] {text}",
                provenance=provenance,
                payload={
                    "kind": kind,
                    "text": text,
                    "due_at": str(d.get("due_at", "")),
                    "expires_at": str(d.get("expires_at", "")),
                },
                now=now,
            )
        elif op == "suggest_email_filter":
            fkind = str(d.get("kind", "mute")).strip().lower()
            if fkind not in ("mute", "vip"):
                return
            pattern = normalize_and_validate_email_pattern(str(d.get("pattern", "")))
            title = str(d.get("title") or f"{fkind.title()} {pattern}").strip()
            sug = await self.stage_suggestion(
                kind="email_filter",
                signature=f"email_filter:{fkind}:{pattern}",
                title=title,
                detail=f"[{provenance}] Add {fkind} rule for `{pattern}`.",
                provenance=provenance,
                payload={"kind": fkind, "pattern": pattern},
                now=now,
            )
        elif op == "suggest_policy_edit":
            filename = str(d.get("filename", "")).strip()
            mode = str(d.get("mode", "append_rule")).strip()
            payload = {
                "filename": filename,
                "mode": mode,
                "text": str(d.get("text", "")),
                "old_text": str(d.get("old_text", "")),
                "new_text": str(d.get("new_text", "")),
            }
            if self._validate_policy_payload(payload) is not None:
                return
            snippet = payload["text"] if mode == "append_rule" else payload["new_text"]
            sig_hash = hashlib.sha256(_canonical_json(payload).encode()).hexdigest()[:12]
            sug = await self.stage_suggestion(
                kind="policy_file",
                signature=f"policy_file:{filename}:{sig_hash}",
                title=str(d.get("title") or f"Update {filename}").strip(),
                detail=f"[{provenance}] Patch `{filename}` ({mode}): {snippet[:200]}",
                provenance=provenance,
                payload=payload,
                now=now,
            )

        if sug is not None:
            result.created_suggestions.append(sug)

    # ------------------------------------------------------------------
    # Signal 2 Noise Scanner & Signal 4 Approval-Pattern Scanner
    # ------------------------------------------------------------------

    async def scan_noise_for_mute_suggestions(
        self, *, now: datetime | None = None
    ) -> list[SuggestionRecord]:
        """Stage Tier 3 mute suggestions for senders/domains with >= threshold noisy alerts."""
        ref = _utc_now(now)
        since = (ref - timedelta(days=self.config.noise_lookback_days)).isoformat()
        rows = await self.db.list_alert_feedback_since(since)
        if not rows:
            return []

        by_sender: dict[str, list[tuple[str, datetime]]] = defaultdict(list)
        by_domain: dict[str, list[tuple[str, datetime]]] = defaultdict(list)
        for r in rows:
            addr = r.sender_addr.strip().lower()
            if not is_valid_email_address(addr):
                continue
            ts = _parse_iso_dt(r.created_at) or ref
            by_sender[addr].append((r.rating, ts))

        staged: list[SuggestionRecord] = []
        threshold = self.config.noise_suggestion_threshold

        def _noisy_count_after_useful(events: list[tuple[str, datetime]]) -> int:
            useful_times = [ts for rating, ts in events if rating == "useful"]
            last_useful = max(useful_times) if useful_times else None
            return sum(
                1
                for rating, ts in events
                if rating == "too_noisy" and (last_useful is None or ts > last_useful)
            )

        # 1. Exact sender scan first; threshold-meeting or already-muted senders do not fall
        #    through to `by_domain`, so a dismissed/muted exact sender never escalates to `@domain`.
        for addr in sorted(by_sender):
            domain = addr.rsplit("@", 1)[1]
            domain_pat = f"@{domain}"
            if addr in self._muted_patterns or domain_pat in self._muted_patterns:
                continue
            noisy_count = _noisy_count_after_useful(by_sender[addr])
            if noisy_count >= threshold:
                sug = await self.stage_suggestion(
                    kind="email_filter",
                    signature=f"email_filter:mute:{addr}",
                    title=f"Mute noisy sender `{addr}`",
                    detail=(
                        f"{noisy_count} alerts from `{addr}` were marked Too noisy "
                        f"in the last {self.config.noise_lookback_days}d with no newer Useful."
                    ),
                    provenance="signal2_noise",
                    payload={"kind": "mute", "pattern": addr},
                    now=ref,
                )
                if sug is not None:
                    staged.append(sug)
            elif domain not in CONSUMER_EMAIL_DOMAINS:
                by_domain[domain_pat].extend(by_sender[addr])

        # 2. Aggregate remaining non-consumer senders by `@domain` (e.g., rotating addresses).
        for domain_pat in sorted(by_domain):
            if domain_pat in self._muted_patterns:
                continue
            noisy_count = _noisy_count_after_useful(by_domain[domain_pat])
            if noisy_count < threshold:
                continue
            sug = await self.stage_suggestion(
                kind="email_filter",
                signature=f"email_filter:mute:{domain_pat}",
                title=f"Mute noisy domain `{domain_pat}`",
                detail=(
                    f"{noisy_count} alerts across `{domain_pat}` were marked Too noisy "
                    f"in the last {self.config.noise_lookback_days}d with no newer Useful."
                ),
                provenance="signal2_noise",
                payload={"kind": "mute", "pattern": domain_pat},
                now=ref,
            )
            if sug is not None:
                staged.append(sug)
        return staged

    async def scan_approvals_for_allowlist_suggestions(
        self,
        *,
        now: datetime | None = None,
        static_read_tools: Iterable[str] = (),
    ) -> list[SuggestionRecord]:
        """Stage Tier 3 Signal 4 narrow read-only allowlist suggestions from interactive history."""
        ref = _utc_now(now)
        since = (ref - timedelta(days=self.config.allowlist_lookback_days)).isoformat()
        rows = await self.db.list_approvals_since(since)
        if not rows:
            return []

        static_set = set(static_read_tools)
        approvals_by_cand: dict[str, int] = defaultdict(int)
        blocks_by_cand: dict[str, int] = defaultdict(int)

        for r in rows:
            if (
                r.user_role != "admin"
                or r.is_unattended
                or r.is_tainted
                or not r.candidate_pattern
            ):
                continue
            if (
                r.decision_reason == "user_decision"
                and r.decided_by != "session_cancelled"
                and r.decision in ("allow_once", "allow_session")
            ):
                approvals_by_cand[r.candidate_pattern] += 1
            elif r.decision == "timeout" or (
                r.decision_reason == "user_decision"
                and r.decided_by != "session_cancelled"
                and r.decision == "deny"
            ):
                blocks_by_cand[r.candidate_pattern] += 1

        staged: list[SuggestionRecord] = []
        threshold = self.config.allowlist_approval_threshold
        for full_cand, count in sorted(approvals_by_cand.items()):
            if count < threshold or blocks_by_cand.get(full_cand, 0) > 0:
                continue
            if ":" not in full_cand:
                continue
            kind, pattern = full_cand.split(":", 1)
            if not is_valid_learned_allowlist_entry(kind, pattern):
                continue
            if kind == "read_tool" and pattern in static_set:
                continue
            if (kind, pattern) in self._learned_allowlist:
                continue
            sug = await self.stage_suggestion(
                kind="allowlist",
                signature=f"allowlist:{kind}:{pattern}",
                title=f"Auto-approve read-only `{pattern}`",
                detail=(
                    f"You approved `{pattern}` {count} times in the last "
                    f"{self.config.allowlist_lookback_days}d with 0 denials/timeouts. "
                    "Applies only to clean interactive admin turns under `sandboxed_confirm`."
                ),
                provenance="signal4_approvals",
                payload={
                    "kind": kind,
                    "pattern": pattern,
                    "summary": f"Read-only `{pattern}`",
                },
                now=ref,
            )
            if sug is not None:
                staged.append(sug)
        return staged

    # ------------------------------------------------------------------
    # Compact Context Renderers (Bootstrap, Active DM Refresh & Triage)
    # ------------------------------------------------------------------

    async def render_active_context_snapshot(
        self, *, max_chars: int = 2400, now: datetime | None = None
    ) -> str:
        """Render active priorities (P0/P1/P2) and short-term working memory for prompts."""
        priorities = await self.list_priorities()
        working = await self.list_working_memory(status="active", now=now)
        if not priorities and not working:
            return ""

        lines: list[str] = ["### Active Priorities & Short-Term Focus"]
        if priorities:
            lines.append("**Priorities**:")
            for p in priorities[:10]:
                due = f" (due {p.due_date})" if p.due_date else ""
                st = f" [{p.status}]" if p.status != "active" else ""
                lines.append(f"- `{p.id}` [{p.rank}]{st} {p.title}{due}")
        if working:
            lines.append("**Working Memory**:")
            for w in working[: self.config.max_working_memory_items]:
                due = f" (due {w.due_at})" if w.due_at else ""
                lines.append(f"- `{w.id}` ({w.kind}) {w.text}{due}")
        rendered = "\n".join(lines)
        if len(rendered) > max_chars:
            rendered = rendered[: max_chars - 16].rstrip() + "\n...[truncated]"
        return rendered

    async def render_curated_memory_delta(self, *, max_chars: int = 2000) -> str:
        """Render bounded curated long-term memory + today's daily notes for active DM refresh."""
        parts: list[str] = []
        active_ltm = await self.db.list_long_term_memories(status="active")
        if active_ltm:
            managed = self._render_managed_memory_markdown(active_ltm)
            parts.append(managed[:900])
        mem_content, _ = self.memory.read_editable_file("MEMORY.md")
        if mem_content.strip():
            # Include manual top section (outside managed block) so manual modal edits surface too.
            manual_only = mem_content.split("<!-- OLLIE_MANAGED_START -->", 1)[0].strip()
            if manual_only:
                parts.append(f"**MEMORY.md (Manual)**:\n{manual_only[:500]}")
        today_path = self.memory.daily_note_path()
        if today_path.exists():
            today_txt = today_path.read_text(encoding="utf-8", errors="replace").strip()
            if today_txt:
                parts.append(f"**Today's Notes**:\n{today_txt[-500:]}")
        rendered = "\n\n".join(parts)
        if len(rendered) > max_chars:
            rendered = rendered[: max_chars - 16].rstrip() + "\n...[truncated]"
        return rendered

    async def render_priority_triage_context(self, *, now: datetime | None = None) -> str:
        """Compact P0/P1 + waiting_on block for active-hours email triage, briefings & heartbeat."""
        priorities = [p for p in await self.list_priorities() if p.rank in ("P0", "P1")]
        waiting = [
            w
            for w in await self.list_working_memory(status="active", now=now)
            if w.kind in ("focus", "waiting_on")
        ]
        if not priorities and not waiting:
            return ""
        lines = ["Current active priorities & focus (use these to gauge urgency):"]
        for p in priorities[:8]:
            due = f" (due {p.due_date})" if p.due_date else ""
            lines.append(f"- [{p.rank}] {p.title}{due}")
        for w in waiting[:8]:
            due = f" (due {w.due_at})" if w.due_at else ""
            lines.append(f"- ({w.kind}) {w.text}{due}")
        return "\n".join(lines)
