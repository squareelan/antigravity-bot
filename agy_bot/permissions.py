"""Declarative PermissionGate policy engine and async approval broker (ADR-006)."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from agy_bot.config import PermissionsConfig
from agy_bot.db import Database

# Shell patterns always denied (macOS Keychain reads, secret files).
_HARD_DENY_SHELL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bsecurity\s+(find-(?:generic|internet)-password|dump-keychain|export|delete-(?:generic|internet)-password)\b"),
    re.compile(r"(?i)(^|[\s/\"'])\.env(\.|\b)"),
    re.compile(r"(?i)data/bot\.db"),
    re.compile(r"(?i)data/bot\.lock"),
    re.compile(r"(?i)(~|\$HOME|/Users/[^/\s]+)/\.ssh\b"),
    re.compile(r"(?i)Library/Keychains\b"),
)

# Outbound / destructive shell commands blocked during unattended events (heartbeats & email).
_UNATTENDED_BLOCKED_SHELL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bgmail\s+mutate\s+(send|send-with-attachment|send-draft|reply|forward|trash|delete-draft|react|create-reaction)\b"),
    re.compile(r"(?i)\bgcalendar\s+mutate\s+(delete|create|update|recurring|move|rsvp)\b"),
    re.compile(r"(?i)\brm\s+-[^\s]*r"),
    re.compile(r"(?i)\b(curl|wget)\b.*\b(-X\s*POST|-X\s*PUT|-X\s*DELETE|-d\s|--data)"),
)

_SHELL_CHAIN_RE = re.compile(r"[;&|`]|(\$\()")
_UNATTENDED_SAFE_READONLY_CMD_RE = re.compile(
    r"^\s*(?:(?:/Users/[^/\s]+/\.gemini/config/plugins/"
    r"(?:gmail|gcalendar|gdrive|gdocs|gsheets|gslides)/skills/[^/\s]+/scripts/)?"
    r"(?:gmail|gcalendar|gdrive|gdocs|gsheets|gslides)\s+--version\s*$"
    r"|(?:gmail|gcalendar|gdrive|gdocs|gsheets|gslides)\s+readonly\b)"
)
_UNATTENDED_SAFE_DRAFT_CMD_RE = re.compile(r"^\s*gmail\s+mutate\s+create-draft\b")

_WRITE_TOOL_NAMES = {
    "write_file",
    "edit_file",
    "create_file",
    "replace_file_content",
    "multi_replace_file_content",
}
_SHELL_TOOL_NAMES = {"run_command", "bash", "execute_command", "terminal"}


class PermissionDecision(StrEnum):
    ALLOW_ONCE = "allow_once"
    ALLOW_SESSION = "allow_session"
    DENY = "deny"
    TIMEOUT = "timeout"


class PolicyAction(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


@dataclass(frozen=True)
class PermissionOption:
    option_id: str
    name: str
    kind: str


@dataclass(frozen=True)
class PermissionRequest:
    request_id: str | int
    session_id: str
    tool_name: str
    tool_kind: str
    tool_title: str
    args: dict[str, Any] = field(default_factory=dict)
    locations: list[str] = field(default_factory=list)
    options: list[PermissionOption] = field(default_factory=list)
    is_unattended: bool = False

    @classmethod
    def from_acp_params(
        cls,
        request_id: str | int,
        params: dict[str, Any],
        *,
        is_unattended: bool = False,
    ) -> PermissionRequest:
        tool_call = params.get("toolCall") or {}
        raw_args = tool_call.get("args") or tool_call.get("rawInput") or {}
        if not isinstance(raw_args, dict):
            raw_args = {"raw": str(raw_args)}
        locations = [
            str(loc["path"])
            for loc in (tool_call.get("locations") or [])
            if isinstance(loc, dict) and loc.get("path")
        ]
        options = [
            PermissionOption(
                option_id=str(opt.get("optionId", "")),
                name=str(opt.get("name", "")),
                kind=str(opt.get("kind", "")),
            )
            for opt in (params.get("options") or [])
            if isinstance(opt, dict)
        ]
        return cls(
            request_id=request_id,
            session_id=str(params.get("sessionId", "")),
            tool_name=str(tool_call.get("name", "")),
            tool_kind=str(tool_call.get("kind", "")),
            tool_title=str(tool_call.get("title", "") or tool_call.get("name", "")),
            args=raw_args,
            locations=locations,
            options=options,
            is_unattended=is_unattended,
        )

    def target_paths(self) -> list[str]:
        paths: list[str] = list(self.locations)
        for key in (
            "Path",
            "path",
            "AbsolutePath",
            "TargetFile",
            "file_path",
            "DirectoryPath",
            "SearchPath",
        ):
            val = self.args.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val.strip())
        return list(dict.fromkeys(paths))

    def command_line(self) -> str:
        for key in ("CommandLine", "command", "cmd"):
            val = self.args.get(key)
            if isinstance(val, str):
                return val
        return ""

    def summary(self) -> str:
        cmd = self.command_line()
        if cmd:
            return cmd[:300]
        paths = self.target_paths()
        if paths:
            return ", ".join(paths)[:300]
        return self.tool_title[:300]


@dataclass(frozen=True)
class PermissionOutcome:
    decision: PermissionDecision
    option_id: str | None
    decided_by: str
    reason: str

    def to_acp_result(self) -> dict[str, Any]:
        if self.option_id is not None:
            return {"outcome": {"outcome": "selected", "optionId": self.option_id}}
        return {"outcome": {"outcome": "cancelled"}}


PromptHandler = Callable[[str, PermissionRequest], Awaitable[None]]
TimeoutHandler = Callable[[str, PermissionRequest], Awaitable[None]]


@dataclass
class _PendingApproval:
    approval_id: str
    request: PermissionRequest
    future: asyncio.Future[tuple[PermissionDecision, str]]


class PermissionGate:
    """Evaluates security policies and coordinates async interactive user approvals."""

    def __init__(
        self,
        *,
        config: PermissionsConfig,
        workspace_dir: Path,
        base_dir: Path,
        db: Database,
    ) -> None:
        self.config = config
        self.workspace_dir = workspace_dir.resolve()
        self.memory_dir = (self.workspace_dir / "memory").resolve()
        self.base_dir = base_dir.resolve()
        self.db = db

        self._session_allows: dict[str, set[str]] = {}
        self._pending: dict[str, _PendingApproval] = {}
        self._prompt_handler: PromptHandler | None = None
        self._timeout_handler: TimeoutHandler | None = None

    def set_handlers(
        self,
        *,
        on_prompt: PromptHandler | None = None,
        on_timeout: TimeoutHandler | None = None,
    ) -> None:
        self._prompt_handler = on_prompt
        self._timeout_handler = on_timeout

    def clear_session(self, session_id: str) -> None:
        self._session_allows.pop(session_id, None)

    def cancel_session_pending(self, session_id: str) -> int:
        cancelled = 0
        for approval_id, pending in list(self._pending.items()):
            if pending.request.session_id == session_id:
                self._pending.pop(approval_id, None)
                if not pending.future.done():
                    pending.future.set_result((PermissionDecision.DENY, "session_cancelled"))
                    cancelled += 1
        return cancelled

    def resolve(
        self,
        approval_id: str,
        decision: PermissionDecision,
        *,
        decided_by: str,
    ) -> bool:
        """Resolve a pending approval request idempotently. Returns True if applied."""
        pending = self._pending.pop(approval_id, None)
        if pending is None or pending.future.done():
            return False
        if decision == PermissionDecision.ALLOW_SESSION:
            self._session_allows.setdefault(pending.request.session_id, set()).add(
                pending.request.tool_name
            )
        pending.future.set_result((decision, decided_by))
        return True

    def _resolve_path(self, raw_path: str) -> Path:
        p = Path(raw_path).expanduser()
        if not p.is_absolute():
            p = self.workspace_dir / p
        return p.resolve(strict=False)

    def _is_denied_path(self, raw_path: str) -> bool:
        resolved = self._resolve_path(raw_path)
        candidates = [resolved.as_posix(), resolved.name]
        with contextlib.suppress(ValueError):
            candidates.append(resolved.relative_to(self.base_dir).as_posix())

        for pattern in self.config.denied_path_patterns:
            for cand in candidates:
                if (
                    fnmatch.fnmatch(cand, pattern)
                    or fnmatch.fnmatch(cand, f"*/{pattern}")
                    or fnmatch.fnmatch(cand, f"*/{pattern}/*")
                    or f"/{pattern}/" in f"/{cand}/"
                ):
                    return True
        return False

    def _is_inside_memory_dir(self, raw_path: str) -> bool:
        resolved = self._resolve_path(raw_path)
        return resolved.is_relative_to(self.memory_dir)

    def _is_shell_tool(self, req: PermissionRequest) -> bool:
        return req.tool_name in _SHELL_TOOL_NAMES or req.tool_kind == "execute"

    def _is_write_tool(self, req: PermissionRequest) -> bool:
        return req.tool_name in _WRITE_TOOL_NAMES or req.tool_kind in {"edit", "write", "create"}

    def evaluate_policy(self, req: PermissionRequest) -> tuple[PolicyAction, str]:
        """Synchronously determine ALLOW, DENY, or ASK for a permission request."""
        # 1. Hard security denies (secret files, Keychain CLI, SSH keys).
        for raw_path in req.target_paths():
            if self._is_denied_path(raw_path):
                return PolicyAction.DENY, f"denied_secret_path:{raw_path}"

        if self._is_shell_tool(req):
            cmd = req.command_line()
            for pat in _HARD_DENY_SHELL_PATTERNS:
                if pat.search(cmd):
                    return PolicyAction.DENY, "denied_secret_or_keychain_command"

        # 2. Unattended guard (scheduled heartbeats / cron / incoming email).
        if req.is_unattended:
            if self._is_shell_tool(req):
                cmd = req.command_line()
                for pat in _UNATTENDED_BLOCKED_SHELL_PATTERNS:
                    if pat.search(cmd):
                        return PolicyAction.DENY, "unattended_external_send_blocked"
                if not _SHELL_CHAIN_RE.search(cmd):
                    if _UNATTENDED_SAFE_READONLY_CMD_RE.match(cmd):
                        return PolicyAction.ALLOW, "unattended_readonly_plugin"
                    if self.config.unattended_allow_drafts and _UNATTENDED_SAFE_DRAFT_CMD_RE.match(
                        cmd
                    ):
                        return PolicyAction.ALLOW, "unattended_safe_draft"
                return PolicyAction.DENY, "unattended_shell_blocked"
            if self._is_write_tool(req):
                paths = req.target_paths()
                if paths and all(self._is_inside_memory_dir(p) for p in paths):
                    return PolicyAction.ALLOW, "unattended_memory_note_write"
                return PolicyAction.DENY, "unattended_write_blocked"

        # 3. Mode-based evaluation.
        if self.config.mode == "strict":
            return PolicyAction.ASK, "strict_mode"

        if self.config.mode == "autonomous":
            return PolicyAction.ALLOW, "autonomous_mode"

        # 4. Default: sandboxed_confirm.
        if req.tool_name in self._session_allows.get(req.session_id, set()):
            return PolicyAction.ALLOW, "session_allowlist"

        if req.tool_name in self.config.auto_approve_read_tools:
            return PolicyAction.ALLOW, "allowlisted_read_tool"

        if self._is_write_tool(req):
            paths = req.target_paths()
            if paths and all(self._is_inside_memory_dir(p) for p in paths):
                return PolicyAction.ALLOW, "workspace_memory_write"
            return PolicyAction.ASK, "write_outside_workspace_memory"

        return PolicyAction.ASK, "default_ask"

    @staticmethod
    def _pick_option_id(options: list[PermissionOption], *, allow: bool) -> str | None:
        preferred = ("allow_once", "allow") if allow else ("reject_once", "reject", "deny")
        for needle in preferred:
            for opt in options:
                if needle in opt.kind.lower() or needle == opt.option_id.lower():
                    return opt.option_id
        if not options:
            return None
        return options[0].option_id if allow else options[-1].option_id

    async def handle_request(self, req: PermissionRequest) -> PermissionOutcome:
        """Evaluate policy, optionally prompt user interactively, and audit to SQLite."""
        action, reason = self.evaluate_policy(req)

        if action == PolicyAction.ALLOW:
            outcome = PermissionOutcome(
                decision=PermissionDecision.ALLOW_ONCE,
                option_id=self._pick_option_id(req.options, allow=True),
                decided_by="policy_auto" if reason != "session_allowlist" else "session_allow",
                reason=reason,
            )
            await self._audit(req, outcome)
            return outcome

        if action == PolicyAction.DENY:
            outcome = PermissionOutcome(
                decision=PermissionDecision.DENY,
                option_id=self._pick_option_id(req.options, allow=False),
                decided_by="policy_deny",
                reason=reason,
            )
            await self._audit(req, outcome)
            return outcome

        # ASK: fail closed if no interactive prompt handler is registered.
        if self._prompt_handler is None:
            outcome = PermissionOutcome(
                decision=PermissionDecision.DENY,
                option_id=self._pick_option_id(req.options, allow=False),
                decided_by="no_prompt_handler",
                reason="fail_closed_no_handler",
            )
            await self._audit(req, outcome)
            return outcome

        approval_id = uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        future: asyncio.Future[tuple[PermissionDecision, str]] = loop.create_future()
        self._pending[approval_id] = _PendingApproval(
            approval_id=approval_id,
            request=req,
            future=future,
        )

        try:
            await self._prompt_handler(approval_id, req)
            decision, decided_by = await asyncio.wait_for(
                future, timeout=float(self.config.approval_timeout_seconds)
            )
        except TimeoutError:
            self._pending.pop(approval_id, None)
            if self._timeout_handler is not None:
                await self._timeout_handler(approval_id, req)
            outcome = PermissionOutcome(
                decision=PermissionDecision.TIMEOUT,
                option_id=self._pick_option_id(req.options, allow=False),
                decided_by="timeout",
                reason="approval_timeout",
            )
            await self._audit(req, outcome)
            return outcome
        except Exception:
            self._pending.pop(approval_id, None)
            outcome = PermissionOutcome(
                decision=PermissionDecision.DENY,
                option_id=self._pick_option_id(req.options, allow=False),
                decided_by="handler_error",
                reason="fail_closed_handler_error",
            )
            await self._audit(req, outcome)
            return outcome

        allowed = decision in (PermissionDecision.ALLOW_ONCE, PermissionDecision.ALLOW_SESSION)
        outcome = PermissionOutcome(
            decision=decision,
            option_id=self._pick_option_id(req.options, allow=allowed),
            decided_by=decided_by,
            reason="user_decision",
        )
        await self._audit(req, outcome)
        return outcome

    async def _audit(self, req: PermissionRequest, outcome: PermissionOutcome) -> None:
        await self.db.record_approval(
            session_id=req.session_id,
            tool_name=req.tool_name,
            tool_summary=req.summary(),
            decision=outcome.decision.value,
            decided_by=outcome.decided_by,
        )
