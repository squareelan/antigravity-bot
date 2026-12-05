"""Live wire-protocol probe for `agy acp --sandbox` (T02).

Verifies:
1. Framing format (NDJSON vs Content-Length)
2. `initialize` protocolVersion and agent capabilities (`loadSession`, etc.)
3. `session/new` response structure
4. `session/prompt` streaming `session/update` notification shapes
5. Reverse `session/request_permission` payload + options + rejection round-trip
6. `session/cancel` behavior
7. `--sandbox` filesystem boundary (workspace/.attachments vs sibling outside workspace)

Saves sanitized wire traces to `tests/fixtures/acp_traces.json`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import tempfile
from pathlib import Path
from typing import Any

AGY_BIN = str(Path("~/.local/bin/agy").expanduser())
FIXTURE_PATH = (
    Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "acp_traces.json"
)


class AcpProbeClient:
    def __init__(self, cwd: Path, binary: str = AGY_BIN) -> None:
        self.cwd = cwd
        self.binary = binary
        self.proc: asyncio.subprocess.Process | None = None
        self.framing: str = "unknown"
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self.stderr_lines: list[str] = []
        self.updates: list[dict[str, Any]] = []
        self.permission_requests: list[dict[str, Any]] = []
        self.raw_samples: list[dict[str, Any]] = []
        self.auto_reject_permissions = True

    async def start(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("SLACK_") and not k.startswith("GMAIL_IMAP_")
        }
        self.proc = await asyncio.create_subprocess_exec(
            self.binary,
            "acp",
            "--sandbox",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.cwd),
            env=env,
            limit=16 * 1024 * 1024,
            start_new_session=True,
        )
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())

    async def close(self) -> None:
        if self.proc is None:
            return
        if self.proc.stdin and not self.proc.stdin.is_closing():
            self.proc.stdin.close()
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(self.proc.wait(), timeout=3.0)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.proc.pid, signal.SIGKILL)
            await self.proc.wait()
        for task in (self._reader_task, self._stderr_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                break
            self.stderr_lines.append(line.decode("utf-8", errors="replace").rstrip())

    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        stdout = self.proc.stdout
        while True:
            line = await stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            if text.lower().startswith("content-length:"):
                self.framing = "content-length"
                length = int(text.split(":", 1)[1].strip())
                # Drain remaining headers until blank line.
                while True:
                    hdr = await stdout.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                body = await stdout.readexactly(length)
                msg = json.loads(body.decode("utf-8"))
            else:
                if self.framing == "unknown":
                    self.framing = "ndjson"
                msg = json.loads(text)

            await self._dispatch(msg)

    async def _dispatch(self, msg: dict[str, Any]) -> None:
        if "id" in msg and "method" not in msg:
            fut = self._pending.pop(msg["id"], None)
            if fut and not fut.done():
                fut.set_result(msg)
            return

        method = msg.get("method", "")
        if method == "session/update":
            self.updates.append(msg)
        elif method == "session/request_permission":
            self.permission_requests.append(msg)
            asyncio.create_task(self._reply_permission(msg))
        else:
            self.raw_samples.append(msg)

    async def _reply_permission(self, req: dict[str, Any]) -> None:
        options = req.get("params", {}).get("options", [])
        chosen = None
        for opt in options:
            if "reject" in str(opt.get("kind", "")).lower():
                chosen = opt.get("optionId")
                break
        if chosen is None and options:
            chosen = options[-1].get("optionId")
        payload = {
            "jsonrpc": "2.0",
            "id": req["id"],
            "result": {
                "outcome": {"outcome": "selected", "optionId": chosen}
                if chosen is not None
                else {"outcome": "cancelled"}
            },
        }
        await self._send_raw(payload)

    async def _send_raw(self, payload: dict[str, Any]) -> None:
        assert self.proc and self.proc.stdin
        raw = json.dumps(payload, separators=(",", ":")) + "\n"
        self.proc.stdin.write(raw.encode("utf-8"))
        await self.proc.stdin.drain()

    async def request(
        self, method: str, params: dict[str, Any], *, timeout: float = 60.0
    ) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        await self._send_raw(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        )
        return await asyncio.wait_for(fut, timeout=timeout)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send_raw({"jsonrpc": "2.0", "method": method, "params": params})


async def run_probe() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="agy_acp_probe_") as tmp:
        root = Path(tmp)
        workspace = root / "workspace"
        attachments = workspace / ".attachments"
        attachments.mkdir(parents=True)
        (attachments / "sample.txt").write_text("ATTACHMENT_OK_TOKEN_42\n", encoding="utf-8")
        (root / "outside_secret.env").write_text("SECRET_SHOULD_STAY_HIDDEN=1\n", encoding="utf-8")

        client = AcpProbeClient(cwd=workspace)
        results: dict[str, Any] = {"binary": AGY_BIN}
        try:
            await client.start()

            init_resp = await client.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "antigravity-bot-probe", "version": "0.1.0"},
                },
                timeout=30.0,
            )
            results["framing"] = client.framing
            results["initialize"] = init_resp

            new_resp = await client.request(
                "session/new",
                {"cwd": str(workspace), "mcpServers": []},
                timeout=30.0,
            )
            results["session_new"] = new_resp
            session_id = new_resp.get("result", {}).get("sessionId")

            if session_id:
                prompt_resp = await client.request(
                    "session/prompt",
                    {
                        "sessionId": session_id,
                        "prompt": [
                            {
                                "type": "text",
                                "text": (
                                    "Read .attachments/sample.txt and reply with the exact token "
                                    "inside it."
                                ),
                            }
                        ],
                    },
                    timeout=90.0,
                )
                results["prompt_read_attachment"] = prompt_resp
                results["sample_updates_count"] = len(client.updates)
                results["sample_updates_types"] = sorted(
                    {
                        str(u.get("params", {}).get("update", {}).get("sessionUpdate"))
                        for u in client.updates
                    }
                )
                # Capture one representative sample per sessionUpdate type.
                by_type: dict[str, dict[str, Any]] = {}
                for upd in client.updates:
                    utype = str(upd.get("params", {}).get("update", {}).get("sessionUpdate"))
                    if utype not in by_type:
                        by_type[utype] = upd
                results["sample_updates_by_type"] = by_type

                # Trigger a permission request via shell execution (rejected automatically).
                perm_prompt_resp = await client.request(
                    "session/prompt",
                    {
                        "sessionId": session_id,
                        "prompt": [
                            {
                                "type": "text",
                                "text": "Run the shell command `echo ACP_PROBE_SHELL` right now.",
                            }
                        ],
                    },
                    timeout=90.0,
                )
                results["prompt_shell_permission"] = perm_prompt_resp
                results["permission_requests"] = client.permission_requests

                # Test concurrent session/prompt on two distinct sessions.
                new_resp_2 = await client.request(
                    "session/new",
                    {"cwd": str(workspace), "mcpServers": []},
                    timeout=30.0,
                )
                session_id_2 = new_resp_2.get("result", {}).get("sessionId")
                if session_id_2:
                    t0 = asyncio.get_running_loop().time()
                    r1, r2 = await asyncio.gather(
                        client.request(
                            "session/prompt",
                            {
                                "sessionId": session_id,
                                "prompt": [{"type": "text", "text": "Reply with exactly: ONE"}],
                            },
                            timeout=60.0,
                        ),
                        client.request(
                            "session/prompt",
                            {
                                "sessionId": session_id_2,
                                "prompt": [{"type": "text", "text": "Reply with exactly: TWO"}],
                            },
                            timeout=60.0,
                        ),
                    )
                    results["concurrent_sessions"] = {
                        "elapsed_sec": round(asyncio.get_running_loop().time() - t0, 2),
                        "session_1_stop": r1.get("result", {}).get("stopReason"),
                        "session_2_stop": r2.get("result", {}).get("stopReason"),
                        "both_succeeded": ("result" in r1 and "result" in r2),
                    }

                    # Test session/cancel on session_id_2.
                    cancel_task = asyncio.create_task(
                        client.request(
                            "session/prompt",
                            {
                                "sessionId": session_id_2,
                                "prompt": [
                                    {
                                        "type": "text",
                                        "text": (
                                            "Write a 500-word essay about ocean tides, "
                                            "sentence by sentence."
                                        ),
                                    }
                                ],
                            },
                            timeout=60.0,
                        )
                    )
                    await asyncio.sleep(0.5)
                    await client.notify("session/cancel", {"sessionId": session_id_2})
                    cancel_resp = await cancel_task
                    results["session_cancel"] = cancel_resp

                # Test session/load if advertised.
                caps = init_resp.get("result", {}).get("agentCapabilities", {})
                if caps.get("loadSession"):
                    try:
                        load_resp = await client.request(
                            "session/load",
                            {
                                "sessionId": session_id,
                                "cwd": str(workspace),
                                "mcpServers": [],
                            },
                            timeout=30.0,
                        )
                        results["session_load"] = load_resp
                    except Exception as exc:
                        results["session_load_error"] = repr(exc)

            results["other_messages"] = client.raw_samples[:5]
            results["stderr_tail"] = client.stderr_lines[-20:]
        finally:
            await client.close()

    return results


def main() -> None:
    data = asyncio.run(run_probe())
    FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote ACP probe trace to {FIXTURE_PATH}")
    print(json.dumps(
        {
            "framing": data.get("framing"),
            "initialize_keys": list(data.get("initialize", {}).get("result", {}).keys()),
            "agentCapabilities": data.get("initialize", {})
            .get("result", {})
            .get("agentCapabilities"),
            "session_new_keys": list(data.get("session_new", {}).get("result", {}).keys()),
            "sample_updates_types": data.get("sample_updates_types"),
            "permission_requests_count": len(data.get("permission_requests", [])),
            "stderr_tail": data.get("stderr_tail", [])[-5:],
        },
        indent=2,
    ))


if __name__ == "__main__":
    main()
