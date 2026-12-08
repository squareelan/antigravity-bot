"""Typed YAML configuration loading and validation for Antigravity Bot."""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class UserRole(StrEnum):
    """Per-user authorization level for Slack and PermissionGate."""

    ADMIN = "admin"
    FAMILY = "family"
    NORMAL = "normal"


class AgyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    binary: Path = Field(default_factory=lambda: Path("~/.local/bin/agy").expanduser())
    sandbox: bool = True
    extra_dirs: list[Path] = Field(default_factory=list)
    model: str = ""
    thought_level: Literal["", "low", "medium", "high", "xhigh"] = ""
    turn_timeout_seconds: int = Field(default=600, ge=10, le=3600)
    stream_limit_bytes: int = Field(default=16 * 1024 * 1024, ge=1024 * 1024)

    @field_validator("binary", mode="after")
    @classmethod
    def _expand_binary(cls, value: Path) -> Path:
        return value.expanduser()


class PermissionsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["sandboxed_confirm", "strict", "autonomous"] = "sandboxed_confirm"
    approval_timeout_seconds: int = Field(default=300, ge=1, le=3600)
    auto_approve_read_tools: list[str] = Field(
        default_factory=lambda: [
            "read_file",
            "view_file",
            "list_directory",
            "search_directory",
            "find_file",
            "search_web",
            "read_url_content",
        ]
    )
    denied_path_patterns: list[str] = Field(
        default_factory=lambda: [
            ".env",
            ".env.*",
            "data/bot.db",
            "data/bot.db-*",
            "data/bot.lock",
            ".ssh",
            "Library/Keychains",
        ]
    )
    unattended_allow_drafts: bool = True
    family_calendar_ids: list[str] = Field(default_factory=list)
    family_gmail_label: str = "Family"
    family_allow_write: bool = True
    normal_allowed_tools: list[str] = Field(
        default_factory=lambda: [
            "search_web",
            "read_url_content",
        ]
    )

    @field_validator("family_calendar_ids")
    @classmethod
    def _strip_calendar_ids(cls, values: list[str]) -> list[str]:
        cleaned = [v.strip() for v in values if v and v.strip()]
        return list(dict.fromkeys(cleaned))

    @field_validator("family_gmail_label")
    @classmethod
    def _strip_gmail_label(cls, value: str) -> str:
        return value.strip()


class SlackConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    allowed_user_ids: list[str] = Field(default_factory=list)
    users: dict[str, UserRole] = Field(default_factory=dict)
    proactive_channel_id: str = ""
    stream_update_interval_sec: float = Field(default=0.6, ge=0.2, le=10.0)
    max_chunk_chars: int = Field(default=3500, ge=500, le=3900)
    watchdog_interval_sec: float = Field(default=30.0, ge=5.0, le=300.0)
    catchup_max_age_seconds: int = Field(default=3600, ge=60, le=86400)

    @field_validator("allowed_user_ids")
    @classmethod
    def _strip_user_ids(cls, values: list[str]) -> list[str]:
        cleaned = [v.strip() for v in values if v and v.strip()]
        return list(dict.fromkeys(cleaned))

    @field_validator("users", mode="before")
    @classmethod
    def _normalize_users(cls, value: object) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("slack.users must be a mapping of Slack user ID to role")
        normalized: dict[str, str] = {}
        for raw_uid, raw_role in value.items():
            uid = str(raw_uid).strip()
            if not uid:
                continue
            role = str(raw_role).strip().lower()
            normalized[uid] = role
        return normalized

    def effective_users(self) -> dict[str, UserRole]:
        """Return merged user->role map (legacy allowed_user_ids default to admin)."""
        merged: dict[str, UserRole] = {uid: UserRole.ADMIN for uid in self.allowed_user_ids}
        merged.update(self.users)
        return merged

    def role_for_user(self, user_id: str | None) -> UserRole | None:
        if not user_id:
            return None
        return self.effective_users().get(user_id)

    def admin_user_ids(self) -> list[str]:
        return [uid for uid, role in self.effective_users().items() if role == UserRole.ADMIN]

    def all_user_ids(self) -> list[str]:
        return list(self.effective_users().keys())


class EmailGatewayConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    imap_host: str = "imap.gmail.com"
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_user: str = ""
    mailbox: str = "INBOX"
    idle_renew_minutes: int = Field(default=15, ge=1, le=28)
    max_preview_chars: int = Field(default=2000, ge=200, le=10000)

    @model_validator(mode="after")
    def _validate_enabled_user(self) -> EmailGatewayConfig:
        if self.enabled and not self.imap_user.strip():
            raise ValueError("email.imap_user must be set when email.enabled is true")
        return self


class MemoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_chars_per_file: int = Field(default=4000, ge=500, le=50000)
    max_total_bootstrap_chars: int = Field(default=12000, ge=1000, le=100000)
    attachment_ttl_days: int = Field(default=7, ge=1, le=365)
    max_attachment_bytes: int = Field(default=25 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024)


class AssistantConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_working_memory_items: int = Field(default=15, ge=3, le=100)
    suggestion_expiry_days: int = Field(default=14, ge=1, le=365)
    suggestion_dismiss_cooldown_days: int = Field(default=30, ge=1, le=365)
    noise_suggestion_threshold: int = Field(default=3, ge=1, le=50)
    noise_lookback_days: int = Field(default=30, ge=1, le=365)
    allowlist_approval_threshold: int = Field(default=3, ge=1, le=50)
    allowlist_lookback_days: int = Field(default=14, ge=1, le=365)
    max_actions_per_turn: int = Field(default=10, ge=1, le=50)
    max_dm_suggestion_cards_per_turn: int = Field(default=5, ge=1, le=20)
    inline_learning_footer: bool = True


def url_origin(url: str) -> str:
    """Return canonical `scheme://netloc` origin (lowercased) for strict origin-locking."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Expected http(s) URL with host, got {url!r}")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def normalize_site_url(raw: str) -> str:
    """Normalize user-entered URL, defaulting bare hostnames to https://."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("URL cannot be empty")
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    url_origin(cleaned)
    return cleaned


def suggest_site_id(url: str) -> str:
    """Derive a clean site_id slug from a URL hostname (e.g. billing.acme.com -> billing-acme)."""
    parsed = urlparse(normalize_site_url(url))
    host = (parsed.hostname or "site").lower()
    if host.startswith("www."):
        host = host[4:]
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 2 and not all(p.isdigit() for p in parts):
        parts = parts[:-1]
    slug = re.sub(r"[^a-z0-9_-]+", "-", "-".join(parts)).strip("-_")
    if not slug or not slug[0].isalnum():
        slug = "site"
    return slug[:48]


class BrowserSiteConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str
    login_url: str
    auth_mode: Literal["password", "manual_sso"] = "password"
    allowed_origins: list[str] = Field(default_factory=list)
    username_selector: str = (
        'input[type="email"], input[name="username"], input[name="email"], input[id*="user"]'
    )
    password_selector: str = 'input[type="password"]'
    submit_selector: str = 'button[type="submit"], input[type="submit"]'
    logged_in_selector: str = ""
    logged_in_url_prefix: str = ""
    post_login_wait_ms: int = Field(default=3000, ge=100, le=30000)

    @field_validator("base_url", "login_url")
    @classmethod
    def _validate_urls(cls, value: str) -> str:
        url_origin(value)
        return value.strip()

    @model_validator(mode="after")
    def _normalize_origins(self) -> BrowserSiteConfig:
        origins = [url_origin(o) for o in self.allowed_origins if o.strip()]
        if not origins:
            origins = list(dict.fromkeys([url_origin(self.login_url), url_origin(self.base_url)]))
        self.allowed_origins = list(dict.fromkeys(origins))
        return self


class BrowserConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    profiles_dir: Path = Path("./data/browser-profiles")
    headless: bool = True
    handoff_timeout_seconds: int = Field(default=600, ge=10, le=3600)
    navigation_timeout_ms: int = Field(default=30000, ge=1000, le=120000)
    sites: dict[str, BrowserSiteConfig] = Field(default_factory=dict)

    @field_validator("sites")
    @classmethod
    def _validate_site_ids(
        cls, value: dict[str, BrowserSiteConfig]
    ) -> dict[str, BrowserSiteConfig]:
        site_re = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
        normalized: dict[str, BrowserSiteConfig] = {}
        for key, cfg in value.items():
            clean = key.strip().lower()
            if not site_re.match(clean):
                raise ValueError(f"Invalid browser site id {key!r}")
            normalized[clean] = cfg
        return normalized


class BotConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agy: AgyConfig = Field(default_factory=AgyConfig)
    workspace_dir: Path = Path("./workspace")
    data_dir: Path = Path("./data")
    permissions: PermissionsConfig = Field(default_factory=PermissionsConfig)
    slack: SlackConfig = Field(default_factory=SlackConfig)
    email: EmailGatewayConfig = Field(default_factory=EmailGatewayConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    assistant: AssistantConfig = Field(default_factory=AssistantConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)

    def resolve_paths(self, base_dir: Path) -> BotConfig:
        base = base_dir.resolve()
        workspace = (
            self.workspace_dir
            if self.workspace_dir.is_absolute()
            else (base / self.workspace_dir)
        ).resolve()
        data = (
            self.data_dir if self.data_dir.is_absolute() else (base / self.data_dir)
        ).resolve()
        profiles = (
            self.browser.profiles_dir
            if self.browser.profiles_dir.is_absolute()
            else (base / self.browser.profiles_dir)
        ).resolve()
        extra_dirs = [
            (p if p.is_absolute() else (base / p)).resolve() for p in self.agy.extra_dirs
        ]
        return self.model_copy(
            update={
                "workspace_dir": workspace,
                "data_dir": data,
                "agy": self.agy.model_copy(update={"extra_dirs": extra_dirs}),
                "browser": self.browser.model_copy(update={"profiles_dir": profiles}),
            }
        )

    def require_slack_allowlist(self) -> None:
        if self.slack.enabled and not self.slack.effective_users():
            raise ValueError(
                "slack.users / slack.allowed_user_ids cannot be empty when Slack mode is enabled. "
                "Add your Slack member ID (e.g. U0123456789: admin) to config.local.yaml."
            )
        if self.slack.enabled and not self.slack.admin_user_ids():
            raise ValueError(
                "At least one admin user must be configured under slack.users or "
                "slack.allowed_user_ids when Slack mode is enabled."
            )


class QuietHoursConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: str = "22:00"
    end: str = "08:00"

    @field_validator("start", "end")
    @classmethod
    def _validate_hhmm(cls, value: str) -> str:
        if not _HHMM_RE.match(value):
            raise ValueError(f"Expected 24-hour HH:MM time, got {value!r}")
        return value


class HeartbeatConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    interval_minutes: int = Field(default=30, ge=1, le=1440)
    misfire_grace_minutes: int = Field(default=10, ge=1, le=1440)


class MaintenanceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    interval_minutes: int = Field(default=360, ge=5, le=10080)


class ConsolidationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    cron: str = "0 18 * * *"
    misfire_grace_minutes: int = Field(default=180, ge=1, le=1440)
    include_external_digest: bool = True
    max_digest_items: int = Field(default=20, ge=1, le=100)

    @field_validator("cron")
    @classmethod
    def _validate_cron(cls, value: str) -> str:
        if not croniter.is_valid(value):
            raise ValueError(f"Invalid cron expression: {value!r}")
        return value


_SPREADSHEET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
_SLACK_CHANNEL_ID_RE = re.compile(r"^[CDG][A-Z0-9]{6,20}$")


def _normalize_spreadsheet_ids(values: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in values:
        item = raw.strip()
        if not item:
            continue
        if not _SPREADSHEET_ID_RE.match(item):
            raise ValueError(f"Invalid Google Spreadsheet ID: {raw!r}")
        cleaned.append(item)
    return list(dict.fromkeys(cleaned))


def _normalize_optional_channel_id(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return ""
    if not _SLACK_CHANNEL_ID_RE.match(cleaned):
        raise ValueError(f"Invalid Slack channel ID: {value!r}")
    return cleaned


class CronJobConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, pattern=r"^[a-zA-Z0-9_-]+$")
    enabled: bool = True
    cron: str
    misfire_grace_minutes: int = Field(default=120, ge=1, le=1440)
    prompt: str = Field(min_length=1)
    target_channel_id: str = ""
    ignore_quiet_hours: bool = False
    allow_network_read: bool = False
    allow_aside_read: bool = False
    allowed_gsheets_write_ids: list[str] = Field(default_factory=list)

    @field_validator("cron")
    @classmethod
    def _validate_cron(cls, value: str) -> str:
        if not croniter.is_valid(value):
            raise ValueError(f"Invalid cron expression: {value!r}")
        return value

    @field_validator("target_channel_id")
    @classmethod
    def _validate_channel_id(cls, value: str) -> str:
        return _normalize_optional_channel_id(value)

    @field_validator("allowed_gsheets_write_ids")
    @classmethod
    def _validate_gsheets_ids(cls, values: list[str]) -> list[str]:
        return _normalize_spreadsheet_ids(values)


class SchedulesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quiet_hours: QuietHoursConfig = Field(default_factory=QuietHoursConfig)
    heartbeat: HeartbeatConfig = Field(default_factory=HeartbeatConfig)
    maintenance: MaintenanceConfig = Field(default_factory=MaintenanceConfig)
    consolidation: ConsolidationConfig = Field(default_factory=ConsolidationConfig)
    jobs: list[CronJobConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_job_ids(self) -> SchedulesConfig:
        seen: set[str] = set()
        for job in self.jobs:
            if job.id in seen:
                raise ValueError(f"Duplicate scheduled job id: {job.id!r}")
            seen.add(job.id)
        return self


class EmailFilterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skip_bulk_and_lists: bool = True
    skip_self_sent: bool = True
    ignore_senders: list[str] = Field(default_factory=list)
    vip_senders: list[str] = Field(default_factory=list)


class EventRouteConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    respect_quiet_hours: bool = True
    allow_vip_during_quiet_hours: bool = True
    silence_tokens: list[str] = Field(default_factory=lambda: ["NO_ACTION", "HEARTBEAT_OK"])
    prompt_template: str = Field(min_length=1)


class EmailMatchRuleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, pattern=r"^[a-zA-Z0-9_-]+$")
    enabled: bool = True
    from_contains: list[str] = Field(default_factory=list)
    subject_contains: list[str] = Field(default_factory=list)
    body_contains: list[str] = Field(default_factory=list)
    subject_or_body_contains: list[str] = Field(default_factory=list)
    bypass_bulk_filter: bool = True
    respect_quiet_hours: bool = False
    target_channel_id: str = ""
    silence_tokens: list[str] = Field(default_factory=lambda: ["NO_ACTION", "HEARTBEAT_OK"])
    prompt_template: str = Field(min_length=1)
    allow_network_read: bool = False
    allow_aside_read: bool = False
    allowed_gsheets_write_ids: list[str] = Field(default_factory=list)

    @field_validator(
        "from_contains",
        "subject_contains",
        "body_contains",
        "subject_or_body_contains",
    )
    @classmethod
    def _strip_match_terms(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(v.strip() for v in values if v and v.strip()))

    @field_validator("target_channel_id")
    @classmethod
    def _validate_channel_id(cls, value: str) -> str:
        return _normalize_optional_channel_id(value)

    @field_validator("allowed_gsheets_write_ids")
    @classmethod
    def _validate_gsheets_ids(cls, values: list[str]) -> list[str]:
        return _normalize_spreadsheet_ids(values)

    @model_validator(mode="after")
    def _require_at_least_one_matcher(self) -> EmailMatchRuleConfig:
        if not (
            self.from_contains
            or self.subject_contains
            or self.body_contains
            or self.subject_or_body_contains
        ):
            raise ValueError(
                f"Email rule {self.id!r} must set at least one matcher "
                "(from_contains, subject_contains, body_contains, or subject_or_body_contains)"
            )
        return self


class EventsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email_filters: EmailFilterConfig = Field(default_factory=EmailFilterConfig)
    routes: dict[str, EventRouteConfig] = Field(default_factory=dict)
    custom_rules: list[EmailMatchRuleConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_rule_ids(self) -> EventsConfig:
        seen: set[str] = set()
        for rule in self.custom_rules:
            if rule.id in seen:
                raise ValueError(f"Duplicate custom email rule id: {rule.id!r}")
            seen.add(rule.id)
        return self


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_dir: Path
    bot: BotConfig
    schedules: SchedulesConfig
    events: EventsConfig


def _load_yaml_dict(path: Path) -> dict:
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in {path}, got {type(raw).__name__}")
    return raw


def _deep_merge_dicts(base: dict, override: dict) -> dict:
    """Recursively merge `override` onto `base` without mutating inputs."""
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge_dicts(merged[k], v)
        else:
            merged[k] = v
    return merged


def _merge_named_item_list(base_items: object, override_items: object) -> list[dict]:
    """Merge lists of dict items keyed by `id` (override replaces matching id, else appends)."""
    merged: list[dict] = []
    index_by_id: dict[str, int] = {}
    for raw_list in (base_items, override_items):
        if not isinstance(raw_list, list):
            continue
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id", "")).strip()
            if item_id and item_id in index_by_id:
                merged[index_by_id[item_id]] = _deep_merge_dicts(
                    merged[index_by_id[item_id]], item
                )
            else:
                if item_id:
                    index_by_id[item_id] = len(merged)
                merged.append(dict(item))
    return merged


def _merge_schedules_dicts(base: dict, override: dict) -> dict:
    if not override:
        return dict(base)
    merged = _deep_merge_dicts(base, {k: v for k, v in override.items() if k != "jobs"})
    if "jobs" in base or "jobs" in override:
        merged["jobs"] = _merge_named_item_list(base.get("jobs"), override.get("jobs"))
    return merged


def _merge_events_dicts(base: dict, override: dict) -> dict:
    if not override:
        return dict(base)
    merged = _deep_merge_dicts(base, {k: v for k, v in override.items() if k != "custom_rules"})
    if "custom_rules" in base or "custom_rules" in override:
        merged["custom_rules"] = _merge_named_item_list(
            base.get("custom_rules"), override.get("custom_rules")
        )
    # Combine email_filters list fields uniquely when both base and local define them.
    base_filters = base.get("email_filters")
    over_filters = override.get("email_filters")
    if isinstance(base_filters, dict) and isinstance(over_filters, dict):
        merged_filters = dict(merged.get("email_filters") or {})
        for key in ("ignore_senders", "vip_senders"):
            if key in base_filters and key in over_filters:
                b_vals = base_filters.get(key) or []
                o_vals = over_filters.get(key) or []
                if isinstance(b_vals, list) and isinstance(o_vals, list):
                    merged_filters[key] = list(dict.fromkeys([*b_vals, *o_vals]))
        merged["email_filters"] = merged_filters
    return merged


def load_app_config(
    base_dir: Path,
    *,
    require_slack_allowlist: bool = False,
) -> AppConfig:
    """Load config/schedules/events YAML plus optional gitignored `*.local.yaml` overlays."""
    root = base_dir.resolve()
    bot_raw = _load_yaml_dict(root / "config.yaml")
    local_override = _load_yaml_dict(root / "config.local.yaml")
    if local_override:
        bot_raw = _deep_merge_dicts(bot_raw, local_override)
    schedules_raw = _merge_schedules_dicts(
        _load_yaml_dict(root / "schedules.yaml"),
        _load_yaml_dict(root / "schedules.local.yaml"),
    )
    events_raw = _merge_events_dicts(
        _load_yaml_dict(root / "events.yaml"),
        _load_yaml_dict(root / "events.local.yaml"),
    )

    bot = BotConfig.model_validate(bot_raw).resolve_paths(root)
    if require_slack_allowlist:
        bot.require_slack_allowlist()

    schedules = SchedulesConfig.model_validate(schedules_raw)
    events = EventsConfig.model_validate(events_raw)

    return AppConfig(
        base_dir=root,
        bot=bot,
        schedules=schedules,
        events=events,
    )


def _atomic_write_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def upsert_browser_site(
    base_dir: Path,
    site_id: str,
    site: BrowserSiteConfig,
) -> tuple[str, BrowserSiteConfig]:
    """Validate and atomically save a browser site entry into config.yaml."""
    clean_id = site_id.strip().lower()
    if not re.match(r"^[a-z0-9][a-z0-9_-]{0,47}$", clean_id):
        raise ValueError(
            f"Invalid site_id {site_id!r}: use lowercase letters, digits, '-' or '_'"
        )

    root = base_dir.resolve()
    local_path = root / "config.local.yaml"
    config_path = local_path if local_path.exists() else (root / "config.yaml")
    raw = _load_yaml_dict(config_path)
    browser_raw = dict(raw.get("browser") or {})
    sites_raw = dict(browser_raw.get("sites") or {})

    entry: dict[str, object] = {
        "base_url": site.base_url,
        "login_url": site.login_url,
        "auth_mode": site.auth_mode,
    }
    if site.logged_in_url_prefix:
        entry["logged_in_url_prefix"] = site.logged_in_url_prefix
    if site.logged_in_selector:
        entry["logged_in_selector"] = site.logged_in_selector

    sites_raw[clean_id] = entry
    browser_raw["enabled"] = True
    browser_raw["sites"] = sites_raw
    raw["browser"] = browser_raw

    merged = (
        _deep_merge_dicts(_load_yaml_dict(root / "config.yaml"), raw)
        if config_path == local_path
        else raw
    )
    validated = BotConfig.model_validate(merged)
    _atomic_write_yaml(config_path, raw)
    return clean_id, validated.browser.sites[clean_id]


def remove_browser_site(base_dir: Path, site_id: str) -> bool:
    """Atomically remove a browser site entry from config.local.yaml / config.yaml."""
    clean_id = site_id.strip().lower()
    root = base_dir.resolve()
    removed = False
    for config_path in (root / "config.local.yaml", root / "config.yaml"):
        if not config_path.exists():
            continue
        raw = _load_yaml_dict(config_path)
        browser_raw = dict(raw.get("browser") or {})
        sites_raw = dict(browser_raw.get("sites") or {})
        if clean_id not in sites_raw:
            continue
        sites_raw.pop(clean_id)
        browser_raw["sites"] = sites_raw
        raw["browser"] = browser_raw
        BotConfig.model_validate(raw)
        _atomic_write_yaml(config_path, raw)
        removed = True
    return removed
