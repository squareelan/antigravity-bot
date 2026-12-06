"""Tests for local Playwright persistent browser, Keychain auth broker, Slack handoff & MCP."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from aiohttp import web

from agy_bot.browser_broker import (
    BrowserAuthBroker,
    HumanGateKind,
    PlaywrightBrowserDriver,
    VisitStatus,
    detect_human_gate,
)
from agy_bot.browser_mcp import BrowserMcpServer
from agy_bot.cli import build_parser, handle_sites_command
from agy_bot.config import BrowserConfig, BrowserSiteConfig, load_app_config
from agy_bot.db import Database
from agy_bot.runtime import BotRuntime
from agy_bot.secrets import InMemorySecretStore, SecretKey, SiteCredentials
from agy_bot.slack_handoff import (
    ACTION_HANDOFF_CANCEL,
    ACTION_HANDOFF_OPEN,
    ACTION_HANDOFF_RESUME,
)

FAKE_ACP_SCRIPT = Path(__file__).resolve().parent / "fakes" / "fake_acp.py"


class _FakePage:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state
        self.url: str = ""
        self.filled: list[tuple[str, str]] = []
        self.clicked: list[str] = []

    async def goto(self, url: str, *, timeout_ms: int = 30000) -> None:
        # Simulate redirect if configured for this URL.
        redirects: dict[str, str] = self._state.get("redirects", {})
        self.url = redirects.get(url, url)

    async def title(self) -> str:
        return str(self._state.get("title", "Portal"))

    async def content(self) -> str:
        return str(self._state.get("html", "<html><body>hello</body></html>"))

    async def inner_text(self, selector: str = "body") -> str:
        return str(self._state.get("body_text", "Dashboard content: Invoice #42"))

    async def has_selector(self, selector: str) -> bool:
        if selector == "#dashboard":
            return bool(self._state.get("logged_in", False))
        if "password" in selector:
            return not bool(self._state.get("logged_in", False)) and not bool(
                self._state.get("hide_password_form", False)
            )
        return False

    async def fill(self, selector: str, value: str) -> None:
        self.filled.append((selector, value))

    async def click(self, selector: str) -> None:
        self.clicked.append(selector)
        if self._state.get("login_succeeds", True):
            self._state["logged_in"] = True
            self.url = self._state.get("post_login_url", "https://app.example.com/dashboard")
        elif self._state.get("post_login_html"):
            self._state["html"] = self._state["post_login_html"]

    async def wait_for_timeout(self, ms: int) -> None:
        return None

    async def screenshot(self, path: Path) -> None:
        path.write_bytes(b"png")


class _FakeHandle:
    def __init__(self, page: _FakePage, *, headless: bool) -> None:
        self.page = page
        self.headless = headless
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class _FakeDriver:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.opens: list[tuple[Path, bool]] = []
        self.handles: list[_FakeHandle] = []

    async def open_persistent(
        self,
        profile_dir: Path,
        *,
        headless: bool,
        timeout_ms: int,
    ) -> _FakeHandle:
        profile_dir.mkdir(parents=True, exist_ok=True)
        self.opens.append((profile_dir, headless))
        h = _FakeHandle(_FakePage(self.state), headless=headless)
        self.handles.append(h)
        return h


def test_site_credentials_redacts_password_in_repr() -> None:
    creds = SiteCredentials(username="user@example.com", password="super-secret-password")
    assert "super-secret-password" not in repr(creds)
    assert "[REDACTED]" in repr(creds)


def test_detect_human_gate_catches_captcha_google_sso_and_mfa() -> None:
    m1 = detect_human_gate(
        url="https://app.example.com/login",
        title="Just a moment...",
        html='<div class="cf-turnstile"></div>',
    )
    assert m1 is not None and m1.kind == HumanGateKind.CAPTCHA

    m2 = detect_human_gate(
        url="https://accounts.google.com/v3/signin/identifier",
        title="Sign in - Google Accounts",
        html="<html></html>",
    )
    assert m2 is not None and m2.kind == HumanGateKind.SSO_REDIRECT

    m3 = detect_human_gate(
        url="https://app.example.com/mfa",
        title="Verify",
        html="<p>Enter the verification code from your authenticator app.</p>",
    )
    assert m3 is not None and m3.kind == HumanGateKind.MFA_PROMPT

    assert (
        detect_human_gate(
            url="https://app.example.com/dashboard",
            title="Dashboard",
            html="<h1>Welcome back</h1>",
        )
        is None
    )


async def test_origin_lock_refuses_keychain_fill_on_cross_origin_redirect(tmp_path: Path) -> None:
    site = BrowserSiteConfig(
        base_url="https://app.example.com/dashboard",
        login_url="https://app.example.com/login",
        logged_in_selector="#dashboard",
    )
    cfg = BrowserConfig(enabled=True, profiles_dir=tmp_path / "profiles", sites={"portal": site})
    store = InMemorySecretStore()
    store.set_site_credentials("portal", "me@example.com", "top-secret-pw")

    state = {
        "logged_in": False,
        "redirects": {
            "https://app.example.com/dashboard": "https://evil-phish.example.net/login",
            "https://app.example.com/login": "https://evil-phish.example.net/login",
        },
    }
    driver = _FakeDriver(state)
    broker = BrowserAuthBroker(config=cfg, secrets=store, driver=driver)

    res = await broker.visit_site("portal", allow_handoff=False)
    assert res.status == VisitStatus.ORIGIN_MISMATCH
    # Confirm password was NEVER typed into any input!
    assert all(len(h.page.filled) == 0 for h in driver.handles)


async def test_keychain_password_login_and_mcp_server_never_leak_secret(tmp_path: Path) -> None:
    site = BrowserSiteConfig(
        base_url="https://app.example.com/dashboard",
        login_url="https://app.example.com/login",
        logged_in_selector="#dashboard",
    )
    cfg = BrowserConfig(enabled=True, profiles_dir=tmp_path / "profiles", sites={"portal": site})
    store = InMemorySecretStore()
    store.set_site_credentials("portal", "me@example.com", "top-secret-pw")

    state = {"logged_in": False, "body_text": "Invoices due: $120"}
    driver = _FakeDriver(state)
    broker = BrowserAuthBroker(config=cfg, secrets=store, driver=driver)

    # First visit logs in via Keychain password.
    res1 = await broker.visit_site("portal", allow_handoff=False)
    assert res1.status == VisitStatus.OK
    assert res1.authenticated_via == "keychain_password"
    assert "Invoices due" in res1.text_excerpt
    assert "top-secret-pw" not in res1.text_excerpt

    # Second visit reuses persistent session without filling password again.
    res2 = await broker.visit_site("portal", allow_handoff=False)
    assert res2.status == VisitStatus.OK
    assert res2.authenticated_via == "session"
    assert len(driver.handles[-1].page.filled) == 0

    # MCP server returns structured result and never exposes password.
    mcp = BrowserMcpServer(broker)
    init_resp = await mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init_resp is not None and "protocolVersion" in init_resp["result"]

    call_resp = await mcp.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "browser_open_site", "arguments": {"site_id": "portal"}},
        }
    )
    assert call_resp is not None
    raw_json = json.dumps(call_resp)
    assert "Invoices due" in raw_json
    assert "top-secret-pw" not in raw_json


async def test_slack_handoff_open_headed_resume_and_browse_question(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        'slack:\n  enabled: true\n  allowed_user_ids: ["U_IAN"]\n'
        "browser:\n  enabled: true\n  handoff_timeout_seconds: 30\n  sites:\n"
        "    google_app:\n"
        '      base_url: "https://app.example.com/dashboard"\n'
        '      login_url: "https://app.example.com/login"\n'
        "      auth_mode: manual_sso\n"
        '      logged_in_selector: "#dashboard"\n',
        encoding="utf-8",
    )
    cfg = load_app_config(tmp_path, require_slack_allowlist=True)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()

    state: dict[str, Any] = {
        "logged_in": False,
        "body_text": "Account summary: 2 active projects",
    }
    driver = _FakeDriver(state)

    client = AsyncMock()
    handoff_posted = asyncio.Event()
    captured_handoff_id = [""]

    async def fake_post(**kwargs: Any) -> dict[str, Any]:
        blocks = kwargs.get("blocks") or []
        if len(blocks) == 2 and blocks[1].get("type") == "actions":
            elems = blocks[1].get("elements") or []
            if elems and elems[0].get("action_id") == ACTION_HANDOFF_OPEN:
                captured_handoff_id[0] = elems[0]["value"]
                handoff_posted.set()
        return {"ok": True, "ts": "700.1"}

    client.chat_postMessage.side_effect = fake_post
    client.chat_update.return_value = {"ok": True}
    client.conversations_open.return_value = {"ok": True, "channel": {"id": "D_OWNER"}}

    store = InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-fake",
            SecretKey.SLACK_APP_TOKEN: "xapp-fake",
        }
    )
    runtime = BotRuntime.build(
        config=cfg,
        secrets=store,
        db=db,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        slack_app=SimpleNamespace(client=client),
        browser_driver=driver,
    )
    assert runtime.handoff is not None

    try:
        # Start !browse in background so we can interact with the Slack handoff card.
        browse_task = asyncio.create_task(
            runtime.core.handle_message(
                context_key="dm:D_OWNER",
                text="!browse google_app -- how many projects?",
            )
        )
        await asyncio.wait_for(handoff_posted.wait(), timeout=3.0)
        hid = captured_handoff_id[0]
        assert hid

        # Non-owner click rejected.
        rejected = await runtime.handoff.handle_action(
            {
                "user": {"id": "U_STRANGER"},
                "actions": [{"action_id": ACTION_HANDOFF_OPEN, "value": hid}],
            },
            client,
        )
        assert rejected is False

        # Owner clicks "Open browser to sign in" -> opens visible (headless=False) window.
        opened = await runtime.handoff.handle_action(
            {
                "user": {"id": "U_IAN"},
                "actions": [{"action_id": ACTION_HANDOFF_OPEN, "value": hid}],
            },
            client,
        )
        assert opened is True
        assert any(headless is False for _, headless in driver.opens)

        # Simulate owner finishing manual Google sign-in in the headed window, then clicking Resume.
        state["logged_in"] = True
        resumed = await runtime.handoff.handle_action(
            {
                "user": {"id": "U_IAN"},
                "actions": [{"action_id": ACTION_HANDOFF_RESUME, "value": hid}],
            },
            client,
        )
        assert resumed is True

        resp = await asyncio.wait_for(browse_task, timeout=5.0)
        assert "2 active projects" in resp.text

        # Cancel path works cleanly too.
        state["logged_in"] = False
        handoff_posted.clear()
        cancel_task = asyncio.create_task(
            runtime.core.handle_message(context_key="dm:D_OWNER", text="!browse google_app")
        )
        await asyncio.wait_for(handoff_posted.wait(), timeout=3.0)
        await runtime.handoff.handle_action(
            {
                "user": {"id": "U_IAN"},
                "actions": [
                    {"action_id": ACTION_HANDOFF_CANCEL, "value": captured_handoff_id[0]}
                ],
            },
            client,
        )
        cancel_resp = await asyncio.wait_for(cancel_task, timeout=3.0)
        assert "cancelled" in cancel_resp.text.lower()
    finally:
        await runtime.stop()


def test_cli_sites_set_list_delete_creds_never_echoes_password(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        "browser:\n  enabled: true\n  sites:\n    portal:\n"
        '      base_url: "https://app.example.com"\n'
        '      login_url: "https://app.example.com/login"\n',
        encoding="utf-8",
    )
    store = InMemorySecretStore()
    parser = build_parser()
    out: list[str] = []

    args_set = parser.parse_args(["--dir", str(tmp_path), "sites", "set-creds", "portal"])
    rc = handle_sites_command(
        args_set,
        base_dir=tmp_path,
        store=store,
        prompt_input=lambda _: "alice@example.com",
        prompt_secret=lambda _: "my-secret-pw-999",
        out=out.append,
    )
    assert rc == 0
    assert "my-secret-pw-999" not in "\n".join(out)

    out_list: list[str] = []
    args_list = parser.parse_args(["--dir", str(tmp_path), "sites", "list"])
    assert handle_sites_command(args_list, base_dir=tmp_path, store=store, out=out_list.append) == 0
    assert any("portal" in line and "creds=SET" in line for line in out_list)

    out_del: list[str] = []
    args_del = parser.parse_args(["--dir", str(tmp_path), "sites", "delete-creds", "portal"])
    assert handle_sites_command(args_del, base_dir=tmp_path, store=store, out=out_del.append) == 0
    assert store.has_site_credentials("portal") is False


async def test_live_playwright_persistent_login_cookie_reuse_and_captcha_stop(
    tmp_path: Path,
) -> None:
    """Real Chromium smoke test against a local aiohttp test server (zero internet dependency)."""
    login_posts = [0]

    async def handle_login_get(request: web.Request) -> web.Response:
        return web.Response(
            content_type="text/html",
            text=(
                "<html><head><title>Sign in</title></head><body>"
                '<form method="POST" action="/login">'
                '<input name="username" type="email" />'
                '<input name="password" type="password" />'
                '<button type="submit">Sign in</button>'
                "</form></body></html>"
            ),
        )

    async def handle_login_post(request: web.Request) -> web.Response:
        login_posts[0] += 1
        data = await request.post()
        if data.get("username") == "ian@example.com" and data.get("password") == "pw-live-test":
            resp = web.HTTPFound("/dashboard")
            # Persistent cookie (Max-Age=3600) so Chromium saves it to disk across browser restarts!
            resp.set_cookie("session_tok", "valid-123", max_age=3600, httponly=True)
            raise resp
        return web.Response(status=401, text="Invalid credentials")

    async def handle_dashboard(request: web.Request) -> web.Response:
        if request.cookies.get("session_tok") != "valid-123":
            raise web.HTTPFound("/login")
        return web.Response(
            content_type="text/html",
            text=(
                "<html><head><title>Live Dashboard</title></head>"
                '<body><div id="dashboard">Welcome Ian — balance $500</div></body></html>'
            ),
        )

    async def handle_captcha(request: web.Request) -> web.Response:
        return web.Response(
            content_type="text/html",
            text=(
                "<html><head><title>Just a moment...</title></head>"
                '<body><div class="cf-turnstile">Verify you are human</div></body></html>'
            ),
        )

    app = web.Application()
    app.router.add_get("/login", handle_login_get)
    app.router.add_post("/login", handle_login_post)
    app.router.add_get("/dashboard", handle_dashboard)
    app.router.add_get("/captcha", handle_captcha)

    runner = web.AppRunner(app)
    await runner.setup()
    site_srv = web.TCPSite(runner, "127.0.0.1", 0)
    await site_srv.start()
    port = site_srv._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    base = f"http://127.0.0.1:{port}"

    try:
        browser_cfg = BrowserConfig(
            enabled=True,
            profiles_dir=tmp_path / "profiles",
            headless=True,
            sites={
                "localapp": BrowserSiteConfig(
                    base_url=f"{base}/dashboard",
                    login_url=f"{base}/login",
                    logged_in_selector="#dashboard",
                    post_login_wait_ms=500,
                )
            },
        )
        store = InMemorySecretStore()
        store.set_site_credentials("localapp", "ian@example.com", "pw-live-test")

        broker = BrowserAuthBroker(
            config=browser_cfg,
            secrets=store,
            driver=PlaywrightBrowserDriver(),
        )

        # 1. First visit: real headless Chromium fills Keychain creds & lands on /dashboard.
        r1 = await broker.visit_site("localapp", allow_handoff=False)
        assert r1.status == VisitStatus.OK
        assert r1.authenticated_via == "keychain_password"
        assert "Welcome Ian — balance $500" in r1.text_excerpt
        assert login_posts[0] == 1

        # 2. Second visit: fresh Chromium launch reuses persisted HttpOnly cookie (0 logins!).
        r2 = await broker.visit_site("localapp", allow_handoff=False)
        assert r2.status == VisitStatus.OK
        assert r2.authenticated_via == "session"
        assert "Welcome Ian — balance $500" in r2.text_excerpt
        assert login_posts[0] == 1

        # 3. Visiting a CAPTCHA-gated route immediately stops and requests handoff (zero bypass).
        r3 = await broker.visit_site("localapp", path="/captcha", allow_handoff=False)
        assert r3.status == VisitStatus.HANDOFF_REQUIRED
        assert "Cloudflare challenge" in r3.detail
    finally:
        await runner.cleanup()


def test_cli_sites_add_and_remove_one_step_wizard(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        'slack:\n  enabled: true\n  allowed_user_ids: ["U_IAN"]\n',
        encoding="utf-8",
    )
    store = InMemorySecretStore()
    parser = build_parser()

    # Interactive wizard: bare hostname -> auto-slug "billing-acme" -> password in Keychain!
    answers = iter(
        ["billing.acme.com/dashboard", "", "billing.acme.com/login", "1", "ian@acme.com"]
    )
    out: list[str] = []
    args_add = parser.parse_args(["--dir", str(tmp_path), "sites", "add"])
    rc = handle_sites_command(
        args_add,
        base_dir=tmp_path,
        store=store,
        prompt_input=lambda _: next(answers),
        prompt_secret=lambda _: "super-secret-acme",
        out=out.append,
    )
    assert rc == 0
    assert "super-secret-acme" not in "\n".join(out)

    # Reload config.yaml to verify site persisted cleanly AND existing slack allowlist preserved.
    reloaded = load_app_config(tmp_path, require_slack_allowlist=True)
    assert reloaded.bot.browser.enabled is True
    assert "billing-acme" in reloaded.bot.browser.sites
    site = reloaded.bot.browser.sites["billing-acme"]
    assert site.base_url == "https://billing.acme.com/dashboard"
    assert site.login_url == "https://billing.acme.com/login"
    assert site.auth_mode == "password"
    assert store.get_site_credentials("billing-acme") == SiteCredentials(
        username="ian@acme.com", password="super-secret-acme"
    )

    # Create a dummy profile dir, then remove with --purge-profile.
    prof_dir = reloaded.bot.browser.profiles_dir / "billing-acme"
    prof_dir.mkdir(parents=True, exist_ok=True)
    (prof_dir / "Cookies").write_text("dummy", encoding="utf-8")

    out_rm: list[str] = []
    args_rm = parser.parse_args(
        ["--dir", str(tmp_path), "sites", "remove", "billing-acme", "--purge-profile"]
    )
    assert handle_sites_command(args_rm, base_dir=tmp_path, store=store, out=out_rm.append) == 0
    assert not prof_dir.exists()
    assert store.has_site_credentials("billing-acme") is False
    assert "billing-acme" not in load_app_config(tmp_path).bot.browser.sites


async def test_slack_app_home_add_site_modal_persists_and_updates_live_broker(
    tmp_path: Path,
) -> None:
    (tmp_path / "config.yaml").write_text(
        'slack:\n  enabled: true\n  allowed_user_ids: ["U_IAN"]\n',
        encoding="utf-8",
    )
    cfg = load_app_config(tmp_path, require_slack_allowlist=True)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()

    client = AsyncMock()
    client.views_publish.return_value = {"ok": True}
    client.chat_postMessage.return_value = {"ok": True, "ts": "1.1"}
    client.conversations_open.return_value = {"ok": True, "channel": {"id": "D_OWNER"}}

    store = InMemorySecretStore(
        {
            SecretKey.SLACK_BOT_TOKEN: "xoxb-fake",
            SecretKey.SLACK_APP_TOKEN: "xapp-fake",
        }
    )
    runtime = BotRuntime.build(
        config=cfg,
        secrets=store,
        db=db,
        command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        slack_app=SimpleNamespace(client=client),
    )
    assert runtime.home is not None
    assert runtime.browser is not None

    try:
        ok = await runtime.home.handle_add_site_submission(
            {
                "user": {"id": "U_IAN"},
                "view": {
                    "state": {
                        "values": {
                            "url_block": {"url_input": {"value": "portal.example.org"}},
                            "id_block": {"id_input": {"value": ""}},
                            "login_url_block": {"login_url_input": {"value": ""}},
                            "mode_block": {
                                "mode_input": {"selected_option": {"value": "password"}}
                            },
                        }
                    }
                },
            },
            client,
        )
        assert ok is True
        # Live broker updated immediately without restart + saved to config.yaml!
        assert "portal-example" in runtime.browser.config.sites
        assert "portal-example" in load_app_config(tmp_path).bot.browser.sites
        # Owner notified with terminal set-creds command (never collecting password in Slack).
        notified = client.chat_postMessage.call_args.kwargs["text"]
        assert "sites set-creds portal-example" in notified
    finally:
        await runtime.stop()
