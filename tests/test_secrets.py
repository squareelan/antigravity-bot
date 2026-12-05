"""Unit tests for SecretStore protocol (InMemory and mocked Keychain)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from keyring.errors import KeyringError, PasswordDeleteError

from agy_bot.secrets import (
    KEYCHAIN_SERVICE,
    InMemorySecretStore,
    KeychainSecretStore,
    SecretKey,
    SecretStoreError,
)


def test_in_memory_secret_store_lifecycle() -> None:
    store = InMemorySecretStore()
    assert store.get(SecretKey.SLACK_BOT_TOKEN) is None
    assert store.status() == {
        SecretKey.SLACK_BOT_TOKEN: False,
        SecretKey.SLACK_APP_TOKEN: False,
        SecretKey.GMAIL_IMAP_APP_PASSWORD: False,
    }

    store.set(SecretKey.SLACK_BOT_TOKEN, "  xoxb-secret-123  ")
    assert store.get(SecretKey.SLACK_BOT_TOKEN) == "xoxb-secret-123"
    assert store.status()[SecretKey.SLACK_BOT_TOKEN] is True
    assert store.all_values() == ["xoxb-secret-123"]

    assert store.delete(SecretKey.SLACK_BOT_TOKEN) is True
    assert store.delete(SecretKey.SLACK_BOT_TOKEN) is False
    assert store.get(SecretKey.SLACK_BOT_TOKEN) is None


def test_secret_store_rejects_empty_values() -> None:
    store = InMemorySecretStore()
    with pytest.raises(ValueError, match="cannot be empty"):
        store.set(SecretKey.GMAIL_IMAP_APP_PASSWORD, "   ")


def test_keychain_secret_store_delegates_to_keyring() -> None:
    fake_backend: dict[tuple[str, str], str] = {}

    def fake_get(service: str, key: str) -> str | None:
        return fake_backend.get((service, key))

    def fake_set(service: str, key: str, value: str) -> None:
        fake_backend[(service, key)] = value

    def fake_delete(service: str, key: str) -> None:
        if (service, key) not in fake_backend:
            raise PasswordDeleteError("missing")
        del fake_backend[(service, key)]

    with (
        patch("agy_bot.secrets.keyring.get_password", side_effect=fake_get),
        patch("agy_bot.secrets.keyring.set_password", side_effect=fake_set),
        patch("agy_bot.secrets.keyring.delete_password", side_effect=fake_delete),
    ):
        store = KeychainSecretStore()
        assert store.service_name == KEYCHAIN_SERVICE

        store.set(SecretKey.SLACK_APP_TOKEN, "xapp-1-abc-xyz")
        assert store.get(SecretKey.SLACK_APP_TOKEN) == "xapp-1-abc-xyz"
        assert store.status()[SecretKey.SLACK_APP_TOKEN] is True
        assert store.all_values() == ["xapp-1-abc-xyz"]

        assert store.delete(SecretKey.SLACK_APP_TOKEN) is True
        assert store.delete(SecretKey.SLACK_APP_TOKEN) is False


def test_keychain_secret_store_wraps_keyring_errors() -> None:
    store = KeychainSecretStore()
    boom = MagicMock(side_effect=KeyringError("keychain locked"))
    with (
        patch("agy_bot.secrets.keyring.get_password", boom),
        pytest.raises(SecretStoreError, match="Failed reading secret"),
    ):
        store.get(SecretKey.SLACK_BOT_TOKEN)
