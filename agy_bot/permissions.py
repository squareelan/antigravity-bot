"""Declarative PermissionGate policy engine and async approval broker (ADR-006)."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import re
import shlex
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from agy_bot.config import PermissionsConfig, UserRole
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

_AGY_ACCOUNT_PREFIX_RE = re.compile(r"^AGY_ACCOUNT=[a-zA-Z0-9._@+-]+$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_PLUGIN_SCRIPT_PATH_RE = re.compile(
    r"^/Users/(?!\.\.?/)[a-zA-Z0-9._-]+/\.gemini/config/plugins/"
    r"(?P<plugin>gmail|gcalendar|gdrive|gdocs|gsheets|gslides)/"
    r"skills/(?!\.\.?/)[a-zA-Z0-9_-]+/scripts/(?P=plugin)$"
)
_EXTERNAL_UNTRUSTED_SHELL_RE = re.compile(
    r"(?i)(?:^|[\s;|&`(])(?:curl|wget|gmail|gcalendar|gdrive|gdocs|gsheets|gslides)\b"
    r"|/\.gemini/config/plugins/(?:gmail|gcalendar|gdrive|gdocs|gsheets|gslides)/"
)

# Explicit pure-read, non-file-writing subcommands (excludes download/download-attachment/export).
_PURE_READONLY_PLUGIN_SUBCMDS: dict[str, frozenset[str]] = {
    "gmail": frozenset(
        {
            "search",
            "read",
            "threads",
            "list",
            "get",
            "labels",
            "profile",
            "drafts",
            "list-drafts",
            "get-draft",
            "unread",
        }
    ),
    "gcalendar": frozenset(
        {
            "events",
            "today",
            "search",
            "get",
            "instances",
            "conflicts",
            "acl",
            "list",
            "calendars",
            "freebusy",
            "working-location",
        }
    ),
    "gdrive": frozenset(
        {
            "search",
            "list",
            "get",
            "info",
            "metadata",
            "comments",
            "permissions",
            "revisions",
            "about",
        }
    ),
    "gdocs": frozenset({"get", "read", "info", "comments", "list", "structure"}),
    "gsheets": frozenset(
        {
            "get",
            "read",
            "read-all",
            "read-links",
            "info",
            "list",
            "list-sheets",
            "list-named-ranges",
            "list-filter-views",
            "list-revisions",
            "list-comments",
            "inspect-cell",
            "get-settings",
            "values",
            "metadata",
        }
    ),
    "gslides": frozenset({"get", "read", "info", "list", "metadata"}),
}

_FORBIDDEN_READONLY_FLAGS: frozenset[str] = frozenset(
    {
        "--out",
        "-o",
        "--output",
        "--dest",
        "--dir",
        "--file",
        "--body-file",
        "--config",
        "--credentials",
    }
)

_EXPLICIT_READONLY_NONSHELL_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "view_file",
        "list_directory",
        "search_directory",
        "find_file",
        "search_web",
        "read_url_content",
        "list_resources",
        "read_resource",
        "grep_search",
        "glob",
    }
)

_WORKSPACE_READ_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "read_file",
        "view_file",
        "list_directory",
        "search_directory",
        "find_file",
        "grep_search",
        "glob",
    }
)

_UNATTENDED_NETWORK_TOOLS: frozenset[str] = frozenset({"read_url_content", "search_web"})
_ASIDE_BROWSER_TOOL_RE = re.compile(
    r"(?:^|[:/_.-])aside[:/_.-]+(?:repl|exec)$",
    re.IGNORECASE,
)
_ASIDE_ANY_TOOL_RE = re.compile(
    r"(?:^|[:/_.-])aside[:/_.-]+(?:repl|exec|browser_profiles|memory_search)$",
    re.IGNORECASE,
)
_GSHEETS_SAFE_MUTATE_SUBCMDS: frozenset[str] = frozenset({"write", "append"})
_SPREADSHEET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,128}$")

_WRITE_TOOL_NAMES = {
    "write_file",
    "edit_file",
    "create_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "delete_file",
    "move_file",
    "rename_file",
    "patch_file",
    "apply_patch",
}
_WRITE_TOOL_KINDS = {"edit", "write", "create", "delete", "move"}
_SHELL_TOOL_NAMES = {"run_command", "bash", "execute_command", "terminal"}
_FAMILY_FORBIDDEN_RAW_SHELL_RE = re.compile(r"[`\n\r]|\$\(|\$\{")
_SHELL_OPERATOR_CHARS = set(";&|<>()")
_FAMILY_GCAL_READONLY_SUBCMDS = {
    "events",
    "today",
    "search",
    "get",
    "instances",
    "conflicts",
    "acl",
}
_FAMILY_GCAL_MUTATE_SUBCMDS = {
    "create",
    "update",
    "recurring",
    "delete",
    "rsvp",
}
_FAMILY_GMAIL_READONLY_SUBCMDS = {"search", "read", "threads"}
_FAMILY_GMAIL_MUTATE_SUBCMDS = {
    "send",
    "reply",
    "forward",
    "create-draft",
    "update-draft",
    "send-draft",
    "react",
    "create-reaction",
    "delete-reaction",
    "unreact",
}
_GMAIL_READONLY_VALUE_FLAGS = {"--max", "--page-token", "--page_token", "--timezone"}
_GMAIL_FILE_FLAGS = {"--file", "--body-file"}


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
    user_role: UserRole = UserRole.ADMIN
    is_tainted: bool = False
    is_private_admin_surface: bool = True
    deny_all_tools: bool = False
    allow_drafts: bool = True
    allow_network_read: bool = False
    allow_aside_read: bool = False
    allowed_gsheets_write_ids: frozenset[str] = frozenset()

    @classmethod
    def from_acp_params(
        cls,
        request_id: str | int,
        params: dict[str, Any],
        *,
        is_unattended: bool = False,
        user_role: UserRole = UserRole.ADMIN,
        is_tainted: bool = False,
        is_private_admin_surface: bool = True,
        deny_all_tools: bool = False,
        allow_drafts: bool = True,
        allow_network_read: bool = False,
        allow_aside_read: bool = False,
        allowed_gsheets_write_ids: frozenset[str] = frozenset(),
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
            user_role=user_role,
            is_tainted=is_tainted,
            is_private_admin_surface=is_private_admin_surface,
            deny_all_tools=deny_all_tools,
            allow_drafts=allow_drafts,
            allow_network_read=allow_network_read,
            allow_aside_read=allow_aside_read,
            allowed_gsheets_write_ids=allowed_gsheets_write_ids,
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
            "Destination",
            "destination",
            "DestinationPath",
            "TargetPath",
            "NewPath",
            "new_path",
            "Source",
            "source",
            "SourcePath",
            "OldPath",
            "old_path",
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


def _has_unquoted_shell_expansion(cmd: str) -> bool:
    """Return True if `cmd` contains unquoted `$` (incl. inside double quotes) or unquoted `~`."""
    in_single = False
    in_double = False
    escaped = False
    prev_boundary = True
    for ch in cmd:
        if escaped:
            escaped = False
            prev_boundary = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            prev_boundary = False
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            prev_boundary = False
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            prev_boundary = False
            continue
        if ch == "$" and not in_single:
            return True
        if ch == "~" and not in_single and not in_double and prev_boundary:
            return True
        prev_boundary = ch.isspace() or ch == "="
    return False


def _tokenize_safe_shell(cmd: str) -> list[str] | None:
    """Tokenize a simple single command; return None if chaining or subshells appear."""
    if not cmd or not cmd.strip() or _FAMILY_FORBIDDEN_RAW_SHELL_RE.search(cmd):
        return None
    try:
        lexer = shlex.shlex(cmd, posix=True, punctuation_chars=";&|<>()")
        lexer.commenters = ""
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    if not tokens:
        return None
    for tok in tokens:
        if tok and set(tok) <= _SHELL_OPERATOR_CHARS:
            return None
    return tokens


def validate_unattended_safe_draft_cmd(cmd: str) -> bool:
    """Validate `gmail mutate create-draft` with zero chaining, redirection, or local file reads."""
    if not cmd or not cmd.strip() or _has_unquoted_shell_expansion(cmd):
        return False
    tokens = _tokenize_safe_shell(cmd)
    if not tokens:
        return False
    idx = 0
    if _AGY_ACCOUNT_PREFIX_RE.match(tokens[0]):
        idx = 1
    if idx >= len(tokens) or _ENV_ASSIGN_RE.match(tokens[idx]):
        return False
    if _resolve_plugin_binary(tokens[idx]) != "gmail":
        return False
    args = tokens[idx + 1 :]
    if len(args) < 2 or args[0] != "mutate" or args[1] != "create-draft":
        return False
    for tok in args[2:]:
        low = tok.lower()
        if low in _FORBIDDEN_READONLY_FLAGS or any(
            low.startswith(f"{flag}=") for flag in _FORBIDDEN_READONLY_FLAGS
        ):
            return False
        if low.startswith("-o") and len(low) > 2 and not low.startswith("--"):
            return False
    return True


def validate_unattended_scoped_gsheets_write(cmd: str, allowed_ids: frozenset[str]) -> bool:
    """Validate `gsheets mutate write|append <ID> <RANGE> <DATA>` scoped to allowlisted IDs."""
    if not allowed_ids or not cmd or not cmd.strip() or _has_unquoted_shell_expansion(cmd):
        return False
    tokens = _tokenize_safe_shell(cmd)
    if not tokens:
        return False
    idx = 0
    if _AGY_ACCOUNT_PREFIX_RE.match(tokens[0]):
        idx = 1
    if idx >= len(tokens) or _ENV_ASSIGN_RE.match(tokens[idx]):
        return False
    if _resolve_plugin_binary(tokens[idx]) != "gsheets":
        return False
    args = tokens[idx + 1 :]
    if len(args) < 4 or args[0] != "mutate" or args[1] not in _GSHEETS_SAFE_MUTATE_SUBCMDS:
        return False
    sheet_id = args[2]
    if not _SPREADSHEET_ID_RE.match(sheet_id) or sheet_id not in allowed_ids:
        return False
    for tok in args[2:]:
        low = tok.lower()
        if low in _FORBIDDEN_READONLY_FLAGS or any(
            low.startswith(f"{flag}=") for flag in _FORBIDDEN_READONLY_FLAGS
        ):
            return False
        if low.startswith("-o") and len(low) > 2 and not low.startswith("--"):
            return False
    return True


def _is_aside_mcp_request(req: PermissionRequest) -> bool:
    if _ASIDE_ANY_TOOL_RE.search(req.tool_name or ""):
        return True
    if req.tool_name == "call_mcp_tool":
        server = (
            str(req.args.get("ServerName") or req.args.get("server_name") or "").strip().lower()
        )
        return server == "aside"
    return False


def _resolve_plugin_binary(token: str) -> str | None:
    if token in _PURE_READONLY_PLUGIN_SUBCMDS:
        return token
    match = _PLUGIN_SCRIPT_PATH_RE.match(token)
    if match is not None:
        return match.group("plugin")
    return None


def validate_pure_readonly_plugin_cmd(cmd: str, *, allow_version: bool = False) -> str | None:
    """Validate a pure-read, non-file-writing Google Workspace plugin CLI command.

    Returns canonical pattern `<plugin>:readonly:<subcmd>` (or `<plugin>:--version` when
    `allow_version=True`), or `None` if unsafe, file-writing, or ineligible.
    """
    if not cmd or not cmd.strip() or _has_unquoted_shell_expansion(cmd):
        return None
    tokens = _tokenize_safe_shell(cmd)
    if not tokens:
        return None

    idx = 0
    if _AGY_ACCOUNT_PREFIX_RE.match(tokens[0]):
        idx = 1
    if idx >= len(tokens):
        return None
    # Reject any additional env assignments (PATH=, DYLD_*, duplicate AGY_ACCOUNT=, etc.).
    if _ENV_ASSIGN_RE.match(tokens[idx]):
        return None

    plugin = _resolve_plugin_binary(tokens[idx])
    if plugin is None:
        return None

    args = tokens[idx + 1 :]
    if not args:
        return None

    # Reject forbidden file/output/credential flags anywhere in arguments.
    for tok in args:
        low = tok.lower()
        if low in _FORBIDDEN_READONLY_FLAGS or any(
            low.startswith(f"{flag}=") for flag in _FORBIDDEN_READONLY_FLAGS
        ):
            return None
        if low.startswith("-o") and len(low) > 2 and not low.startswith("--"):
            return None

    if allow_version and args in (["--version"], ["-v"]):
        return f"{plugin}:--version"

    if len(args) >= 2 and args[0] == "readonly":
        subcmd = args[1]
        if subcmd in _PURE_READONLY_PLUGIN_SUBCMDS[plugin]:
            return f"{plugin}:readonly:{subcmd}"
    return None


def is_valid_learned_allowlist_entry(kind: str, pattern: str) -> bool:
    """Defense-in-depth validation for Signal 4 learned allowlist entries."""
    if kind == "read_tool":
        return pattern in _EXPLICIT_READONLY_NONSHELL_TOOLS
    if kind == "readonly_cli":
        parts = pattern.split(":")
        if len(parts) != 3 or parts[1] != "readonly":
            return False
        plugin, _, subcmd = parts
        return (
            plugin in _PURE_READONLY_PLUGIN_SUBCMDS
            and subcmd in _PURE_READONLY_PLUGIN_SUBCMDS[plugin]
        )
    return False


def extract_signal4_candidate(
    req: PermissionRequest,
    *,
    static_read_tools: set[str] | frozenset[str] = frozenset(),
) -> tuple[str, str] | None:
    """Return `(kind, pattern)` if `req` is eligible for Signal 4 allowlist suggestions."""
    if req.tool_name in _WRITE_TOOL_NAMES or req.tool_kind in _WRITE_TOOL_KINDS:
        return None
    if req.tool_name in _SHELL_TOOL_NAMES or req.tool_kind == "execute":
        pat = validate_pure_readonly_plugin_cmd(req.command_line(), allow_version=False)
        if pat is not None and is_valid_learned_allowlist_entry("readonly_cli", pat):
            return ("readonly_cli", pat)
        return None
    if (
        req.tool_name in _EXPLICIT_READONLY_NONSHELL_TOOLS
        and req.tool_name not in static_read_tools
    ):
        return ("read_tool", req.tool_name)
    return None


def is_external_untrusted_read_request(req: PermissionRequest) -> bool:
    """Return True if `req` reads external untrusted data (web, Aside, curl/wget, or plugins)."""
    if req.tool_name in _UNATTENDED_NETWORK_TOOLS:
        return True
    if _ASIDE_BROWSER_TOOL_RE.search(req.tool_name or ""):
        return True
    if req.tool_name == "call_mcp_tool":
        server = (
            str(req.args.get("ServerName") or req.args.get("server_name") or "").strip().lower()
        )
        tool = str(req.args.get("ToolName") or req.args.get("tool_name") or "").strip().lower()
        if server == "aside" and tool in ("repl", "exec"):
            return True
    if req.tool_name in _SHELL_TOOL_NAMES or req.tool_kind == "execute":
        cmd = req.command_line()
        if not cmd:
            return False
        tokens = _tokenize_safe_shell(cmd)
        if tokens:
            idx = 1 if _AGY_ACCOUNT_PREFIX_RE.match(tokens[0]) else 0
            if idx < len(tokens) and (
                _resolve_plugin_binary(tokens[idx]) is not None
                or tokens[idx] in ("curl", "wget")
            ):
                return True
        # Fail closed on piped/chained commands referencing plugins, curl, or wget.
        if _EXTERNAL_UNTRUSTED_SHELL_RE.search(cmd):
            return True
    return False


PromptHandler = Callable[[str, PermissionRequest], Awaitable[None]]
TimeoutHandler = Callable[[str, PermissionRequest], Awaitable[None]]
LearnedAllowlistProvider = Callable[[], set[tuple[str, str]]]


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
        learned_allowlist_provider: LearnedAllowlistProvider | None = None,
    ) -> None:
        self.config = config
        self.workspace_dir = workspace_dir.resolve()
        self.memory_dir = (self.workspace_dir / "memory").resolve()
        self.base_dir = base_dir.resolve()
        self.db = db
        self._learned_allowlist_provider = learned_allowlist_provider

        self._session_allows: dict[str, set[str]] = {}
        self._pending: dict[str, _PendingApproval] = {}
        self._prompt_handler: PromptHandler | None = None
        self._timeout_handler: TimeoutHandler | None = None

    def set_learned_allowlist_provider(self, provider: LearnedAllowlistProvider | None) -> None:
        self._learned_allowlist_provider = provider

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
        if decision == PermissionDecision.ALLOW_SESSION and not pending.request.is_tainted:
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

    def _is_inside_workspace(self, raw_path: str) -> bool:
        resolved = self._resolve_path(raw_path)
        return resolved.is_relative_to(self.workspace_dir)

    def _is_shell_tool(self, req: PermissionRequest) -> bool:
        if req.tool_name == "call_mcp_tool" or _is_aside_mcp_request(req):
            return False
        return req.tool_name in _SHELL_TOOL_NAMES or req.tool_kind == "execute"

    def _is_write_tool(self, req: PermissionRequest) -> bool:
        return req.tool_name in _WRITE_TOOL_NAMES or req.tool_kind in _WRITE_TOOL_KINDS

    def _is_workspace_read_tool(self, req: PermissionRequest) -> bool:
        return req.tool_name in _WORKSPACE_READ_TOOL_NAMES or req.tool_kind in {"read", "search"}

    @staticmethod
    def _tokenize_safe_shell(cmd: str) -> list[str] | None:
        return _tokenize_safe_shell(cmd)

    def _evaluate_family_gcalendar(self, tokens: list[str]) -> tuple[PolicyAction, str]:
        if tokens in (["gcalendar", "--version"], ["gcalendar", "-v"]):
            return PolicyAction.ALLOW, "family_calendar_version"
        allowed_cals = set(self.config.family_calendar_ids)
        if not allowed_cals or len(tokens) < 3:
            return PolicyAction.DENY, "family_calendar_not_configured"

        for tok in tokens[3:]:
            low = tok.lower()
            if low in _FORBIDDEN_READONLY_FLAGS or any(
                low.startswith(f"{flag}=") for flag in _FORBIDDEN_READONLY_FLAGS
            ):
                return PolicyAction.DENY, "family_calendar_file_flag_denied"

        namespace, subcmd = tokens[1], tokens[2]
        if namespace == "readonly":
            if "*" in allowed_cals:
                if subcmd not in _PURE_READONLY_PLUGIN_SUBCMDS["gcalendar"]:
                    return PolicyAction.DENY, "family_calendar_subcommand_denied"
                return PolicyAction.ALLOW, "family_calendar_readonly_all"
            if subcmd not in _FAMILY_GCAL_READONLY_SUBCMDS:
                return PolicyAction.DENY, "family_calendar_subcommand_denied"
        elif namespace == "mutate":
            if not self.config.family_allow_write:
                return PolicyAction.DENY, "family_calendar_write_disabled"
            if subcmd not in _FAMILY_GCAL_MUTATE_SUBCMDS:
                return PolicyAction.DENY, "family_calendar_subcommand_denied"
            if "*" in allowed_cals:
                return PolicyAction.ALLOW, "family_calendar_mutate"
        else:
            return PolicyAction.DENY, "family_calendar_namespace_denied"

        cal_values: list[str] = []
        args = tokens[3:]
        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--cal":
                if i + 1 >= len(args):
                    return PolicyAction.DENY, "family_calendar_missing_cal_value"
                cal_values.append(args[i + 1])
                i += 2
                continue
            if tok.startswith("--cal="):
                cal_values.append(tok.split("=", 1)[1])
            i += 1

        if not cal_values or not all(c in allowed_cals for c in cal_values):
            return PolicyAction.DENY, "family_calendar_scope_denied"
        return PolicyAction.ALLOW, f"family_calendar_{namespace}"

    def _evaluate_family_gmail(self, tokens: list[str]) -> tuple[PolicyAction, str]:
        if tokens in (["gmail", "--version"], ["gmail", "-v"]):
            return PolicyAction.ALLOW, "family_gmail_version"
        family_label = self.config.family_gmail_label.strip()
        if not family_label or len(tokens) < 3:
            return PolicyAction.DENY, "family_gmail_not_configured"

        # Block local file reading/attachment/output flags so Mac files cannot be exfiltrated.
        forbidden_flags = _GMAIL_FILE_FLAGS | _FORBIDDEN_READONLY_FLAGS
        for tok in tokens[3:]:
            low = tok.lower()
            if low in forbidden_flags or any(low.startswith(f"{f}=") for f in forbidden_flags):
                return PolicyAction.DENY, "family_gmail_file_flag_denied"
            if low.startswith("-o") and len(low) > 2 and not low.startswith("--"):
                return PolicyAction.DENY, "family_gmail_file_flag_denied"

        namespace, subcmd = tokens[1], tokens[2]
        if namespace == "readonly":
            if family_label == "*":
                if subcmd not in _PURE_READONLY_PLUGIN_SUBCMDS["gmail"]:
                    return PolicyAction.DENY, "family_gmail_subcommand_denied"
                return PolicyAction.ALLOW, "family_gmail_readonly_all"
            if subcmd not in _FAMILY_GMAIL_READONLY_SUBCMDS:
                return PolicyAction.DENY, "family_gmail_subcommand_denied"

            query_parts: list[str] = []
            args = tokens[3:]
            i = 0
            after_double_dash = False
            while i < len(args):
                tok = args[i]
                if not after_double_dash:
                    if tok == "--":
                        after_double_dash = True
                        i += 1
                        continue
                    if tok in _GMAIL_READONLY_VALUE_FLAGS:
                        i += 2
                        continue
                    if tok.startswith("-"):
                        i += 1
                        continue
                query_parts.append(tok)
                i += 1

            query = " ".join(query_parts).strip()
            if not query:
                return PolicyAction.DENY, "family_gmail_query_missing"
            if "{" in query or "}" in query or re.search(r"(?:^|\s)OR(?:\s|$)", query):
                return PolicyAction.DENY, "family_gmail_or_operator_denied"

            escaped = re.escape(family_label)
            label_pat = re.compile(
                rf'(?i)(?:^|[\s(])label:(?:{escaped}|"{escaped}")(?=$|[\s)])'
            )
            if not label_pat.search(query):
                return PolicyAction.DENY, "family_gmail_label_required"
            return PolicyAction.ALLOW, "family_gmail_read"

        if namespace == "mutate":
            if not self.config.family_allow_write:
                return PolicyAction.DENY, "family_gmail_write_disabled"
            if subcmd not in _FAMILY_GMAIL_MUTATE_SUBCMDS:
                return PolicyAction.DENY, "family_gmail_subcommand_denied"
            return PolicyAction.ALLOW, "family_gmail_write"

        return PolicyAction.DENY, "family_gmail_namespace_denied"

    def _evaluate_family_shell(self, cmd: str) -> tuple[PolicyAction, str]:
        if not cmd or not cmd.strip() or _has_unquoted_shell_expansion(cmd):
            return PolicyAction.DENY, "family_shell_unsafe"
        tokens = self._tokenize_safe_shell(cmd)
        if not tokens:
            return PolicyAction.DENY, "family_shell_unsafe"
        idx = 1 if _AGY_ACCOUNT_PREFIX_RE.match(tokens[0]) else 0
        if idx >= len(tokens) or _ENV_ASSIGN_RE.match(tokens[idx]):
            return PolicyAction.DENY, "family_shell_unsafe"
        binary = _resolve_plugin_binary(tokens[idx])
        norm_tokens = [binary, *tokens[idx + 1 :]] if binary else []
        if binary == "gcalendar":
            return self._evaluate_family_gcalendar(norm_tokens)
        if binary == "gmail":
            return self._evaluate_family_gmail(norm_tokens)
        return PolicyAction.DENY, "family_shell_command_denied"

    def _matches_learned_allowlist(self, req: PermissionRequest) -> bool:
        if self._learned_allowlist_provider is None:
            return False
        if (
            req.user_role != UserRole.ADMIN
            or req.is_unattended
            or req.is_tainted
            or not req.is_private_admin_surface
        ):
            return False
        candidate = extract_signal4_candidate(req)
        if candidate is None:
            return False
        kind, pattern = candidate
        if not is_valid_learned_allowlist_entry(kind, pattern):
            return False
        active_entries = self._learned_allowlist_provider()
        return (kind, pattern) in active_entries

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

        # 2. Explicit turn-level tool disable (e.g., Consolidation Pass 1 / injected Pass 2).
        if req.deny_all_tools:
            return PolicyAction.DENY, "turn_tools_disabled"

        # 3. Unattended guard (scheduled heartbeats / cron / incoming email / consolidation).
        if req.is_unattended:
            if _is_aside_mcp_request(req):
                if req.allow_aside_read:
                    return PolicyAction.ALLOW, "unattended_scoped_aside_read"
                return PolicyAction.DENY, "unattended_aside_blocked"
            if req.tool_name == "call_mcp_tool":
                return PolicyAction.DENY, "unattended_mcp_blocked"
            if self._is_shell_tool(req):
                cmd = req.command_line()
                for pat in _UNATTENDED_BLOCKED_SHELL_PATTERNS:
                    if pat.search(cmd):
                        return PolicyAction.DENY, "unattended_external_send_blocked"
                if validate_pure_readonly_plugin_cmd(cmd, allow_version=True) is not None:
                    return PolicyAction.ALLOW, "unattended_readonly_plugin"
                if req.allowed_gsheets_write_ids and validate_unattended_scoped_gsheets_write(
                    cmd, req.allowed_gsheets_write_ids
                ):
                    return PolicyAction.ALLOW, "unattended_scoped_gsheets_write"
                if (
                    req.allow_drafts
                    and self.config.unattended_allow_drafts
                    and validate_unattended_safe_draft_cmd(cmd)
                ):
                    return PolicyAction.ALLOW, "unattended_safe_draft"
                return PolicyAction.DENY, "unattended_shell_blocked"
            if self._is_write_tool(req):
                return PolicyAction.DENY, "unattended_write_blocked"
            if req.tool_name in _UNATTENDED_NETWORK_TOOLS:
                if req.allow_network_read:
                    return PolicyAction.ALLOW, "unattended_scoped_network_read"
                return PolicyAction.DENY, "unattended_network_read_blocked"

        # 4. Non-admin role policy (strictly enforced before admin surface/taint ASK rules).
        if req.user_role == UserRole.NORMAL:
            if req.tool_name in self.config.normal_allowed_tools:
                return PolicyAction.ALLOW, "normal_allowed_tool"
            return PolicyAction.DENY, "normal_user_tool_denied"

        if req.user_role == UserRole.FAMILY:
            if req.tool_name in self.config.normal_allowed_tools:
                return PolicyAction.ALLOW, "family_allowed_tool"
            if self._is_shell_tool(req):
                return self._evaluate_family_shell(req.command_line())
            return PolicyAction.DENY, "family_user_tool_denied"

        # 5. Shared-surface privacy guard (never expose workspace files in shared channels).
        if not req.is_private_admin_surface and (
            self._is_write_tool(req) or self._is_workspace_read_tool(req)
        ):
            paths = req.target_paths()
            if not paths or any(self._is_inside_workspace(p) for p in paths):
                return PolicyAction.DENY, "shared_surface_workspace_blocked"

        # 6. Tainted interactive guard (enforced BEFORE autonomous mode and session allowlists).
        if req.is_tainted:
            if self._is_write_tool(req):
                paths = req.target_paths()
                if not paths or any(self._is_inside_workspace(p) for p in paths):
                    return PolicyAction.DENY, "tainted_workspace_write_blocked"
            if self._is_shell_tool(req):
                return PolicyAction.ASK, "tainted_shell_requires_approval"

        # 7. Mode-based evaluation.
        if self.config.mode == "strict":
            return PolicyAction.ASK, "strict_mode"

        if self.config.mode == "autonomous":
            return PolicyAction.ALLOW, "autonomous_mode"

        # 8. Default: sandboxed_confirm.
        if req.tool_name in self._session_allows.get(req.session_id, set()):
            return PolicyAction.ALLOW, "session_allowlist"

        if req.tool_name in self.config.auto_approve_read_tools:
            return PolicyAction.ALLOW, "allowlisted_read_tool"

        if self._matches_learned_allowlist(req):
            return PolicyAction.ALLOW, "learned_allowlist"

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
        except asyncio.CancelledError:
            self._pending.pop(approval_id, None)
            raise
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
        reason = "session_cancelled" if decided_by == "session_cancelled" else "user_decision"
        outcome = PermissionOutcome(
            decision=decision,
            option_id=self._pick_option_id(req.options, allow=allowed),
            decided_by=decided_by,
            reason=reason,
        )
        await self._audit(req, outcome)
        return outcome

    async def _audit(self, req: PermissionRequest, outcome: PermissionOutcome) -> None:
        candidate = extract_signal4_candidate(
            req, static_read_tools=frozenset(self.config.auto_approve_read_tools)
        )
        candidate_pattern = f"{candidate[0]}:{candidate[1]}" if candidate is not None else ""
        await self.db.record_approval(
            session_id=req.session_id,
            tool_name=req.tool_name,
            tool_summary=req.summary(),
            decision=outcome.decision.value,
            decided_by=outcome.decided_by,
            user_role=req.user_role.value,
            is_unattended=req.is_unattended,
            is_tainted=req.is_tainted,
            decision_reason=outcome.reason,
            candidate_pattern=candidate_pattern,
        )
