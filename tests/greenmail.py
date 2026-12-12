"""Run GreenMail (a test IMAP/SMTP server) from its standalone jar, so integration tests need
only Java, not Docker. Set GREENMAIL_EXTERNAL=1 to use an already running server (e.g. the
docker-compose one) and MAILHUB_REQUIRE_GREENMAIL=1 to fail instead of skip without Java."""

from __future__ import annotations

import contextlib
import imaplib
import json
import os
import shutil
import smtplib
import socket
import subprocess
import time
import urllib.request
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest

from mailhub.providers.imap_smtp.config import ImapSmtpConfig

VERSION = "2.1.2"
JAR_URL = (
    "https://repo1.maven.org/maven2/com/icegreen/greenmail-standalone/"
    f"{VERSION}/greenmail-standalone-{VERSION}.jar"
)
HOST = "127.0.0.1"
SMTP_PORT, IMAP_PORT, API_PORT = 3025, 3143, 8080


def _jar_path() -> Path:
    env = os.environ.get("GREENMAIL_JAR")
    if env:
        return Path(env)
    cache = Path(os.environ.get("MAILHUB_TEST_CACHE", Path.home() / ".cache" / "mailhub-tests"))
    cache.mkdir(parents=True, exist_ok=True)
    jar = cache / f"greenmail-standalone-{VERSION}.jar"
    if not jar.exists():
        tmp = jar.with_suffix(".part")
        with urllib.request.urlopen(JAR_URL, timeout=120) as r, tmp.open("wb") as fh:  # noqa: S310
            shutil.copyfileobj(r, fh)
        tmp.replace(jar)
    return jar


def _ready(timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with contextlib.suppress(Exception):
            url = f"http://{HOST}:{API_PORT}/api/service/readiness"
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        time.sleep(0.3)
    return False


@dataclass(frozen=True)
class Mailbox:
    email: str
    login: str
    password: str

    def config(self, **overrides: object) -> ImapSmtpConfig:
        base: dict[str, object] = {
            "email": self.email,
            "username": self.login,
            "imap_host": HOST,
            "imap_port": IMAP_PORT,
            "imap_security": "none",
            "smtp_host": HOST,
            "smtp_port": SMTP_PORT,
            "smtp_security": "none",
            "timeout": 10.0,
        }
        base.update(overrides)
        return ImapSmtpConfig(**base)  # type: ignore[arg-type]


class GreenMail:
    def new_mailbox(self) -> Mailbox:
        login = "u" + uuid.uuid4().hex[:10]
        box = Mailbox(f"{login}@local.test", login, "pw-" + uuid.uuid4().hex[:8])
        body = json.dumps({"email": box.email, "login": box.login, "password": box.password})
        req = urllib.request.Request(
            f"http://{HOST}:{API_PORT}/api/user",
            data=body.encode(),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310
            assert r.status == 200
        return box

    @contextlib.contextmanager
    def imap(self, box: Mailbox) -> Iterator[imaplib.IMAP4]:
        conn = imaplib.IMAP4(HOST, IMAP_PORT, timeout=10)
        conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # no 40 ms APPEND stalls
        conn.login(box.login, box.password)
        try:
            yield conn
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

    def append(
        self,
        box: Mailbox,
        raw: bytes,
        *,
        folder: str = "INBOX",
        when: datetime | None = None,
        flags: str = "",
    ) -> None:
        with self.imap(box) as c:
            self._append(c, folder, raw, when, flags)

    @staticmethod
    def _append(
        c: imaplib.IMAP4, folder: str, raw: bytes, when: datetime | None, flags: str
    ) -> None:
        c.create(f'"{folder}"')
        stamp = imaplib.Time2Internaldate(when) if when else None
        typ, data = c.append(f'"{folder}"', flags or None, stamp, raw)
        assert typ == "OK", data

    def append_many(
        self, box: Mailbox, items: list[tuple[bytes, datetime]], folder: str = "INBOX"
    ) -> None:
        with self.imap(box) as c:
            for raw, when in items:
                self._append(c, folder, raw, when, "")

    def deliver(self, to: str, raw: bytes, sender: str = "ext@remote.test") -> None:
        with smtplib.SMTP(HOST, SMTP_PORT, local_hostname="[127.0.0.1]", timeout=10) as s:
            s.sendmail(sender, [to], raw)

    def count(self, box: Mailbox, folder: str = "INBOX") -> int:
        with self.imap(box) as c:
            typ, data = c.select(f'"{folder}"', readonly=True)
            return int(data[0]) if typ == "OK" else 0

    def fetch_all(self, box: Mailbox, folder: str = "INBOX") -> list[bytes]:
        with self.imap(box) as c:
            c.select(f'"{folder}"', readonly=True)
            _, data = c.uid("SEARCH", "ALL")
            out = []
            for uid in (data[0] or b"").split():
                _, d = c.uid("FETCH", uid, "(BODY.PEEK[])")
                out.extend(bytes(x[1]) for x in d if isinstance(x, tuple))
            return out


def start_greenmail() -> Iterator[GreenMail]:
    if os.environ.get("GREENMAIL_EXTERNAL"):
        if not _ready(10):
            pytest.fail("GREENMAIL_EXTERNAL set but no GreenMail is answering")
        yield GreenMail()
        return
    java = shutil.which("java")
    if java is None:
        if os.environ.get("MAILHUB_REQUIRE_GREENMAIL"):
            pytest.fail("Java not found; GreenMail integration tests are required here")
        pytest.skip("Java not found: GreenMail integration tests skipped")
    if _ready(0.5):  # one already running (e.g. a previous session)
        yield GreenMail()
        return
    proc = subprocess.Popen(  # noqa: S603
        [
            java,
            f"-Dgreenmail.hostname={HOST}",
            "-Dgreenmail.setup.test.smtp",
            "-Dgreenmail.setup.test.imap",
            f"-Dgreenmail.api.port={API_PORT}",
            "-jar",
            str(_jar_path()),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        if not _ready(60):
            pytest.fail("GreenMail did not start")
        yield GreenMail()
    finally:
        proc.terminate()
        with contextlib.suppress(Exception):
            proc.wait(10)
