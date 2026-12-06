"""Safe macOS Keychain-backed secret storage (zero plaintext secrets on disk)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

KEYCHAIN_SERVICE = "com.antigravity.bot"
_SITE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def validate_site_id(site_id: str) -> str:
    cleaned = site_id.strip().lower()
    if not _SITE_ID_RE.match(cleaned):
        raise ValueError(
            f"Invalid site_id {site_id!r}: must match ^[a-z0-9][a-z0-9_-]{{0,47}}$"
        )
    return cleaned


@dataclass(frozen=True)
class SiteCredentials:
    """Per-site login credentials loaded from macOS Keychain (password redacted in repr)."""

    username: str
    password: str

    def __repr__(self) -> str:
        return f"SiteCredentials(username={self.username!r}, password='[REDACTED]')"


class SecretKey(StrEnum):
    SLACK_BOT_TOKEN = "slack_bot_token"
    SLACK_APP_TOKEN = "slack_app_token"
    GMAIL_IMAP_APP_PASSWORD = "gmail_imap_app_password"


class SecretStoreError(RuntimeError):
    """Raised when the underlying secret store fails."""


class SecretStore(Protocol):
    """Protocol for secret storage backends."""

    def get(self, key: SecretKey) -> str | None: ...

    def set(self, key: SecretKey, value: str) -> None: ...

    def delete(self, key: SecretKey) -> bool: ...

    def status(self) -> dict[SecretKey, bool]: ...

    def all_values(self) -> list[str]: ...

    def get_site_credentials(self, site_id: str) -> SiteCredentials | None: ...

    def set_site_credentials(self, site_id: str, username: str, password: str) -> None: ...

    def delete_site_credentials(self, site_id: str) -> bool: ...

    def has_site_credentials(self, site_id: str) -> bool: ...


class KeychainSecretStore:
    """Stores gateway secrets encrypted in macOS Keychain via keyring."""

    def __init__(self, service_name: str = KEYCHAIN_SERVICE) -> None:
        self.service_name = service_name

    def get(self, key: SecretKey) -> str | None:
        try:
            value = keyring.get_password(self.service_name, key.value)
        except KeyringError as exc:
            raise SecretStoreError(f"Failed reading secret {key.value!r} from Keychain") from exc
        if value is None or not value.strip():
            return None
        return value.strip()

    def set(self, key: SecretKey, value: str) -> None:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError(f"Secret value for {key.value!r} cannot be empty")
        try:
            keyring.set_password(self.service_name, key.value, cleaned)
        except KeyringError as exc:
            raise SecretStoreError(f"Failed storing secret {key.value!r} in Keychain") from exc

    def delete(self, key: SecretKey) -> bool:
        try:
            keyring.delete_password(self.service_name, key.value)
            return True
        except PasswordDeleteError:
            return False
        except KeyringError as exc:
            raise SecretStoreError(f"Failed deleting secret {key.value!r} from Keychain") from exc

    def status(self) -> dict[SecretKey, bool]:
        return {key: self.get(key) is not None for key in SecretKey}

    def all_values(self) -> list[str]:
        values: list[str] = []
        for key in SecretKey:
            val = self.get(key)
            if val:
                values.append(val)
        return values

    @staticmethod
    def _site_keys(site_id: str) -> tuple[str, str]:
        sid = validate_site_id(site_id)
        return f"site:{sid}:username", f"site:{sid}:password"

    def get_site_credentials(self, site_id: str) -> SiteCredentials | None:
        user_key, pass_key = self._site_keys(site_id)
        try:
            username = keyring.get_password(self.service_name, user_key)
            password = keyring.get_password(self.service_name, pass_key)
        except KeyringError as exc:
            raise SecretStoreError(
                f"Failed reading credentials for site {site_id!r} from Keychain"
            ) from exc
        if not username or not username.strip() or not password or not password.strip():
            return None
        return SiteCredentials(username=username.strip(), password=password.strip())

    def set_site_credentials(self, site_id: str, username: str, password: str) -> None:
        user_key, pass_key = self._site_keys(site_id)
        clean_user = username.strip()
        clean_pass = password.strip()
        if not clean_user or not clean_pass:
            raise ValueError("Site username and password cannot be empty")
        try:
            keyring.set_password(self.service_name, user_key, clean_user)
            keyring.set_password(self.service_name, pass_key, clean_pass)
        except KeyringError as exc:
            raise SecretStoreError(
                f"Failed storing credentials for site {site_id!r} in Keychain"
            ) from exc

    def delete_site_credentials(self, site_id: str) -> bool:
        user_key, pass_key = self._site_keys(site_id)
        removed = False
        for k in (user_key, pass_key):
            try:
                keyring.delete_password(self.service_name, k)
                removed = True
            except PasswordDeleteError:
                continue
            except KeyringError as exc:
                raise SecretStoreError(
                    f"Failed deleting credentials for site {site_id!r} from Keychain"
                ) from exc
        return removed

    def has_site_credentials(self, site_id: str) -> bool:
        return self.get_site_credentials(site_id) is not None


class InMemorySecretStore:
    """In-memory SecretStore implementation for deterministic unit tests."""

    def __init__(self, initial: dict[SecretKey, str] | None = None) -> None:
        self._data: dict[SecretKey, str] = {}
        self._sites: dict[str, SiteCredentials] = {}
        if initial:
            for key, value in initial.items():
                self.set(key, value)

    def get(self, key: SecretKey) -> str | None:
        return self._data.get(key)

    def set(self, key: SecretKey, value: str) -> None:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError(f"Secret value for {key.value!r} cannot be empty")
        self._data[key] = cleaned

    def delete(self, key: SecretKey) -> bool:
        return self._data.pop(key, None) is not None

    def status(self) -> dict[SecretKey, bool]:
        return {key: key in self._data for key in SecretKey}

    def all_values(self) -> list[str]:
        values = list(self._data.values())
        values.extend(creds.password for creds in self._sites.values())
        return values

    def get_site_credentials(self, site_id: str) -> SiteCredentials | None:
        return self._sites.get(validate_site_id(site_id))

    def set_site_credentials(self, site_id: str, username: str, password: str) -> None:
        sid = validate_site_id(site_id)
        clean_user = username.strip()
        clean_pass = password.strip()
        if not clean_user or not clean_pass:
            raise ValueError("Site username and password cannot be empty")
        self._sites[sid] = SiteCredentials(username=clean_user, password=clean_pass)

    def delete_site_credentials(self, site_id: str) -> bool:
        return self._sites.pop(validate_site_id(site_id), None) is not None

    def has_site_credentials(self, site_id: str) -> bool:
        return validate_site_id(site_id) in self._sites
