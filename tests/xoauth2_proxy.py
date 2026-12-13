"""A small TCP proxy that puts SASL XOAUTH2 in front of GreenMail.

GreenMail 2.1.2 knows only LOGIN/PLAIN, so the proxy answers the XOAUTH2 exchange itself, checks
the exact SASL bytes (``user=...^Aauth=Bearer ...^A^A``), and logs in upstream with LOGIN (IMAP)
or AUTH PLAIN (SMTP), using the bearer token as the GreenMail password. Everything else is
passed through unchanged, so sync and send run against a real server.

``smtp_disabled=True`` answers SMTP XOAUTH2 like a Microsoft tenant with SMTP AUTH turned off
(``535 5.7.139``). A malformed or wrong token gets Microsoft-like failures (IMAP ``NO``; SMTP a
334 JSON challenge, then 535).
"""

from __future__ import annotations

import base64
import contextlib
import re
import socket
import threading
from dataclasses import dataclass, field
from typing import BinaryIO, Literal

_SASL = re.compile(rb"user=([^\x01]+)\x01auth=Bearer ([^\x01]+)\x01\x01")
_IMAP_AUTH = re.compile(rb"^(\S+) AUTHENTICATE XOAUTH2\r?\n$", re.IGNORECASE)
_SMTP_AUTH = re.compile(rb"^AUTH XOAUTH2 (\S+)\r?\n$", re.IGNORECASE)


def _quote(b: bytes) -> bytes:
    return b'"' + b.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'


@dataclass
class XOAuth2Proxy:
    upstream_port: int
    kind: Literal["imap", "smtp"]
    smtp_disabled: bool = False
    host: str = "127.0.0.1"
    port: int = 0
    seen: list[tuple[str, str]] = field(default_factory=list)  # (user, token) per AUTH
    raw: list[bytes] = field(default_factory=list)  # decoded SASL responses
    plain_logins: int = 0  # LOGIN / AUTH PLAIN|LOGIN sent by the client itself
    _listener: socket.socket | None = None
    _socks: set[socket.socket] = field(default_factory=set)
    _threads: list[threading.Thread] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _stopped: bool = False

    def start(self) -> XOAuth2Proxy:
        ls = socket.socket()
        ls.bind((self.host, 0))
        ls.listen(16)
        self._listener = ls
        self.port = ls.getsockname()[1]
        t = threading.Thread(target=self._accept, daemon=True)
        t.start()
        self._threads.append(t)
        return self

    def stop(self) -> None:
        self._stopped = True
        if self._listener is not None:
            with contextlib.suppress(OSError):
                self._listener.shutdown(socket.SHUT_RDWR)  # wakes the blocking accept()
            with contextlib.suppress(OSError):
                self._listener.close()
        with self._lock:
            socks = list(self._socks)
        for s in socks:
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)
        for t in self._threads:
            t.join(5)
        with self._lock:
            for s in self._socks:
                with contextlib.suppress(OSError):
                    s.close()
            self._socks.clear()

    def __enter__(self) -> XOAuth2Proxy:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.stop()

    def _accept(self) -> None:
        assert self._listener is not None
        while not self._stopped:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            try:
                up = socket.create_connection(("127.0.0.1", self.upstream_port), timeout=10)
            except OSError:
                client.close()
                continue
            up.settimeout(None)
            with self._lock:
                self._socks.update((client, up))
            for target in (self._pump_up, self._pump_down):
                t = threading.Thread(target=target, args=(client, up), daemon=True)
                t.start()
                self._threads.append(t)

    def _close(self, *socks: socket.socket) -> None:
        for s in socks:
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)

    def _pump_down(self, client: socket.socket, up: socket.socket) -> None:
        try:
            while True:
                data = up.recv(65536)
                if not data:
                    break
                client.sendall(data)
        except OSError:
            pass
        finally:
            self._close(client, up)

    def _pump_up(self, client: socket.socket, up: socket.socket) -> None:
        f = client.makefile("rb")
        try:
            while True:
                line = f.readline()
                if not line:
                    break
                if self.kind == "imap":
                    self._imap_line(line, f, client, up)
                else:
                    self._smtp_line(line, f, client, up)
        except OSError:
            pass
        finally:
            f.close()
            self._close(client, up)

    def _parse(self, b64: bytes) -> tuple[bytes, bytes] | None:
        try:
            decoded = base64.b64decode(b64, validate=True)
        except ValueError:
            return None
        self.raw.append(decoded)
        m = _SASL.fullmatch(decoded)
        if not m:
            return None
        self.seen.append((m.group(1).decode(), m.group(2).decode()))
        return m.group(1), m.group(2)

    def _imap_line(
        self, line: bytes, f: BinaryIO, client: socket.socket, up: socket.socket
    ) -> None:
        m = _IMAP_AUTH.match(line)
        if not m:
            if re.match(rb"^\S+ (LOGIN|AUTHENTICATE PLAIN)", line, re.IGNORECASE):
                self.plain_logins += 1
            up.sendall(line)
            return
        tag = m.group(1)
        client.sendall(b"+ \r\n")
        parsed = self._parse(f.readline().strip())
        if parsed is None:
            client.sendall(tag + b" NO AUTHENTICATE failed.\r\n")
            return
        user, token = parsed
        up.sendall(tag + b" LOGIN " + _quote(user) + b" " + _quote(token) + b"\r\n")

    def _smtp_line(
        self, line: bytes, f: BinaryIO, client: socket.socket, up: socket.socket
    ) -> None:
        m = _SMTP_AUTH.match(line)
        if not m:
            if re.match(rb"^AUTH (PLAIN|LOGIN)", line, re.IGNORECASE):
                self.plain_logins += 1
            up.sendall(line)
            return
        parsed = self._parse(m.group(1))
        if self.smtp_disabled:
            client.sendall(
                b"535 5.7.139 Authentication unsuccessful, SmtpClientAuthentication is "
                b"disabled for the Tenant. Visit https://aka.ms/smtp_auth_disabled\r\n"
            )
            return
        if parsed is None:
            client.sendall(b"334 " + base64.b64encode(b'{"status":"401"}') + b"\r\n")
            f.readline()  # the client's empty answer
            client.sendall(b"535 5.7.3 Authentication unsuccessful\r\n")
            return
        user, token = parsed
        plain = base64.b64encode(b"\0" + user + b"\0" + token)
        up.sendall(b"AUTH PLAIN " + plain + b"\r\n")
