"""Protocol-accurate fake ACP stdio server matching T02 Antigravity ACP v1.5.24 traces."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any


class FakeAcpServer:
    def __init__(self) -> None:
        self._sessions: dict[str, list[str]] = {}
        self._session_configs: dict[str, dict[str, str]] = {}
        self._session_counter = 0
        self._perm_counter = 0
        self._pending_perms: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._active_turns: dict[str, asyncio.Task[None]] = {}
        self._cancelled: set[str] = set()

    def _emit(self, payload: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
        sys.stdout.flush()

    async def handle_line(self, line: str) -> None:
        msg = json.loads(line)

        # Client response to our reverse session/request_permission call.
        if "id" in msg and "method" not in msg:
            fut = self._pending_perms.pop(str(msg["id"]), None)
            if fut and not fut.done():
                fut.set_result(msg)
            return

        method = msg.get("method", "")
        params = msg.get("params") or {}
        req_id = msg.get("id")

        if method == "initialize":
            self._emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {"loadSession": True},
                        "agentInfo": {"name": "Fake ACP Server", "version": "1.0.0"},
                    },
                }
            )
            return

        if method == "session/new":
            self._session_counter += 1
            sid = f"fake-sess-{self._session_counter}"
            self._sessions[sid] = []
            self._emit({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid}})
            return

        if method == "session/load":
            sid = str(params.get("sessionId", ""))
            if sid in self._sessions:
                self._emit({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid}})
            else:
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32001, "message": f"Unknown session {sid}"},
                    }
                )
            return

        if method == "session/set_config_option":
            sid = str(params.get("sessionId", ""))
            cfg_id = str(params.get("configId", ""))
            val = str(params.get("value", ""))
            self._session_configs.setdefault(sid, {})[cfg_id] = val
            self._emit({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": []}})
            return

        if method == "session/cancel":
            sid = str(params.get("sessionId", ""))
            self._cancelled.add(sid)
            task = self._active_turns.get(sid)
            if task and not task.done():
                task.cancel()
            return

        if method == "session/prompt":
            sid = str(params.get("sessionId", ""))
            prompt_items = params.get("prompt") or []
            text = " ".join(str(p.get("text", "")) for p in prompt_items if isinstance(p, dict))
            task = asyncio.create_task(self._run_prompt(req_id, sid, text))
            self._active_turns[sid] = task
            return

    async def _run_prompt(self, req_id: Any, sid: str, text: str) -> None:
        self._cancelled.discard(sid)
        try:
            if text == "CONFIG_CHECK":
                cfgs = self._session_configs.get(sid) or {}
                pairs = ",".join(f"{k}={v}" for k, v in sorted(cfgs.items()))
                self._emit_chunk(sid, f"CONFIG={pairs}")
                self._emit_end(req_id, "end_turn")
                return

            if text == "ENV_CHECK":
                leaked = [
                    k for k in os.environ if k.startswith("SLACK_") or k.startswith("GMAIL_IMAP_")
                ]
                reply = f"LEAKED={','.join(sorted(leaked))}"
                self._emit_chunk(sid, reply)
                self._emit_end(req_id, "end_turn")
                return

            if text == "LARGE_FRAME":
                # > 100 KiB single JSON-RPC line to verify >=16 MiB stream limit.
                big = "A" * 120_000
                self._emit_chunk(sid, big)
                self._emit_end(req_id, "end_turn")
                return

            if text.startswith("SLOW:"):
                delay = float(text.split(":", 1)[1])
                self._emit_chunk(sid, "working...")
                await asyncio.sleep(delay)
                self._emit_chunk(sid, "done")
                self._emit_end(req_id, "end_turn")
                return

            if text == "PERM_SHELL":
                self._perm_counter += 1
                pid = str(self._perm_counter)  # String ID matching real T02 trace!
                fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
                self._pending_perms[pid] = fut
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": pid,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": sid,
                            "toolCall": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": f"call_{pid}",
                                "name": "run_command",
                                "args": {"CommandLine": "echo hello"},
                                "status": "pending",
                                "kind": "execute",
                                "title": "echo hello",
                            },
                            "options": [
                                {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                                {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                            ],
                        },
                    }
                )
                perm_resp = await fut
                outcome = (perm_resp.get("result") or {}).get("outcome") or {}
                choice = outcome.get("optionId", outcome.get("outcome"))
                self._emit_chunk(sid, f"PERM_RESULT={choice}")
                self._emit_end(req_id, "end_turn")
                return

            if "FORCE_EMPTY" in text:
                self._emit_end(req_id, "cancelled")
                return

            if "FORCE_HEARTBEAT_OK" in text:
                self._emit_chunk(sid, "HEARTBEAT_OK")
                self._emit_end(req_id, "end_turn")
                return

            if "FORCE_NO_ACTION" in text:
                self._emit_chunk(sid, "NO_ACTION")
                self._emit_end(req_id, "end_turn")
                return

            if "SESSION_ID_CHECK" in text:
                self._emit_chunk(sid, f"SESSION={sid}")
                self._emit_end(req_id, "end_turn")
                return

            if text == "CRASH_NOW":
                os._exit(1)

            if text == "HANG_FOREVER":
                await asyncio.sleep(60)
                self._emit_end(req_id, "end_turn")
                return

            # Default echo + streaming chunks + usage_update.
            self._sessions.setdefault(sid, []).append(text)
            self._emit(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "usage_update", "used": 1000, "size": 100000},
                    },
                }
            )
            self._emit_chunk(sid, "Echo: ")
            await asyncio.sleep(0.01)
            self._emit_chunk(sid, text)
            self._emit_end(req_id, "end_turn")
        except asyncio.CancelledError:
            self._emit_end(req_id, "cancelled")

    def _emit_chunk(self, sid: str, text: str) -> None:
        self._emit(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": text},
                    },
                },
            }
        )

    def _emit_end(self, req_id: Any, stop_reason: str) -> None:
        self._emit(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"stopReason": stop_reason, "usage": {"totalTokens": 42}},
            }
        )


async def main() -> None:
    server = FakeAcpServer()
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)

    while True:
        raw = await reader.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").strip()
        if line:
            await server.handle_line(line)


if __name__ == "__main__":
    asyncio.run(main())
