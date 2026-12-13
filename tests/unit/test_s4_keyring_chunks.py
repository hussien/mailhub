"""OAuth token caches are larger than one Windows Credential Manager entry (2560 bytes), so the
keychain store splits long values over numbered entries (T-ACC-01, Microsoft sign-in)."""

from __future__ import annotations

from mailhub.security.secrets import CHUNK_SIZE, KeyringSecretStore
from tests.unit.test_keyring_store import MemoryKeyring, use_backend

__all__ = ["use_backend"]


def test_t_acc_01_ms_long_secret_split_and_joined(use_backend) -> None:  # type: ignore[no-untyped-def]
    backend = use_backend(MemoryKeyring())
    store = KeyringSecretStore()
    big = "x" * (CHUNK_SIZE * 3 + 7)
    store.set("acct-1", big)
    assert store.get("acct-1") == big
    assert all(len(v) <= CHUNK_SIZE for v in backend.data.values())
    assert len(backend.data) == 5  # head + 4 parts

    store.set("acct-1", "y" * (CHUNK_SIZE + 1))  # shorter: stale parts removed
    assert store.get("acct-1") == "y" * (CHUNK_SIZE + 1)
    assert len(backend.data) == 3

    store.set("acct-1", "short")  # back to one entry
    assert store.get("acct-1") == "short" and len(backend.data) == 1

    store.set("acct-1", big)
    store.delete("acct-1")
    assert backend.data == {} and store.get("acct-1") is None


def test_t_acc_01_ms_missing_part_is_an_error(use_backend) -> None:  # type: ignore[no-untyped-def]
    import pytest

    from mailhub.domain.errors import SecretStoreError

    backend = use_backend(MemoryKeyring())
    store = KeyringSecretStore()
    store.set("acct-2", "z" * (CHUNK_SIZE * 2))
    del backend.data[("mailhub", "acct-2#2")]
    with pytest.raises(SecretStoreError):
        store.get("acct-2")
    # A value that merely looks like the marker is stored safely too.
    store.set("acct-3", "mailhub-chunked:2")
    assert store.get("acct-3") == "mailhub-chunked:2"
