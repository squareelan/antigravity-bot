"""Async JSON-RPC 2.0 NDJSON client for `agy acp --sandbox` (ADR-002)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agy_bot.config import AgyConfig, UserRole
from agy_bot.permissions import (
    PermissionDecision,
    PermissionOutcome,
    PermissionRequest,
    is_external_untrusted_read_request,
)

logger = logging.getLogger("agy_bot.engine")


class EngineError(RuntimeError):
    """Base error for AgyAcpEngine failures."""


class EngineCrashedError(EngineError):
    """Raised when the underlying `agy acp` subprocess exits unexpectedly."""

    def __init__(self, message: str, *, had_tool_calls: bool = False) -> None:
        super().__init__(message)
        self.had_tool_calls = had_tool_calls


class TurnTimeoutError(EngineError):
    """Raised when an ACP turn goes idle past `turn_timeout_seconds`."""


class SessionLoadError(EngineError):
    """Raised when `session/load` fails or is unsupported."""


@dataclass(frozen=True)
class AcpUpdate:
    session_id: str
    kind: str
    text: str = ""
    tool_name: str = ""
    tool_title: str = ""
    tool_status: str = ""
    usage_used: int | None = None
    usage_size: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_acp_params(cls, params: dict[str, Any]) -> AcpUpdate:
        session_id = str(params.get("sessionId", ""))
        update = params.get("update") or {}
        kind = str(update.get("sessionUpdate", ""))
        content = update.get("content")
        text = ""
        if isinstance(content, dict) and isinstance(content.get("text"), str):
            text = content["text"]
        used = update.get("used") if isinstance(update.get("used"), int) else None
        size = update.get("size") if isinstance(update.get("size"), int) else None
        return cls(
            session_id=session_id,
            kind=kind,
            text=text,
            tool_name=str(update.get("name", "")),
            tool_title=str(update.get("title", "")),
            tool_status=str(update.get("status", "")),
            usage_used=used,
            usage_size=size,
            raw=update,
        )


@dataclass(frozen=True)
class TurnResult:
    session_id: str
    text: str
    stop_reason: str
    usage: dict[str, Any] = field(default_factory=dict)
    context_used: int | None = None
    context_size: int | None = None
    read_untrusted: bool = False


UpdateCallback = Callable[[AcpUpdate], Awaitable[None]]
PermissionCallback = Callable[[PermissionRequest], Awaitable[PermissionOutcome]]


def _scrubbed_env(workspace_dir: Path | None = None) -> dict[str, str]:
    """Return process env with secrets removed and workspace isolated from parent git repos."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("SLACK_") and not k.startswith("GMAIL_IMAP_")
    }
    if workspace_dir is not None:
        ceiling = str(workspace_dir.resolve().parent)
        existing = env.get("GIT_CEILING_DIRECTORIES", "")
        parts = [p for p in existing.split(os.pathsep) if p]
        if ceiling not in parts:
            parts.append(ceiling)
        env["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(parts)
    return env


class AgyAcpEngine:
    """Manages a persistent `agy acp --sandbox` subprocess over NDJSON JSON-RPC 2.0."""

    def __init__(
        self,
        *,
        config: AgyConfig,
        workspace_dir: Path,
        on_permission_request: PermissionCallback | None = None,
        command_override: list[str] | None = None,
        restart_backoff_sec: float = 0.5,
    ) -> None:
        self.config = config
        self.workspace_dir = workspace_dir.resolve()
        self.on_permission_request = on_permission_request
        self._command_override = command_override
        self._restart_backoff_sec = restart_backoff_sec

        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._start_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._update_callbacks: dict[str, UpdateCallback] = {}
        self._active_turns: dict[str, list[str]] = {}
        self._turn_usage: dict[str, tuple[int | None, int | None]] = {}
        self._turn_activity: dict[str, asyncio.Event] = {}
        self._turn_had_tool_call: dict[str, bool] = {}
        self._turn_read_untrusted: dict[str, bool] = {}
        self._unattended_sessions: set[str] = set()
        self._tainted_sessions: set[str] = set()
        self._deny_all_tools_sessions: set[str] = set()
        self._session_private_admin: dict[str, bool] = {}
        self._session_allow_drafts: dict[str, bool] = {}
        self._session_allow_network_read: dict[str, bool] = {}
        self._session_allow_aside_read: dict[str, bool] = {}
        self._session_allowed_gsheets_write_ids: dict[str, frozenset[str]] = {}
        self._session_roles: dict[str, UserRole] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._permission_tasks: dict[str, set[asyncio.Task[None]]] = {}

        self.agent_capabilities: dict[str, Any] = {}
        self.agent_info: dict[str, Any] = {}
        self.stderr_tail: list[str] = []
        self._closed = False
        self._restart_count = 0

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def supports_load_session(self) -> bool:
        return bool(
            self.agent_capabilities.get("loadSession")
            or self.agent_capabilities.get("load_session")
        )

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    def _build_command(self) -> list[str]:
        if self._command_override is not None:
            return list(self._command_override)
        cmd = [str(self.config.binary), "acp"]
        if self.config.sandbox:
            cmd.append("--sandbox")
        for extra in self.config.extra_dirs:
            cmd.extend(["--add-dir", str(extra)])
        return cmd

    async def start(self) -> None:
        """Start `agy acp --sandbox` (if not running) and complete `initialize`."""
        async with self._start_lock:
            if self.is_running:
                return
            self._closed = False
            self.workspace_dir.mkdir(parents=True, exist_ok=True)
            cmd = self._build_command()
            logger.info("Starting ACP subprocess: %s (cwd=%s)", cmd[0], self.workspace_dir)

            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self.workspace_dir),
                env=_scrubbed_env(self.workspace_dir),
                limit=self.config.stream_limit_bytes,
                start_new_session=True,
            )
            self._reader_task = asyncio.create_task(self._read_stdout(), name="acp-stdout")
            self._stderr_task = asyncio.create_task(self._read_stderr(), name="acp-stderr")

            resp = await self._send_request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "antigravity-bot", "version": "0.1.0"},
                },
                timeout=30.0,
            )
            result = resp.get("result") or {}
            self.agent_capabilities = result.get("agentCapabilities") or {}
            self.agent_info = result.get("agentInfo") or {}
            logger.info(
                "ACP initialized: %s (loadSession=%s)",
                self.agent_info.get("name", "unknown"),
                self.supports_load_session,
            )

    async def close(self) -> None:
        """Gracefully terminate the ACP subprocess group and cancel background tasks."""
        self._closed = True
        for tasks in list(self._permission_tasks.values()):
            for task in list(tasks):
                task.cancel()
        self._permission_tasks.clear()

        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.stdin and not proc.stdin.is_closing():
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    with contextlib.suppress(Exception):
                        await proc.wait()

        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._reader_task = None
        self._stderr_task = None

        self._fail_pending(EngineCrashedError("ACP engine closed"))

    async def _ensure_running(self) -> None:
        if self.is_running:
            return
        if self._restart_count > 0:
            delay = min(self._restart_backoff_sec * (2 ** min(self._restart_count - 1, 4)), 10.0)
            logger.warning("Respawning ACP subprocess after %.2fs backoff", delay)
            await asyncio.sleep(delay)
        await self.start()

    async def _apply_session_config(self, session_id: str) -> None:
        """Apply optional model / thought_level overrides via ACP session/set_config_option."""
        overrides: list[tuple[str, str]] = []
        if self.config.model.strip():
            overrides.append(("model", self.config.model.strip()))
        if self.config.thought_level.strip():
            overrides.append(("thought_level", self.config.thought_level.strip()))
        for config_id, value in overrides:
            try:
                await self._send_request(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": config_id, "value": value},
                    timeout=10.0,
                )
            except EngineError as exc:
                logger.debug(
                    "ACP session/set_config_option(%s=%s) ignored: %s",
                    config_id,
                    value,
                    exc,
                )

    async def new_session(self) -> str:
        await self._ensure_running()
        resp = await self._send_request(
            "session/new",
            {"cwd": str(self.workspace_dir), "mcpServers": []},
            timeout=30.0,
        )
        session_id = str((resp.get("result") or {}).get("sessionId", ""))
        if not session_id:
            raise EngineError(f"session/new returned no sessionId: {resp}")
        await self._apply_session_config(session_id)
        return session_id

    async def load_session(self, session_id: str) -> str:
        await self._ensure_running()
        if not self.supports_load_session:
            raise SessionLoadError("ACP server does not advertise loadSession")
        try:
            resp = await self._send_request(
                "session/load",
                {
                    "sessionId": session_id,
                    "cwd": str(self.workspace_dir),
                    "mcpServers": [],
                },
                timeout=30.0,
            )
        except EngineError as exc:
            raise SessionLoadError(str(exc)) from exc
        loaded = str((resp.get("result") or {}).get("sessionId", session_id))
        final_id = loaded or session_id
        await self._apply_session_config(final_id)
        return final_id

    async def prompt(
        self,
        session_id: str,
        text: str,
        *,
        on_update: UpdateCallback | None = None,
        is_unattended: bool = False,
        user_role: UserRole = UserRole.ADMIN,
        is_tainted: bool = False,
        is_private_admin_surface: bool = True,
        deny_all_tools: bool = False,
        allow_drafts: bool = True,
        allow_network_read: bool = False,
        allow_aside_read: bool = False,
        allowed_gsheets_write_ids: frozenset[str] = frozenset(),
        timeout_seconds: float | None = None,
    ) -> TurnResult:
        """Send a prompt on `session_id`, serializing concurrent turns on the same session."""
        await self._ensure_running()
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        idle_timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(self.config.turn_timeout_seconds)
        )

        async with lock:
            await self._ensure_running()
            chunks: list[str] = []
            activity = asyncio.Event()
            self._active_turns[session_id] = chunks
            self._turn_usage[session_id] = (None, None)
            self._turn_activity[session_id] = activity
            self._turn_had_tool_call[session_id] = False
            self._turn_read_untrusted[session_id] = False
            if on_update is not None:
                self._update_callbacks[session_id] = on_update
            if is_unattended:
                self._unattended_sessions.add(session_id)
            if is_tainted:
                self._tainted_sessions.add(session_id)
            if deny_all_tools:
                self._deny_all_tools_sessions.add(session_id)
            self._session_private_admin[session_id] = is_private_admin_surface
            self._session_allow_drafts[session_id] = allow_drafts
            self._session_allow_network_read[session_id] = allow_network_read
            self._session_allow_aside_read[session_id] = allow_aside_read
            self._session_allowed_gsheets_write_ids[session_id] = allowed_gsheets_write_ids
            self._session_roles[session_id] = user_role

            try:
                req_task = asyncio.create_task(
                    self._send_request(
                        "session/prompt",
                        {
                            "sessionId": session_id,
                            "prompt": [{"type": "text", "text": text}],
                        },
                        timeout=None,
                    )
                )
                resp = await self._await_with_idle_timeout(
                    req_task, activity, idle_timeout, session_id
                )
                result = resp.get("result") or {}
                used, size = self._turn_usage.get(session_id, (None, None))
                return TurnResult(
                    session_id=session_id,
                    text="".join(chunks).strip(),
                    stop_reason=str(result.get("stopReason", "end_turn")),
                    usage=result.get("usage") or {},
                    context_used=used,
                    context_size=size,
                    read_untrusted=self._turn_read_untrusted.get(session_id, False),
                )
            except EngineCrashedError as exc:
                raise EngineCrashedError(
                    str(exc),
                    had_tool_calls=self._turn_had_tool_call.get(session_id, False),
                ) from exc
            finally:
                self._active_turns.pop(session_id, None)
                self._update_callbacks.pop(session_id, None)
                self._turn_usage.pop(session_id, None)
                self._turn_activity.pop(session_id, None)
                self._turn_had_tool_call.pop(session_id, None)
                self._turn_read_untrusted.pop(session_id, None)
                self._unattended_sessions.discard(session_id)
                self._tainted_sessions.discard(session_id)
                self._deny_all_tools_sessions.discard(session_id)
                self._session_private_admin.pop(session_id, None)
                self._session_allow_drafts.pop(session_id, None)
                self._session_allow_network_read.pop(session_id, None)
                self._session_allow_aside_read.pop(session_id, None)
                self._session_allowed_gsheets_write_ids.pop(session_id, None)
                self._session_roles.pop(session_id, None)

    async def _await_with_idle_timeout(
        self,
        req_task: asyncio.Task[dict[str, Any]],
        activity: asyncio.Event,
        idle_timeout: float,
        session_id: str,
    ) -> dict[str, Any]:
        while not req_task.done():
            activity.clear()
            act_wait = asyncio.create_task(activity.wait())
            done, pending = await asyncio.wait(
                {req_task, act_wait},
                timeout=idle_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                if p is act_wait:
                    p.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await p
            if req_task in done:
                return req_task.result()
            if act_wait not in done:
                # Idle timeout expired with no updates or completion.
                logger.warning(
                    "ACP turn idle timeout (%.1fs) on session %s; cancelling",
                    idle_timeout,
                    session_id,
                )
                with contextlib.suppress(Exception):
                    await self.cancel(session_id)
                req_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await req_task
                raise TurnTimeoutError(
                    f"ACP turn exceeded idle timeout ({idle_timeout:.0f}s) on session {session_id}"
                )
        return req_task.result()

    async def cancel(self, session_id: str) -> None:
        """Send `session/cancel` and abort any pending reverse-RPC permission tasks."""
        for task in list(self._permission_tasks.pop(session_id, set())):
            task.cancel()
        if self.is_running:
            await self._send_raw(
                {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": session_id},
                }
            )

    async def _send_raw(self, payload: dict[str, Any]) -> None:
        if not self.is_running or self._proc is None or self._proc.stdin is None:
            raise EngineCrashedError("ACP subprocess is not running")
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(line)
            await self._proc.stdin.drain()

    async def _send_request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float | None = 30.0,
    ) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await self._send_raw(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            )
            if timeout is None:
                resp = await fut
            else:
                resp = await asyncio.wait_for(fut, timeout=timeout)
        except Exception:
            self._pending.pop(req_id, None)
            raise

        if "error" in resp:
            err = resp["error"]
            raise EngineError(f"ACP error on {method}: {err}")
        return resp

    async def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                self.stderr_tail.append(text)
                if len(self.stderr_tail) > 50:
                    self.stderr_tail.pop(0)
                logger.debug("acp stderr: %s", text)

    async def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    logger.warning("Ignoring non-JSON line from ACP stdout: %.120s", text)
                    continue
                await self._dispatch(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("ACP stdout reader failed: %s", exc)
        finally:
            if not self._closed:
                self._restart_count += 1
                logger.error(
                    "ACP subprocess exited unexpectedly (returncode=%s)",
                    proc.returncode,
                )
                self._proc = None
                self._fail_pending(EngineCrashedError("ACP subprocess exited unexpectedly"))

    def _fail_pending(self, exc: Exception) -> None:
        for req_id, fut in list(self._pending.items()):
            self._pending.pop(req_id, None)
            if not fut.done():
                fut.set_exception(exc)

    async def _dispatch(self, msg: dict[str, Any]) -> None:
        # JSON-RPC response to our client request.
        if "id" in msg and "method" not in msg:
            req_id = msg["id"]
            fut = self._pending.pop(req_id, None)
            if fut and not fut.done():
                fut.set_result(msg)
            return

        method = msg.get("method", "")
        params = msg.get("params") or {}

        if method == "session/update":
            update = AcpUpdate.from_acp_params(params)
            sid = update.session_id
            if sid in self._turn_activity:
                self._turn_activity[sid].set()
            if update.kind == "agent_message_chunk" and update.text and sid in self._active_turns:
                self._active_turns[sid].append(update.text)
            if update.kind in ("tool_call", "tool_call_update") and sid in self._turn_had_tool_call:
                self._turn_had_tool_call[sid] = True
                if sid in self._turn_read_untrusted and update.tool_status.lower() not in (
                    "pending",
                    "rejected",
                    "denied",
                    "cancelled",
                ):
                    probe_req = PermissionRequest.from_acp_params(
                        "update",
                        {"sessionId": sid, "toolCall": update.raw},
                    )
                    if is_external_untrusted_read_request(probe_req):
                        self._turn_read_untrusted[sid] = True
            if update.kind == "usage_update" and sid in self._turn_usage:
                self._turn_usage[sid] = (update.usage_used, update.usage_size)
            cb = self._update_callbacks.get(sid)
            if cb is not None:
                try:
                    await cb(update)
                except Exception:
                    logger.exception("Update callback failed for session %s", sid)
            return

        if method == "session/request_permission" and "id" in msg:
            req_id = msg["id"]  # Preserve exact int or str JSON-RPC id (verified string in T02)
            sid = str(params.get("sessionId", ""))
            if sid in self._turn_activity:
                self._turn_activity[sid].set()
            if sid in self._turn_had_tool_call:
                self._turn_had_tool_call[sid] = True
            effective_tainted = (sid in self._tainted_sessions) or self._turn_read_untrusted.get(
                sid, False
            )
            req = PermissionRequest.from_acp_params(
                req_id,
                params,
                is_unattended=(sid in self._unattended_sessions),
                user_role=self._session_roles.get(sid, UserRole.ADMIN),
                is_tainted=effective_tainted,
                is_private_admin_surface=self._session_private_admin.get(sid, True),
                deny_all_tools=(sid in self._deny_all_tools_sessions),
                allow_drafts=self._session_allow_drafts.get(sid, True),
                allow_network_read=self._session_allow_network_read.get(sid, False),
                allow_aside_read=self._session_allow_aside_read.get(sid, False),
                allowed_gsheets_write_ids=self._session_allowed_gsheets_write_ids.get(
                    sid, frozenset()
                ),
            )
            task = asyncio.create_task(
                self._handle_permission_reverse_rpc(req),
                name=f"acp-perm-{sid}-{req_id}",
            )
            self._permission_tasks.setdefault(sid, set()).add(task)
            task.add_done_callback(
                lambda t, session=sid: self._permission_tasks.get(session, set()).discard(t)
            )

    async def _handle_permission_reverse_rpc(self, req: PermissionRequest) -> None:
        try:
            if self.on_permission_request is None:
                outcome = PermissionOutcome(
                    decision=PermissionDecision.DENY,
                    option_id=None,
                    decided_by="no_callback",
                    reason="fail_closed_no_callback",
                )
            else:
                outcome = await self.on_permission_request(req)
            if (
                req.session_id in self._turn_read_untrusted
                and outcome.decision
                in (PermissionDecision.ALLOW_ONCE, PermissionDecision.ALLOW_SESSION)
                and is_external_untrusted_read_request(req)
            ):
                self._turn_read_untrusted[req.session_id] = True
            if req.session_id in self._turn_activity:
                self._turn_activity[req.session_id].set()
            await self._send_raw(
                {
                    "jsonrpc": "2.0",
                    "id": req.request_id,
                    "result": outcome.to_acp_result(),
                }
            )
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await self._send_raw(
                    {
                        "jsonrpc": "2.0",
                        "id": req.request_id,
                        "result": {"outcome": {"outcome": "cancelled"}},
                    }
                )
        except Exception:
            logger.exception("Failed handling reverse permission RPC id=%r", req.request_id)
            with contextlib.suppress(Exception):
                await self._send_raw(
                    {
                        "jsonrpc": "2.0",
                        "id": req.request_id,
                        "result": {"outcome": {"outcome": "cancelled"}},
                    }
                )
