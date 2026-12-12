"""T-SEC-01: keychain unavailable -> encrypted-file fallback; secrets never in SQLite or logs."""

from __future__ import annotations

import logging
from pathlib import Path

import keyring
import pytest
from keyring.backends import fail

from mailhub.security import secrets as sec
from mailhub.security.secrets import EncryptedFileSecretStore, KeyringSecretStore, open_secret_store

SECRET = "hunter2-SuperSecret-π"


@pytest.fixture
def no_keychain():  # type: ignore[no-untyped-def]
    previous = keyring.get_keyring()
    keyring.set_keyring(fail.Keyring())
    yield
    keyring.set_keyring(previous)


def test_t_sec_01_fallback_when_keychain_missing(
    no_keychain: None, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    store, warning = open_secret_store(tmp_path)
    assert isinstance(store, EncryptedFileSecretStore)
    assert warning and "encrypted file" in warning
    store.set("acct-1", SECRET)
    assert store.get("acct-1") == SECRET

    # Ciphertext only on disk; nothing readable in any file or the log.
    for f in tmp_path.rglob("*"):
        if f.is_file():
            assert SECRET.encode() not in f.read_bytes()
    assert SECRET not in caplog.text


def test_t_sec_01_secret_absent_from_database(app, browser, settings) -> None:  # type: ignore[no-untyped-def]
    store = app.state.mh.secrets
    store.set("acct-x", SECRET)
    raw = settings.db_path.read_bytes()
    wal = settings.db_path.with_name(settings.db_path.name + "-wal")
    raw += wal.read_bytes() if wal.exists() else b""
    assert SECRET.encode() not in raw


def test_encrypted_store_persists_and_deletes(tmp_path: Path) -> None:
    s1 = EncryptedFileSecretStore(tmp_path)
    s1.set("a", "1")
    s1.set("b", "2")
    s2 = EncryptedFileSecretStore(tmp_path)  # reopen
    assert s2.get("a") == "1"
    s2.delete("a")
    s2.delete("missing")
    assert EncryptedFileSecretStore(tmp_path).get("a") is None
    if hasattr((tmp_path / "secrets.key"), "stat"):
        import os

        if os.name == "posix":
            assert (tmp_path / "secrets.key").stat().st_mode & 0o077 == 0


def test_keyring_store_used_when_available(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sec, "keyring_usable", lambda: True)
    store, warning = open_secret_store(tmp_path)
    assert isinstance(store, KeyringSecretStore) and warning is None
