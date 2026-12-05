"""Safe macOS Keychain-backed secret storage (zero plaintext secrets on disk)."""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

KEYCHAIN_SERVICE = "com.antigravity.bot"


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


class InMemorySecretStore:
    """In-memory SecretStore implementation for deterministic unit tests."""

    def __init__(self, initial: dict[SecretKey, str] | None = None) -> None:
        self._data: dict[SecretKey, str] = {}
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
        return list(self._data.values())
