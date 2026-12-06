"""Minimal stdio MCP server exposing BrowserAuthBroker to `agy` (zero passwords exposed)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from agy_bot.browser_broker import BrowserAuthBroker, BrowserDriver, VisitStatus
from agy_bot.config import load_app_config
from agy_bot.secrets import KeychainSecretStore, SecretStore

_PROTOCOL_VERSION = "2024-11-05"

_TOOLS: list[dict[str, Any]] = [
    {
        "name": "browser_list_sites",
        "description": (
            "List configured browser sites, auth modes, Keychain credential status "
            "(never returns secrets), and persistent profile status."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "browser_site_status",
        "description": (
            "Check whether a configured site's persistent browser profile currently has an "
            "active signed-in session (does not trigger login)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"site_id": {"type": "string"}},
            "required": ["site_id"],
        },
    },
    {
        "name": "browser_open_site",
        "description": (
            "Open a configured site using its persistent local browser profile. Reuses saved "
            "cookies or performs origin-locked Keychain password login without exposing "
            "credentials. Never bypasses CAPTCHAs or SSO — returns handoff_required instead."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "site_id": {"type": "string"},
                "path": {"type": "string", "description": "Optional relative path on the site"},
            },
            "required": ["site_id"],
        },
    },
]


class BrowserMcpServer:
    """JSON-RPC 2.0 stdio MCP server wrapping BrowserAuthBroker."""

    def __init__(self, broker: BrowserAuthBroker) -> None:
        self.broker = broker

    async def handle_request(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = str(msg.get("method", ""))
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "antigravity-bot-browser", "version": "0.1.0"},
                },
            }

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _TOOLS}}

        if method == "tools/call":
            name = str(params.get("name", ""))
            args = params.get("arguments") or {}
            try:
                payload = await self._call_tool(name, args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                }

        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    async def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "browser_list_sites":
            return {"sites": self.broker.list_sites_status()}

        if name == "browser_site_status":
            res = await self.broker.check_session(str(args["site_id"]))
            return {
                "site_id": res.site_id,
                "status": res.status.value,
                "url": res.url,
                "title": res.title,
                "detail": res.detail,
            }

        if name == "browser_open_site":
            res = await self.broker.visit_site(
                str(args["site_id"]),
                path=str(args.get("path", "")),
                allow_handoff=False,
            )
            out: dict[str, Any] = {
                "site_id": res.site_id,
                "status": res.status.value,
                "url": res.url,
                "title": res.title,
                "authenticated_via": res.authenticated_via,
                "detail": res.detail,
            }
            if res.status == VisitStatus.OK:
                out["untrusted_page_text"] = res.text_excerpt
            return out

        raise ValueError(f"Unknown tool: {name}")


async def run_browser_mcp_stdio(
    base_dir: Path,
    *,
    secrets: SecretStore | None = None,
    driver: BrowserDriver | None = None,
) -> int:
    """Serve BrowserMcpServer over NDJSON stdin/stdout until EOF."""
    cfg = load_app_config(base_dir)
    broker = BrowserAuthBroker(
        config=cfg.bot.browser,
        secrets=secrets or KeychainSecretStore(),
        driver=driver,
    )
    server = BrowserMcpServer(broker)

    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=4 * 1024 * 1024)
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)

    try:
        while True:
            raw = await reader.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            msg = json.loads(line)
            resp = await server.handle_request(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
                sys.stdout.flush()
    finally:
        await broker.close_all()
    return 0
