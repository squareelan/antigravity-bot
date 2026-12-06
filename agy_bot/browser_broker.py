"""Local Playwright persistent-profile browser & Keychain auth broker (ADR-012).

Security invariants:
- Site passwords are read from macOS Keychain ONLY inside this broker immediately before
  filling the password input and are NEVER logged, returned, or passed to `agy acp`.
- Strict origin lock: credentials are ONLY typed when the current page origin matches the
  site's configured `allowed_origins`.
- Zero anti-bot / CAPTCHA / SSO bypass: if a CAPTCHA, Turnstile, MFA, or external SSO page
  is detected, the broker immediately stops and hands off to the user (Slack or CLI).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urljoin

from agy_bot.config import BrowserConfig, BrowserSiteConfig, url_origin
from agy_bot.secrets import SecretStore, validate_site_id

logger = logging.getLogger("agy_bot.browser")

_CAPTCHA_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Cloudflare challenge", re.compile(r"challenges\.cloudflare\.com|cf-turnstile|cf_chl_", re.I)),
    ("reCAPTCHA", re.compile(r"google\.com/recaptcha|g-recaptcha|recaptcha/api", re.I)),
    ("hCaptcha", re.compile(r"hcaptcha\.com|h-captcha", re.I)),
    (
        "Human verification check",
        re.compile(r"verify you are human|confirm you are human|just a moment\.\.\.", re.I),
    ),
)

_SSO_HOST_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Google sign-in", re.compile(r"^https?://accounts\.google\.com(/|$)", re.I)),
    ("Microsoft sign-in", re.compile(r"^https?://login\.microsoftonline\.com(/|$)", re.I)),
    ("Apple sign-in", re.compile(r"^https?://appleid\.apple\.com(/|$)", re.I)),
)

_MFA_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Two-factor verification",
        re.compile(
            r"two-factor|2-step verification|enter (?:the )?verification code|"
            r"authenticator app|use your passkey|insert your security key",
            re.I,
        ),
    ),
)


class HumanGateKind(StrEnum):
    CAPTCHA = "captcha"
    SSO_REDIRECT = "sso_redirect"
    MFA_PROMPT = "mfa_prompt"


@dataclass(frozen=True)
class HumanGateMatch:
    kind: HumanGateKind
    detail: str


def detect_human_gate(*, url: str, title: str, html: str) -> HumanGateMatch | None:
    """Detect CAPTCHA, external SSO redirect, or MFA prompts without attempting bypass."""
    for label, pat in _SSO_HOST_PATTERNS:
        if pat.search(url):
            return HumanGateMatch(kind=HumanGateKind.SSO_REDIRECT, detail=label)

    combined = f"{url}\n{title}\n{html[:30000]}"
    for label, pat in _CAPTCHA_PATTERNS:
        if pat.search(combined):
            return HumanGateMatch(kind=HumanGateKind.CAPTCHA, detail=label)

    text_hint = f"{title}\n{html[:20000]}"
    for label, pat in _MFA_PATTERNS:
        if pat.search(text_hint):
            return HumanGateMatch(kind=HumanGateKind.MFA_PROMPT, detail=label)

    return None


class BrowserPage(Protocol):
    @property
    def url(self) -> str: ...

    async def goto(self, url: str, *, timeout_ms: int = 30000) -> None: ...

    async def title(self) -> str: ...

    async def content(self) -> str: ...

    async def inner_text(self, selector: str = "body") -> str: ...

    async def has_selector(self, selector: str) -> bool: ...

    async def fill(self, selector: str, value: str) -> None: ...

    async def click(self, selector: str) -> None: ...

    async def wait_for_timeout(self, ms: int) -> None: ...

    async def screenshot(self, path: Path) -> None: ...


class BrowserSessionHandle(Protocol):
    @property
    def page(self) -> BrowserPage: ...

    async def close(self) -> None: ...


class BrowserDriver(Protocol):
    async def open_persistent(
        self,
        profile_dir: Path,
        *,
        headless: bool,
        timeout_ms: int,
    ) -> BrowserSessionHandle: ...


class _PlaywrightPageAdapter:
    def __init__(self, pw_page: Any) -> None:
        self._page = pw_page

    @property
    def url(self) -> str:
        return str(self._page.url or "")

    async def goto(self, url: str, *, timeout_ms: int = 30000) -> None:
        await self._page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)

    async def title(self) -> str:
        return str(await self._page.title() or "")

    async def content(self) -> str:
        return str(await self._page.content() or "")

    async def inner_text(self, selector: str = "body") -> str:
        try:
            return str(await self._page.inner_text(selector, timeout=5000) or "")
        except Exception:
            return ""

    async def has_selector(self, selector: str) -> bool:
        try:
            loc = self._page.locator(selector).first
            return await loc.count() > 0
        except Exception:
            return False

    async def fill(self, selector: str, value: str) -> None:
        await self._page.locator(selector).first.fill(value)

    async def click(self, selector: str) -> None:
        await self._page.locator(selector).first.click()

    async def wait_for_timeout(self, ms: int) -> None:
        await self._page.wait_for_timeout(ms)

    async def screenshot(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        await self._page.screenshot(path=str(path), full_page=False)


class _PlaywrightHandle:
    def __init__(self, playwright: Any, context: Any, page: _PlaywrightPageAdapter) -> None:
        self._playwright = playwright
        self._context = context
        self._page = page

    @property
    def page(self) -> BrowserPage:
        return self._page

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self._context.close()
        with contextlib.suppress(Exception):
            await self._playwright.stop()


class PlaywrightBrowserDriver:
    """Production Playwright Chromium persistent-context driver."""

    async def open_persistent(
        self,
        profile_dir: Path,
        *,
        headless: bool,
        timeout_ms: int,
    ) -> BrowserSessionHandle:
        from playwright.async_api import async_playwright

        profile_dir.mkdir(parents=True, exist_ok=True)
        pw = await async_playwright().start()
        try:
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=headless,
            )
            context.set_default_timeout(timeout_ms)
            raw_page = context.pages[0] if context.pages else await context.new_page()
            return _PlaywrightHandle(pw, context, _PlaywrightPageAdapter(raw_page))
        except Exception:
            await pw.stop()
            raise


class VisitStatus(StrEnum):
    OK = "ok"
    HANDOFF_REQUIRED = "handoff_required"
    MISSING_CREDENTIALS = "missing_credentials"
    ORIGIN_MISMATCH = "origin_mismatch"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class HandoffRequest:
    site_id: str
    reason: str
    login_url: str
    current_url: str
    gate_kind: str = ""


class HandoffDecision(StrEnum):
    RESUME = "resume"
    CANCEL = "cancel"
    TIMEOUT = "timeout"


HandoffCallback = Callable[[HandoffRequest], Awaitable[HandoffDecision]]


@dataclass(frozen=True)
class BrowserVisitResult:
    site_id: str
    status: VisitStatus
    url: str = ""
    title: str = ""
    text_excerpt: str = ""
    detail: str = ""
    authenticated_via: str = ""


class BrowserAuthBroker:
    """Manages persistent browser profiles, origin-locked Keychain login, and user handoffs."""

    def __init__(
        self,
        *,
        config: BrowserConfig,
        secrets: SecretStore,
        driver: BrowserDriver | None = None,
        on_handoff: HandoffCallback | None = None,
    ) -> None:
        self.config = config
        self.secrets = secrets
        self.driver: BrowserDriver = driver or PlaywrightBrowserDriver()
        self._on_handoff = on_handoff
        self._locks: dict[str, asyncio.Lock] = {}
        self._headed_handles: dict[str, BrowserSessionHandle] = {}

    def set_handoff_handler(self, handler: HandoffCallback | None) -> None:
        self._on_handoff = handler

    def get_site(self, site_id: str) -> BrowserSiteConfig:
        sid = validate_site_id(site_id)
        if sid not in self.config.sites:
            raise KeyError(f"Unknown browser site {sid!r}; configure it under browser.sites")
        return self.config.sites[sid]

    def profile_dir_for(self, site_id: str) -> Path:
        sid = validate_site_id(site_id)
        root = self.config.profiles_dir.resolve()
        target = (root / sid).resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"Refusing profile path outside profiles_dir: {target}")
        return target

    def list_sites_status(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for sid, site in sorted(self.config.sites.items()):
            prof = self.profile_dir_for(sid)
            rows.append(
                {
                    "site_id": sid,
                    "base_url": site.base_url,
                    "auth_mode": site.auth_mode,
                    "credentials_set": self.secrets.has_site_credentials(sid),
                    "profile_exists": prof.exists(),
                    "headed_open": sid in self._headed_handles,
                }
            )
        return rows

    async def open_headed_for_manual_login(self, site_id: str, *, url: str | None = None) -> str:
        """Open a visible Chromium window on the site's persistent profile for manual sign-in."""
        sid = validate_site_id(site_id)
        site = self.get_site(sid)
        await self.close_headed_window(sid)
        handle = await self.driver.open_persistent(
            self.profile_dir_for(sid),
            headless=False,
            timeout_ms=self.config.navigation_timeout_ms,
        )
        self._headed_handles[sid] = handle
        dest = url or site.login_url
        await handle.page.goto(dest, timeout_ms=self.config.navigation_timeout_ms)
        logger.info("Opened visible Chromium profile for manual sign-in (%s -> %s)", sid, dest)
        return handle.page.url or dest

    async def close_headed_window(self, site_id: str) -> None:
        sid = validate_site_id(site_id)
        handle = self._headed_handles.pop(sid, None)
        if handle is not None:
            await handle.close()

    async def close_all(self) -> None:
        for sid in list(self._headed_handles):
            await self.close_headed_window(sid)

    async def check_session(self, site_id: str) -> BrowserVisitResult:
        """Check whether the persistent profile is already signed in (never triggers login)."""
        sid = validate_site_id(site_id)
        site = self.get_site(sid)
        lock = self._locks.setdefault(sid, asyncio.Lock())
        async with lock:
            await self.close_headed_window(sid)
            handle = await self.driver.open_persistent(
                self.profile_dir_for(sid),
                headless=self.config.headless,
                timeout_ms=self.config.navigation_timeout_ms,
            )
            try:
                await handle.page.goto(site.base_url, timeout_ms=self.config.navigation_timeout_ms)
                return await self._inspect_page(sid, site, handle.page, authenticated_via="session")
            finally:
                await handle.close()

    async def visit_site(
        self,
        site_id: str,
        *,
        path: str = "",
        allow_handoff: bool = True,
        max_text_chars: int = 8000,
    ) -> BrowserVisitResult:
        """Navigate to a configured site, reusing cookies or Keychain login, or handing off."""
        sid = validate_site_id(site_id)
        site = self.get_site(sid)
        target_url = self._resolve_target_url(site, path)
        lock = self._locks.setdefault(sid, asyncio.Lock())

        async with lock:
            result = await self._attempt_visit_and_login(
                sid, site, target_url=target_url, max_text_chars=max_text_chars
            )
            if (
                result.status == VisitStatus.HANDOFF_REQUIRED
                and allow_handoff
                and self._on_handoff is not None
            ):
                req = HandoffRequest(
                    site_id=sid,
                    reason=result.detail or "Sign-in required",
                    login_url=site.login_url,
                    current_url=result.url or site.login_url,
                )
                decision = await self._on_handoff(req)
                await self.close_headed_window(sid)
                if decision != HandoffDecision.RESUME:
                    return BrowserVisitResult(
                        site_id=sid,
                        status=VisitStatus.CANCELLED,
                        url=result.url,
                        detail=f"Sign-in handoff {decision.value}.",
                    )
                # Re-verify persistent session after owner signed in manually.
                return await self._verify_after_handoff(
                    sid, site, target_url=target_url, max_text_chars=max_text_chars
                )
            return result

    def _resolve_target_url(self, site: BrowserSiteConfig, path: str) -> str:
        cleaned = path.strip()
        if not cleaned:
            return site.base_url
        candidate = urljoin(site.base_url, cleaned)
        if url_origin(candidate) not in site.allowed_origins:
            raise ValueError(
                f"Target URL origin {url_origin(candidate)!r} is outside allowed_origins "
                f"{site.allowed_origins}"
            )
        return candidate

    async def _attempt_visit_and_login(
        self,
        sid: str,
        site: BrowserSiteConfig,
        *,
        target_url: str,
        max_text_chars: int,
    ) -> BrowserVisitResult:
        await self.close_headed_window(sid)
        handle = await self.driver.open_persistent(
            self.profile_dir_for(sid),
            headless=self.config.headless,
            timeout_ms=self.config.navigation_timeout_ms,
        )
        try:
            page = handle.page
            await page.goto(target_url, timeout_ms=self.config.navigation_timeout_ms)
            inspected = await self._inspect_page(
                sid, site, page, authenticated_via="session", max_text_chars=max_text_chars
            )
            if inspected.status == VisitStatus.OK:
                return inspected

            # Never try to bypass CAPTCHA/SSO/MFA if already gated on landing page.
            gate = detect_human_gate(
                url=page.url,
                title=await page.title(),
                html=await page.content(),
            )
            if gate is not None:
                return BrowserVisitResult(
                    site_id=sid,
                    status=VisitStatus.HANDOFF_REQUIRED,
                    url=page.url,
                    title=await page.title(),
                    detail=f"{gate.detail} detected — manual sign-in required.",
                )

            if site.auth_mode == "manual_sso":
                return BrowserVisitResult(
                    site_id=sid,
                    status=VisitStatus.HANDOFF_REQUIRED,
                    url=page.url,
                    title=await page.title(),
                    detail="SSO session expired — manual sign-in required.",
                )

            creds = self.secrets.get_site_credentials(sid)
            if creds is None:
                return BrowserVisitResult(
                    site_id=sid,
                    status=VisitStatus.MISSING_CREDENTIALS,
                    url=page.url,
                    detail=(
                        f"No Keychain credentials stored for {sid!r}. "
                        f"Run `agy-bot sites set-creds {sid}`."
                    ),
                )

            # Navigate to login_url if not already showing the password input.
            if not await page.has_selector(site.password_selector):
                await page.goto(site.login_url, timeout_ms=self.config.navigation_timeout_ms)

            # Re-check human gate & enforce strict origin lock BEFORE typing any password!
            cur_url = page.url
            cur_title = await page.title()
            cur_html = await page.content()
            gate = detect_human_gate(url=cur_url, title=cur_title, html=cur_html)
            if gate is not None:
                return BrowserVisitResult(
                    site_id=sid,
                    status=VisitStatus.HANDOFF_REQUIRED,
                    url=cur_url,
                    title=cur_title,
                    detail=f"{gate.detail} detected on login page — manual sign-in required.",
                )

            if not cur_url or url_origin(cur_url) not in site.allowed_origins:
                logger.warning(
                    "Origin lock blocked Keychain autofill for %s (current=%s, allowed=%s)",
                    sid,
                    cur_url,
                    site.allowed_origins,
                )
                return BrowserVisitResult(
                    site_id=sid,
                    status=VisitStatus.ORIGIN_MISMATCH,
                    url=cur_url,
                    title=cur_title,
                    detail=(
                        f"Refused to fill credentials on unexpected origin {cur_url!r} "
                        f"(allowed: {', '.join(site.allowed_origins)})."
                    ),
                )

            if not await page.has_selector(site.password_selector):
                return BrowserVisitResult(
                    site_id=sid,
                    status=VisitStatus.HANDOFF_REQUIRED,
                    url=cur_url,
                    title=cur_title,
                    detail="Password form not found on login page — manual sign-in required.",
                )

            # Trusted Keychain autofill (never logged, never passed to LLM).
            logger.info("Filling Keychain credentials for %s on allowlisted origin", sid)
            await page.fill(site.username_selector, creds.username)
            await page.fill(site.password_selector, creds.password)
            await page.click(site.submit_selector)
            await page.wait_for_timeout(site.post_login_wait_ms)

            post_url = page.url
            post_title = await page.title()
            post_html = await page.content()
            gate = detect_human_gate(url=post_url, title=post_title, html=post_html)
            if gate is not None:
                return BrowserVisitResult(
                    site_id=sid,
                    status=VisitStatus.HANDOFF_REQUIRED,
                    url=post_url,
                    title=post_title,
                    detail=f"{gate.detail} appeared after login — manual step required.",
                )

            if not await self._is_authenticated(site, page):
                return BrowserVisitResult(
                    site_id=sid,
                    status=VisitStatus.HANDOFF_REQUIRED,
                    url=post_url,
                    title=post_title,
                    detail="Login did not reach an authenticated page — manual sign-in required.",
                )

            if target_url and page.url != target_url:
                await page.goto(target_url, timeout_ms=self.config.navigation_timeout_ms)

            return await self._inspect_page(
                sid,
                site,
                page,
                authenticated_via="keychain_password",
                max_text_chars=max_text_chars,
            )
        finally:
            await handle.close()

    async def _verify_after_handoff(
        self,
        sid: str,
        site: BrowserSiteConfig,
        *,
        target_url: str,
        max_text_chars: int,
    ) -> BrowserVisitResult:
        handle = await self.driver.open_persistent(
            self.profile_dir_for(sid),
            headless=self.config.headless,
            timeout_ms=self.config.navigation_timeout_ms,
        )
        try:
            page = handle.page
            await page.goto(target_url, timeout_ms=self.config.navigation_timeout_ms)
            return await self._inspect_page(
                sid, site, page, authenticated_via="manual_handoff", max_text_chars=max_text_chars
            )
        finally:
            await handle.close()

    async def _is_authenticated(self, site: BrowserSiteConfig, page: BrowserPage) -> bool:
        cur_url = page.url
        if not cur_url:
            return False
        try:
            if url_origin(cur_url) not in site.allowed_origins:
                return False
        except ValueError:
            return False

        if site.logged_in_selector:
            return await page.has_selector(site.logged_in_selector)
        if site.logged_in_url_prefix:
            return cur_url.startswith(site.logged_in_url_prefix)

        # Fallback heuristic: not on login_url and no password input visible.
        if cur_url.rstrip("/") == site.login_url.rstrip("/"):
            return False
        return not await page.has_selector(site.password_selector)

    async def _inspect_page(
        self,
        sid: str,
        site: BrowserSiteConfig,
        page: BrowserPage,
        *,
        authenticated_via: str,
        max_text_chars: int = 8000,
    ) -> BrowserVisitResult:
        cur_url = page.url
        cur_title = await page.title()
        cur_html = await page.content()
        gate = detect_human_gate(url=cur_url, title=cur_title, html=cur_html)
        if gate is not None:
            return BrowserVisitResult(
                site_id=sid,
                status=VisitStatus.HANDOFF_REQUIRED,
                url=cur_url,
                title=cur_title,
                detail=f"{gate.detail} detected — manual sign-in required.",
            )

        if not await self._is_authenticated(site, page):
            return BrowserVisitResult(
                site_id=sid,
                status=VisitStatus.HANDOFF_REQUIRED,
                url=cur_url,
                title=cur_title,
                detail="Session is not signed in.",
            )

        raw_text = await page.inner_text("body")
        excerpt = re.sub(r"\n{3,}", "\n\n", raw_text.strip())[:max_text_chars]
        return BrowserVisitResult(
            site_id=sid,
            status=VisitStatus.OK,
            url=cur_url,
            title=cur_title,
            text_excerpt=excerpt,
            authenticated_via=authenticated_via,
        )
