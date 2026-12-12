"""KeyringSecretStore against an in-memory keyring backend, and keychain detection."""

from __future__ import annotations

from collections.abc import Iterator

import keyring
import keyring.errors
import pytest
from keyring.backend import KeyringBackend
from keyring.backends import fail

from mailhub.domain.errors import SecretStoreError
from mailhub.security.secrets import KeyringSecretStore, keyring_usable, new_secret_ref


class MemoryKeyring(KeyringBackend):
    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        super().__init__()
        self.data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.data:
            raise keyring.errors.PasswordDeleteError("missing")
        del self.data[(service, username)]


class BrokenKeyring(MemoryKeyring):
    def set_password(self, service: str, username: str, password: str) -> None:
        raise keyring.errors.KeyringLocked("locked")

    def get_password(self, service: str, username: str) -> str | None:
        raise keyring.errors.KeyringLocked("locked")


@pytest.fixture
def use_backend() -> Iterator[object]:
    previous = keyring.get_keyring()

    def _set(b: KeyringBackend) -> KeyringBackend:
        keyring.set_keyring(b)
        return b

    yield _set
    keyring.set_keyring(previous)


def test_keyring_round_trip(use_backend) -> None:  # type: ignore[no-untyped-def]
    use_backend(MemoryKeyring())
    store = KeyringSecretStore()
    ref = new_secret_ref()
    store.set(ref, "s3cret")
    assert store.get(ref) == "s3cret"
    store.delete(ref)
    store.delete(ref)  # idempotent
    assert store.get(ref) is None
    assert keyring_usable()


def test_keyring_errors_wrapped(use_backend) -> None:  # type: ignore[no-untyped-def]
    use_backend(BrokenKeyring())
    store = KeyringSecretStore()
    with pytest.raises(SecretStoreError):
        store.set("a", "b")
    with pytest.raises(SecretStoreError):
        store.get("a")
    assert not keyring_usable()


def test_fail_backend_not_usable(use_backend) -> None:  # type: ignore[no-untyped-def]
    use_backend(fail.Keyring())
    assert not keyring_usable()


def test_secret_refs_unique() -> None:
    assert len({new_secret_ref() for _ in range(100)}) == 100
