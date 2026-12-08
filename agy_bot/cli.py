"""CLI entrypoint for Antigravity Bot (`init`, `secrets`, `chat`, `run`)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import logging
import shutil
import signal
import sys
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path

from agy_bot.assistant import AssistantService
from agy_bot.browser_broker import (
    BrowserAuthBroker,
    BrowserDriver,
    HandoffDecision,
    HandoffRequest,
    VisitStatus,
)
from agy_bot.browser_mcp import run_browser_mcp_stdio
from agy_bot.config import (
    BrowserSiteConfig,
    load_app_config,
    normalize_site_url,
    remove_browser_site,
    suggest_site_id,
    upsert_browser_site,
)
from agy_bot.core import BotCore
from agy_bot.db import Database
from agy_bot.engine import AcpUpdate, AgyAcpEngine
from agy_bot.events import BotEvent, EventBus, EventKind, EventPriority
from agy_bot.launchd import LaunchdManager
from agy_bot.lock import InstanceLockError, SingleInstanceLock
from agy_bot.logging_setup import setup_logging
from agy_bot.memory import MemoryStore, atomic_write_text
from agy_bot.permissions import PermissionDecision, PermissionGate, PermissionRequest
from agy_bot.runtime import BotRuntime
from agy_bot.secrets import KeychainSecretStore, SecretKey, SecretStore

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _default_config_files() -> dict[str, str]:
    files: dict[str, str] = {}
    for name in ("config.yaml", "schedules.yaml", "events.yaml"):
        src = _REPO_ROOT / name
        if src.exists():
            files[name] = src.read_text(encoding="utf-8")
    return files


async def run_init(base_dir: Path) -> list[Path]:
    """Safely scaffold missing config and workspace Markdown files without overwriting."""
    root = base_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []

    for name, content in _default_config_files().items():
        target = root / name
        if not target.exists():
            atomic_write_text(target, content)
            created.append(target)

    cfg = load_app_config(root)
    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()
    memory = MemoryStore(cfg.bot.workspace_dir, db, cfg.bot.memory)
    created.extend(memory.init_workspace())
    await memory.sync_index()
    return created


def handle_secrets_command(
    args: argparse.Namespace,
    *,
    store: SecretStore | None = None,
    prompt_secret: Callable[[str], str] = getpass.getpass,
    out: Callable[[str], None] = print,
) -> int:
    """Manage macOS Keychain secrets without ever echoing secret values."""
    secret_store = store or KeychainSecretStore()
    action = args.secrets_action

    if action == "status":
        status = secret_store.status()
        for key, is_set in status.items():
            out(f"{key.value}: {'SET' if is_set else 'MISSING'}")
        return 0

    key = SecretKey(args.key)
    if action == "set":
        val = prompt_secret(f"Enter value for {key.value} (input hidden): ").strip()
        if not val:
            out("Aborted: secret value cannot be empty.")
            return 1
        secret_store.set(key, val)
        out(f"Stored {key.value} securely in macOS Keychain.")
        return 0

    if action == "delete":
        removed = secret_store.delete(key)
        out(
            f"Deleted {key.value} from macOS Keychain."
            if removed
            else f"{key.value} was not set."
        )
        return 0

    return 1


def handle_service_command(
    args: argparse.Namespace,
    *,
    base_dir: Path,
    manager: LaunchdManager | None = None,
    out: Callable[[str], None] = print,
) -> int:
    """Manage the macOS launchd LaunchAgent (`install`, `uninstall`, `status`, `logs`)."""
    cfg = load_app_config(base_dir)
    mgr = manager or LaunchdManager(
        base_dir=cfg.base_dir,
        logs_dir=cfg.bot.data_dir / "logs",
    )
    action = args.service_action

    if action == "install":
        ok, msg = mgr.install()
        out(msg)
        return 0 if ok else 1

    if action == "uninstall":
        ok, msg = mgr.uninstall()
        out(msg)
        return 0 if ok else 1

    if action == "status":
        st = mgr.status()
        out(f"Service: {mgr.label}")
        out(f"Installed: {'yes' if st.installed else 'no'} ({st.plist_path})")
        out(f"Loaded: {'yes' if st.loaded else 'no'} (state={st.state}, pid={st.pid or 'none'})")
        out(f"Logs dir: {st.logs_dir}")
        return 0

    if action == "logs":
        if getattr(args, "follow", False):
            mgr.follow_logs(lines=args.lines, stderr=args.stderr, out=out)
            return 0
        out(mgr.read_logs(lines=args.lines, stderr=args.stderr))
        return 0

    return 1


def handle_sites_command(
    args: argparse.Namespace,
    *,
    base_dir: Path,
    store: SecretStore | None = None,
    driver: BrowserDriver | None = None,
    prompt_input: Callable[[str], str] = input,
    prompt_secret: Callable[[str], str] = getpass.getpass,
    out: Callable[[str], None] = print,
) -> int:
    """Manage local Playwright browser sites, Keychain credentials, and persistent sessions."""
    cfg = load_app_config(base_dir)
    secret_store = store or KeychainSecretStore()
    broker = BrowserAuthBroker(config=cfg.bot.browser, secrets=secret_store, driver=driver)
    action = args.sites_action

    if action == "list":
        rows = broker.list_sites_status()
        if not rows:
            out("No browser sites configured yet. Run `agy-bot sites add` to add one.")
            return 0
        for r in rows:
            creds = "SET" if r["credentials_set"] else "MISSING"
            prof = "ready" if r["profile_exists"] else "new"
            out(
                f"{r['site_id']}: mode={r['auth_mode']} creds={creds} "
                f"profile={prof} url={r['base_url']}"
            )
        return 0

    if action == "add":
        raw_url = (getattr(args, "url", "") or "").strip()
        if not raw_url:
            raw_url = prompt_input("Site URL (e.g. https://app.example.com): ").strip()
        try:
            base_url = normalize_site_url(raw_url)
        except ValueError as exc:
            out(f"Aborted: {exc}")
            return 1

        suggested = suggest_site_id(base_url)
        raw_id = (getattr(args, "site_id", "") or "").strip()
        if not raw_id:
            entered = prompt_input(f"Short site name [{suggested}]: ").strip()
            raw_id = entered or suggested

        raw_login = (getattr(args, "login_url", "") or "").strip()
        if not raw_login and not getattr(args, "url", ""):
            raw_login = prompt_input(f"Login URL [{base_url}]: ").strip()
        try:
            login_url = normalize_site_url(raw_login) if raw_login else base_url
        except ValueError as exc:
            out(f"Aborted: {exc}")
            return 1

        mode = (getattr(args, "mode", "") or "").strip()
        if not mode:
            choice = prompt_input(
                "Sign-in method — [1] Password (Keychain auto-login) / "
                "[2] Google or SSO (manual once) [1]: "
            ).strip()
            mode = "manual_sso" if choice in ("2", "sso", "manual_sso", "google") else "password"

        logged_in_prefix = (getattr(args, "logged_in_url", "") or "").strip()
        try:
            site_cfg = BrowserSiteConfig(
                base_url=base_url,
                login_url=login_url,
                auth_mode=mode,  # type: ignore[arg-type]
                logged_in_url_prefix=logged_in_prefix,
            )
            saved_id, _ = upsert_browser_site(base_dir, raw_id, site_cfg)
        except ValueError as exc:
            out(f"Aborted: {exc}")
            return 1

        out(f"Saved site `{saved_id}` ({mode}) to config.yaml.")

        if mode == "password" and not getattr(args, "no_creds", False):
            username = prompt_input(f"Username / email for {saved_id}: ").strip()
            password = prompt_secret(f"Password for {saved_id} (input hidden): ").strip()
            if username and password:
                secret_store.set_site_credentials(saved_id, username, password)
                out(f"Stored credentials for `{saved_id}` securely in macOS Keychain.")
            else:
                out(
                    "Skipped credentials (empty input). "
                    f"Store them later with `agy-bot sites set-creds {saved_id}`."
                )

        if mode == "manual_sso":
            out(
                f"Next: run `agy-bot sites login {saved_id} --headed` once (or use "
                f"`!browse {saved_id}` in Slack to sign in via handoff)."
            )
        else:
            out(f"Ready! Test with `agy-bot sites login {saved_id}` or `!browse {saved_id}`.")
        return 0

    site_id = str(args.site_id)

    if action == "remove":
        removed_cfg = remove_browser_site(base_dir, site_id)
        removed_creds = secret_store.delete_site_credentials(site_id)
        purged = False
        if getattr(args, "purge_profile", False):
            prof = broker.profile_dir_for(site_id)
            if prof.exists():
                shutil.rmtree(prof)
                purged = True
        if not removed_cfg and not removed_creds and not purged:
            out(f"Site `{site_id}` was not configured.")
            return 1
        parts = []
        if removed_cfg:
            parts.append("config.yaml")
        if removed_creds:
            parts.append("macOS Keychain credentials")
        if purged:
            parts.append("local browser profile")
        out(f"Removed `{site_id}` ({', '.join(parts)}).")
        return 0

    if action == "set-creds":
        username = prompt_input(f"Username / email for {site_id}: ").strip()
        password = prompt_secret(f"Password for {site_id} (input hidden): ").strip()
        if not username or not password:
            out("Aborted: username and password cannot be empty.")
            return 1
        secret_store.set_site_credentials(site_id, username, password)
        out(f"Stored credentials for site `{site_id}` securely in macOS Keychain.")
        return 0

    if action == "delete-creds":
        removed = secret_store.delete_site_credentials(site_id)
        out(
            f"Deleted Keychain credentials for `{site_id}`."
            if removed
            else f"No Keychain credentials were set for `{site_id}`."
        )
        return 0

    if action == "status":
        res = asyncio.run(broker.check_session(site_id))
        out(f"Site: {res.site_id} | status={res.status.value} | url={res.url or 'n/a'}")
        if res.detail:
            out(res.detail)
        return 0 if res.status == VisitStatus.OK else 1

    if action == "login":
        async def _run_login() -> int:
            try:
                if getattr(args, "headed", False):
                    url = await broker.open_headed_for_manual_login(site_id)
                    out(f"Opened Chromium window at {url}.")
                    await asyncio.to_thread(
                        prompt_input,
                        "Finish signing in in the browser, then press Enter to save session: ",
                    )
                    await broker.close_headed_window(site_id)
                    res = await broker.check_session(site_id)
                else:
                    res = await broker.visit_site(site_id, allow_handoff=False)
                out(
                    f"Site: {res.site_id} | status={res.status.value} | "
                    f"via={res.authenticated_via or 'none'} | url={res.url}"
                )
                if res.detail:
                    out(res.detail)
                return 0 if res.status == VisitStatus.OK else 1
            finally:
                await broker.close_all()

        return asyncio.run(_run_login())

    if action == "visit":
        async def _run_visit() -> int:
            try:
                res = await broker.visit_site(
                    site_id, path=getattr(args, "path", ""), allow_handoff=False
                )
                out(f"[{res.status.value}] {res.title or res.site_id} ({res.url})")
                if res.detail:
                    out(res.detail)
                if res.text_excerpt:
                    out(res.text_excerpt[:2000])
                return 0 if res.status == VisitStatus.OK else 1
            finally:
                await broker.close_all()

        return asyncio.run(_run_visit())

    return 1


async def run_chat_repl(
    base_dir: Path,
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    command_override: list[str] | None = None,
) -> int:
    """Run an interactive local dev REPL routed through EventBus -> BotCore."""
    cfg = load_app_config(base_dir)
    setup_logging(cfg.bot.data_dir / "logs", level=logging.INFO, console=False)

    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()
    memory = MemoryStore(cfg.bot.workspace_dir, db, cfg.bot.memory)
    memory.init_workspace()
    await memory.sync_index()
    assistant = AssistantService(db=db, memory=memory, config=cfg.bot.assistant)
    await assistant.load_caches()

    permissions = PermissionGate(
        config=cfg.bot.permissions,
        workspace_dir=cfg.bot.workspace_dir,
        base_dir=cfg.base_dir,
        db=db,
        learned_allowlist_provider=assistant.get_active_learned_allowlist,
    )

    async def on_prompt(approval_id: str, req: PermissionRequest) -> None:
        output_fn(f"\n[Approval required] tool={req.tool_name} | {req.summary()}")
        choice = (
            await asyncio.to_thread(
                input_fn, "[y] Approve once / [s] Allow for session / [n] Deny: "
            )
        ).strip().lower()
        if choice == "y":
            permissions.resolve(approval_id, PermissionDecision.ALLOW_ONCE, decided_by="cli")
        elif choice == "s":
            permissions.resolve(approval_id, PermissionDecision.ALLOW_SESSION, decided_by="cli")
        else:
            permissions.resolve(approval_id, PermissionDecision.DENY, decided_by="cli")

    permissions.set_handlers(on_prompt=on_prompt)

    engine = AgyAcpEngine(
        config=cfg.bot.agy,
        workspace_dir=cfg.bot.workspace_dir,
        on_permission_request=permissions.handle_request,
        command_override=command_override,
    )
    core = BotCore(
        config=cfg,
        db=db,
        memory=memory,
        engine=engine,
        permissions=permissions,
        assistant=assistant,
    )
    browser = BrowserAuthBroker(config=cfg.bot.browser, secrets=KeychainSecretStore())

    async def on_cli_handoff(req: HandoffRequest) -> HandoffDecision:
        output_fn(f"\n[Browser sign-in needed for {req.site_id}] {req.reason}")
        choice = (
            await asyncio.to_thread(
                input_fn, "[o] Open browser window to sign in / [c] Cancel: "
            )
        ).strip().lower()
        if choice != "o":
            return HandoffDecision.CANCEL
        await browser.open_headed_for_manual_login(req.site_id, url=req.login_url)
        await asyncio.to_thread(
            input_fn, "Finish signing in in the browser window, then press Enter to continue: "
        )
        await browser.close_headed_window(req.site_id)
        return HandoffDecision.RESUME

    browser.set_handoff_handler(on_cli_handoff)
    core.set_runtime_hooks(
        list_sites=browser.list_sites_status,
        browse_site=browser.visit_site,
    )
    bus = EventBus(db)

    async def stream_chunk(upd: AcpUpdate) -> None:
        if upd.kind == "agent_message_chunk" and upd.text:
            sys.stdout.write(upd.text)
            sys.stdout.flush()

    async def dispatch_event(event: BotEvent):
        return await core.handle_event(event, on_update=stream_chunk)

    await bus.start(dispatch_event)
    output_fn("Antigravity Bot local dev chat ready. Type !help for commands, Ctrl-D to exit.")
    try:
        while True:
            try:
                line = await asyncio.to_thread(input_fn, "\nyou> ")
            except EOFError:
                break
            text = line.strip()
            if not text:
                continue
            if text in ("/quit", "/exit"):
                break
            event = BotEvent(
                event_id=f"cli:{uuid.uuid4().hex}",
                kind=EventKind.MESSAGE_RECEIVED,
                source="cli",
                priority=EventPriority.INTERACTIVE,
                context_key="cli:local",
                payload={"text": text},
            )
            resp = await bus.publish_and_wait(event)
            if resp is not None:
                if resp.is_command:
                    output_fn(resp.text)
                else:
                    output_fn("")  # newline after streamed response
                    if resp.inline_footer:
                        output_fn(resp.inline_footer)
    finally:
        await bus.stop()
        await browser.close_all()
        await engine.close()
    return 0


async def run_heartbeat_once(
    base_dir: Path,
    *,
    output_fn: Callable[[str], None] = print,
    command_override: list[str] | None = None,
) -> int:
    """Execute one unattended heartbeat check against HEARTBEAT.md and print the result."""
    cfg = load_app_config(base_dir)
    setup_logging(cfg.bot.data_dir / "logs", level=logging.INFO, console=False)

    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()
    memory = MemoryStore(cfg.bot.workspace_dir, db, cfg.bot.memory)
    memory.init_workspace()
    await memory.sync_index()
    assistant = AssistantService(db=db, memory=memory, config=cfg.bot.assistant)
    await assistant.load_caches()

    permissions = PermissionGate(
        config=cfg.bot.permissions,
        workspace_dir=cfg.bot.workspace_dir,
        base_dir=cfg.base_dir,
        db=db,
    )
    engine = AgyAcpEngine(
        config=cfg.bot.agy,
        workspace_dir=cfg.bot.workspace_dir,
        on_permission_request=permissions.handle_request,
        command_override=command_override,
    )
    core = BotCore(
        config=cfg,
        db=db,
        memory=memory,
        engine=engine,
        permissions=permissions,
        assistant=assistant,
    )

    hb_path = cfg.bot.workspace_dir / "HEARTBEAT.md"
    checklist = (
        hb_path.read_text(encoding="utf-8", errors="replace").strip()
        if hb_path.exists()
        else "Check for any urgent items needing attention."
    )
    prompt = (
        "Periodic proactive heartbeat check. Review the checklist below.\n"
        "If nothing requires my attention right now, reply strictly with `HEARTBEAT_OK`.\n"
        "Otherwise, provide a brief, scannable Slack update.\n\n"
        f"{checklist}"
    )
    slot_id = f"cli:{uuid.uuid4().hex[:8]}"
    run_id = await db.try_start_job_run("heartbeat", slot_id)
    try:
        resp = await core.run_isolated_unattended(
            context_key=f"job:heartbeat:{slot_id}",
            prompt=prompt,
        )
        if resp.suppressed:
            if run_id is not None:
                await db.finish_job_run(run_id, "no_action", "Suppressed (HEARTBEAT_OK)")
            output_fn("HEARTBEAT_OK (silent — nothing needs attention right now)")
            return 0
        if not resp.text.strip():
            msg = f"Empty response (stop_reason={resp.stop_reason})"
            if run_id is not None:
                await db.finish_job_run(run_id, "failed", msg)
            output_fn(f"Heartbeat did not complete: {msg}")
            return 1
        if run_id is not None:
            await db.finish_job_run(
                run_id, "delivered", resp.text.strip().replace("\n", " ")[:240]
            )
        output_fn(resp.text)
        return 0
    except Exception as exc:
        if run_id is not None:
            await db.finish_job_run(run_id, "failed", str(exc)[:240])
        raise
    finally:
        await engine.close()


async def run_daemon(
    base_dir: Path,
    *,
    store: SecretStore | None = None,
    stop_event: asyncio.Event | None = None,
    start_gateways: bool = True,
) -> int:
    """Run the bot daemon with single-instance lock, redacted logs, and graceful shutdown."""
    cfg = load_app_config(base_dir, require_slack_allowlist=start_gateways)
    secret_store = store or KeychainSecretStore()
    loaded_secrets = secret_store.all_values()

    lock = SingleInstanceLock(cfg.bot.data_dir / "bot.lock")
    try:
        lock.acquire()
    except InstanceLockError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    logger, _ = setup_logging(
        cfg.bot.data_dir / "logs",
        level=logging.INFO,
        secret_values=loaded_secrets,
        console=True,
    )

    db = Database(cfg.bot.data_dir / "bot.db")
    await db.initialize()

    runtime: BotRuntime | None = None
    if start_gateways:
        runtime = BotRuntime.build(config=cfg, secrets=secret_store, db=db)
    else:
        memory = MemoryStore(cfg.bot.workspace_dir, db, cfg.bot.memory)
        memory.init_workspace()
        await memory.sync_index()

    shutdown = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, shutdown.set)

    logger.info("Antigravity Bot daemon initialized (lock=%s)", lock.lock_path)
    try:
        if runtime is not None:
            await runtime.start()
        await shutdown.wait()
    finally:
        logger.info("Shutting down Antigravity Bot daemon")
        if runtime is not None:
            await runtime.stop()
        lock.release()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-bot",
        description="Local always-on macOS Slack assistant powered by Antigravity",
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=Path.cwd(),
        help="Project root directory containing config.yaml (default: current directory)",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Scaffold workspace Markdown files and default YAML configs")
    sub.add_parser("chat", help="Start local dev terminal REPL routed through EventBus -> BotCore")
    sub.add_parser("run", help="Start the Antigravity Bot daemon")

    hb = sub.add_parser("heartbeat", help="Run an immediate unattended heartbeat check")
    hb.add_argument(
        "--now",
        action="store_true",
        default=True,
        help="Run a single heartbeat check immediately (default)",
    )

    sec = sub.add_parser("secrets", help="Manage gateway secrets securely in macOS Keychain")
    sec_sub = sec.add_subparsers(dest="secrets_action", required=True)
    sec_sub.add_parser("status", help="Show which secrets are SET or MISSING (never prints values)")
    sec_set = sec_sub.add_parser("set", help="Store a secret in macOS Keychain (masked prompt)")
    sec_set.add_argument("key", choices=[k.value for k in SecretKey])
    sec_del = sec_sub.add_parser("delete", help="Remove a secret from macOS Keychain")
    sec_del.add_argument("key", choices=[k.value for k in SecretKey])

    svc = sub.add_parser("service", help="Manage the macOS launchd LaunchAgent")
    svc_sub = svc.add_subparsers(dest="service_action", required=True)
    svc_sub.add_parser("install", help="Write plist and bootstrap the LaunchAgent")
    svc_sub.add_parser("uninstall", help="Boot out and remove the LaunchAgent plist")
    svc_sub.add_parser("status", help="Show LaunchAgent install and running status")
    svc_logs = svc_sub.add_parser("logs", help="Show recent daemon logs")
    svc_logs.add_argument("-n", "--lines", type=int, default=50, help="Lines to show (default 50)")
    svc_logs.add_argument("-f", "--follow", action="store_true", help="Follow appended log lines")
    svc_logs.add_argument(
        "--stderr", action="store_true", help="Read launchd.stderr.log instead of bot.log"
    )

    sites = sub.add_parser(
        "sites", help="Manage persistent local browser profiles and Keychain site credentials"
    )
    sites_sub = sites.add_subparsers(dest="sites_action", required=True)
    sites_sub.add_parser("list", help="List configured sites and Keychain credential status")
    sites_add = sites_sub.add_parser(
        "add",
        help="Add a site to config.yaml and store its password in macOS Keychain in one step",
    )
    sites_add.add_argument("site_id", nargs="?", default="", help="Optional short site name")
    sites_add.add_argument("--url", default="", help="Site URL (e.g. https://app.example.com)")
    sites_add.add_argument("--login-url", default="", help="Login URL if different from --url")
    sites_add.add_argument(
        "--mode",
        choices=["password", "manual_sso"],
        default="",
        help="Sign-in mode: password (Keychain auto-login) or manual_sso (Google/SSO)",
    )
    sites_add.add_argument(
        "--logged-in-url",
        default="",
        help="Optional URL prefix indicating a signed-in page",
    )
    sites_add.add_argument(
        "--no-creds",
        action="store_true",
        help="Skip prompting for username/password right now",
    )
    sites_rm = sites_sub.add_parser(
        "remove", help="Remove a site from config.yaml and delete its Keychain credentials"
    )
    sites_rm.add_argument("site_id")
    sites_rm.add_argument(
        "--purge-profile",
        action="store_true",
        help="Also delete the saved local Chromium profile directory",
    )
    sites_set = sites_sub.add_parser(
        "set-creds", help="Store site username & password in macOS Keychain (masked)"
    )
    sites_set.add_argument("site_id")
    sites_del = sites_sub.add_parser(
        "delete-creds", help="Delete site credentials from macOS Keychain"
    )
    sites_del.add_argument("site_id")
    sites_stat = sites_sub.add_parser(
        "status", help="Check whether the persistent browser profile is signed in"
    )
    sites_stat.add_argument("site_id")
    sites_login = sites_sub.add_parser(
        "login", help="Sign into a site (Keychain password or --headed manual Google/SSO)"
    )
    sites_login.add_argument("site_id")
    sites_login.add_argument(
        "--headed",
        action="store_true",
        help="Open a visible Chromium window for one-time manual Google SSO / CAPTCHA sign-in",
    )
    sites_visit = sites_sub.add_parser("visit", help="Visit a site page and print readable text")
    sites_visit.add_argument("site_id")
    sites_visit.add_argument("--path", default="", help="Optional relative path on the site")

    sub.add_parser(
        "browser-mcp",
        help="Run the stdio MCP server exposing configured local browser sites to agy",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "init":
        created = asyncio.run(run_init(args.dir))
        if created:
            print("Initialized files:")
            for p in created:
                print(f"  - {p}")
        else:
            print("Workspace and config files already initialized.")
        return 0

    if args.command == "secrets":
        return handle_secrets_command(args)

    if args.command == "chat":
        return asyncio.run(run_chat_repl(args.dir))

    if args.command == "run":
        return asyncio.run(run_daemon(args.dir))

    if args.command == "heartbeat":
        return asyncio.run(run_heartbeat_once(args.dir))

    if args.command == "service":
        return handle_service_command(args, base_dir=args.dir)

    if args.command == "sites":
        return handle_sites_command(args, base_dir=args.dir)

    if args.command == "browser-mcp":
        return asyncio.run(run_browser_mcp_stdio(args.dir))

    return 1
