"""Secret storage. Passwords and OAuth tokens go to the OS keychain, never to SQLite or logs.

If no keychain is available (common on headless Linux), secrets go to an encrypted file in the
data directory instead, and a warning is shown. The file key sits beside it with 0600
permissions, so this fallback protects against casual reads and backups of the database, not
against someone who can read the whole data directory.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets as pysecrets
import threading
from pathlib import Path
from typing import Protocol

import keyring
import keyring.errors
from cryptography.fernet import Fernet, InvalidToken

from mailhub.domain.errors import SecretStoreError

log = logging.getLogger(__name__)

SERVICE = "mailhub"


class SecretStore(Protocol):
    kind: str

    def set(self, ref: str, value: str) -> None: ...

    def get(self, ref: str) -> str | None: ...

    def delete(self, ref: str) -> None: ...


def new_secret_ref() -> str:
    return "acct-" + pysecrets.token_hex(12)


# Windows Credential Manager holds at most 2560 bytes per entry (UTF-16, so ~1280 characters).
# OAuth token caches are larger, so long values are split over numbered entries.
CHUNK_SIZE = 1000
_CHUNKED = "mailhub-chunked:"


class KeyringSecretStore:
    kind = "keyring"

    def __init__(self, service: str = SERVICE, chunk_size: int = CHUNK_SIZE) -> None:
        self._service = service
        self._chunk = chunk_size

    def _get(self, name: str) -> str | None:
        value: str | None = keyring.get_password(self._service, name)
        return value

    def _delete(self, name: str) -> None:
        with contextlib.suppress(keyring.errors.PasswordDeleteError):  # already gone
            keyring.delete_password(self._service, name)

    def _chunks(self, head: str | None) -> int:
        if head is None or not head.startswith(_CHUNKED):
            return 0
        try:
            return int(head[len(_CHUNKED) :])
        except ValueError:
            return 0

    def set(self, ref: str, value: str) -> None:
        try:
            old = self._chunks(self._get(ref))
            if len(value) <= self._chunk and not value.startswith(_CHUNKED):
                keyring.set_password(self._service, ref, value)
                count = 0
            else:
                parts = [value[i : i + self._chunk] for i in range(0, len(value), self._chunk)]
                for i, part in enumerate(parts, 1):
                    keyring.set_password(self._service, f"{ref}#{i}", part)
                keyring.set_password(self._service, ref, f"{_CHUNKED}{len(parts)}")
                count = len(parts)
            for i in range(count + 1, old + 1):
                self._delete(f"{ref}#{i}")
        except keyring.errors.KeyringError as exc:
            raise SecretStoreError(f"could not save secret {ref}") from exc

    def get(self, ref: str) -> str | None:
        try:
            head = self._get(ref)
            n = self._chunks(head)
            if not n:
                return head
            parts = [self._get(f"{ref}#{i}") for i in range(1, n + 1)]
            if any(p is None for p in parts):
                raise SecretStoreError(f"secret {ref} is incomplete")
            return "".join(p or "" for p in parts)
        except keyring.errors.KeyringError as exc:
            raise SecretStoreError(f"could not read secret {ref}") from exc

    def delete(self, ref: str) -> None:
        try:
            n = self._chunks(self._get(ref))
            self._delete(ref)
            for i in range(1, n + 1):
                self._delete(f"{ref}#{i}")
        except keyring.errors.KeyringError as exc:
            raise SecretStoreError(f"could not delete secret {ref}") from exc


def _write_private(path: Path, data: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


class EncryptedFileSecretStore:
    kind = "encrypted_file"

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self._key_path = directory / "secrets.key"
        self._data_path = directory / "secrets.enc"
        self._lock = threading.Lock()
        if not self._key_path.exists():
            _write_private(self._key_path, Fernet.generate_key())
        self._fernet = Fernet(self._key_path.read_bytes())

    def _load(self) -> dict[str, str]:
        if not self._data_path.exists():
            return {}
        try:
            raw = self._fernet.decrypt(self._data_path.read_bytes())
        except InvalidToken as exc:
            raise SecretStoreError("secret file cannot be decrypted") from exc
        data: dict[str, str] = json.loads(raw)
        return data

    def _save(self, data: dict[str, str]) -> None:
        _write_private(self._data_path, self._fernet.encrypt(json.dumps(data).encode()))

    def set(self, ref: str, value: str) -> None:
        with self._lock:
            data = self._load()
            data[ref] = value
            self._save(data)

    def get(self, ref: str) -> str | None:
        with self._lock:
            return self._load().get(ref)

    def delete(self, ref: str) -> None:
        with self._lock:
            data = self._load()
            if data.pop(ref, None) is not None:
                self._save(data)


def keyring_usable() -> bool:
    """True if a real keychain backend is present and answers a probe."""
    backend = keyring.get_keyring()
    name = type(backend).__module__ + "." + type(backend).__name__
    if name.startswith("keyring.backends.fail") or "null" in name.lower():
        return False
    if getattr(backend, "priority", 1) <= 0:
        return False
    probe = "probe-" + pysecrets.token_hex(4)
    try:
        keyring.set_password(SERVICE, probe, "x")
        ok = keyring.get_password(SERVICE, probe) == "x"
        keyring.delete_password(SERVICE, probe)
        return ok
    except Exception:  # any backend failure means unusable
        return False


def open_secret_store(data_dir: Path) -> tuple[SecretStore, str | None]:
    """Return the best available store and a user-facing warning, if any."""
    if keyring_usable():
        return KeyringSecretStore(), None
    warning = (
        "No system keychain found. Account passwords and tokens are stored in an encrypted "
        "file in the mailhub data folder instead."
    )
    log.warning(warning)
    return EncryptedFileSecretStore(data_dir / "secrets"), warning
