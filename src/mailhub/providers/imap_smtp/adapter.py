"""IMAP/SMTP adapter. Blocking stdlib clients run in worker threads behind a 2-connection pool.

Sync uses UID ranges: an initial newest-first pass over the sync window in pages, then
incremental passes that fetch UIDs above the high-water mark plus a FLAGS snapshot of the
known range (to see flag changes and deletions). Remote ids are ``"<UIDVALIDITY>:<UID>"`` so a
UIDVALIDITY change is detected and handled as a folder reset (T-SYNC-06).
"""

from __future__ import annotations

import asyncio
import contextlib
import imaplib
import re
import smtplib
import socket
import ssl
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, TypeVar

from mailhub.domain.errors import (
    AuthExpired,
    MailhubError,
    NotFound,
    ProviderUnavailable,
    Rejected,
    ValidationError,
)
from mailhub.domain.microsoft import IMAP_REFUSED, explain_smtp_error
from mailhub.domain.search_query import ServerQuery
from mailhub.providers.base import (
    ChangeHint,
    ChangeSet,
    MailOperation,
    OutgoingMessage,
    RemoteFolder,
    RemoteMessage,
)
from mailhub.providers.imap_smtp.config import ImapSmtpConfig, sign_in_hint

T = TypeVar("T")
PAGE_SIZE = 500
MAX_CONNECTIONS = 2
POLL_INTERVAL = 30.0
IDLE_CHUNK = 25 * 60.0

_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.+)$')
_META_RE = re.compile(rb"UID (\d+)")
_FLAGS_RE = re.compile(rb"FLAGS \(([^)]*)\)")
_DATE_RE = re.compile(rb'INTERNALDATE "([^"]+)"')
_SIZE_RE = re.compile(rb"RFC822\.SIZE (\d+)")
_ROLE_BY_FLAG = {
    b"\\sent": "sent",
    b"\\drafts": "drafts",
    b"\\trash": "trash",
    b"\\junk": "junk",
    b"\\archive": "archive",
}
_ROLE_BY_NAME = {
    "inbox": "inbox",
    "sent": "sent",
    "sent items": "sent",
    "sent mail": "sent",
    "drafts": "drafts",
    "trash": "trash",
    "deleted items": "trash",
    "junk": "junk",
    "spam": "junk",
    "archive": "archive",
}
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
Sleeper = Callable[[float], Awaitable[None]]


class TokenSource(Protocol):
    """Gives a valid OAuth access token. Blocking (runs in worker threads). Raises AuthExpired
    when the user must sign in again, ProviderUnavailable when the token service is down."""

    def access_token(self) -> str: ...


# A password (LOGIN) or a token source (SASL XOAUTH2).
Credential = str | TokenSource


def xoauth2_bytes(user: str, token: str) -> bytes:
    """The SASL XOAUTH2 initial client response, before base64."""
    return f"user={user}\x01auth=Bearer {token}\x01\x01".encode()


def _xoauth2_smtp(server: smtplib.SMTP, user: str, token: str) -> None:
    """``AUTH XOAUTH2 <base64>``. On failure the server sends a 334 challenge (a JSON error);
    the client answers with an empty line and gets the final 5xx."""

    def authobject(challenge: bytes | None = None) -> str:
        return "" if challenge is not None else xoauth2_bytes(user, token).decode()

    server.auth("XOAUTH2", authobject, initial_response_ok=True)


def imap_date(d: datetime) -> str:
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"


def split_remote_id(remote_id: str) -> tuple[int, int]:
    validity, uid = remote_id.split(":", 1)
    return int(validity), int(uid)


def _quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(raw: bytes) -> str:
    s = raw.decode("utf-8", "replace").strip()
    if s.startswith('"') and s.endswith('"'):
        s = s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return s


# EHLO name. Passing one avoids smtplib's socket.getfqdn(), a reverse DNS lookup that can
# stall for 30+ seconds on macOS. An address literal is what mail clients usually send.
EHLO_NAME = "[127.0.0.1]"


def open_smtp(c: ImapSmtpConfig, credential: Credential) -> smtplib.SMTP:
    """Connect, secure and log in. The caller closes the returned connection."""
    token = None if isinstance(credential, str) else credential.access_token()
    server: smtplib.SMTP
    if c.smtp_security == "ssl":
        server = smtplib.SMTP_SSL(
            c.smtp_host,
            c.smtp_port,
            local_hostname=EHLO_NAME,
            timeout=c.timeout,
            context=ssl.create_default_context(),
        )
    else:
        server = smtplib.SMTP(c.smtp_host, c.smtp_port, local_hostname=EHLO_NAME, timeout=c.timeout)
    try:
        if c.smtp_security == "starttls":
            server.starttls(context=ssl.create_default_context())
        server.ehlo()
        if token is not None:
            _xoauth2_smtp(server, c.username, token)
        elif server.has_extn("auth"):
            assert isinstance(credential, str)
            server.login(c.username, credential)
    except BaseException:
        with contextlib.suppress(Exception):
            server.close()
        raise
    return server


class ConnectionPool:
    """At most ``size`` live IMAP connections per account (T-SYNC-12)."""

    def __init__(self, factory: Callable[[], imaplib.IMAP4], size: int = MAX_CONNECTIONS) -> None:
        self._factory = factory
        self._sem = threading.BoundedSemaphore(size)
        self._idle: list[imaplib.IMAP4] = []
        self._all: set[imaplib.IMAP4] = set()
        self._lock = threading.Lock()
        self._live = 0
        self._closed = False
        self.max_live = 0
        self.opened = 0

    @contextlib.contextmanager
    def connection(self) -> Iterator[imaplib.IMAP4]:
        if self._closed:
            raise ProviderUnavailable("connection pool is closed")
        self._sem.acquire()
        conn: imaplib.IMAP4 | None = None
        try:
            with self._lock:
                conn = self._idle.pop() if self._idle else None
            if conn is None:
                conn = self._factory()
                with self._lock:
                    self._all.add(conn)
                    self._live += 1
                    self.opened += 1
                    self.max_live = max(self.max_live, self._live)
            yield conn
        except (imaplib.IMAP4.abort, OSError):
            if conn is not None:
                self._discard(conn)
                conn = None
            raise
        finally:
            if conn is not None:
                with self._lock:
                    closed = self._closed
                    if not closed:
                        self._idle.append(conn)
                if closed:  # pool closed while this connection was in use
                    self._discard(conn)
            self._sem.release()

    def _discard(self, conn: imaplib.IMAP4) -> None:
        with contextlib.suppress(Exception):
            conn.shutdown()
        with self._lock:
            if conn in self._all:
                self._all.discard(conn)
                self._live -= 1

    def close_all(self) -> None:
        """Close every connection. Ones in use (e.g. blocked in IDLE) get their socket shut down,
        which ends the blocking read at once instead of waiting for the IDLE timeout."""
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, []
            busy = [c for c in self._all if c not in idle]
        for c in idle:
            with contextlib.suppress(Exception):
                c.logout()
            with self._lock:
                if c in self._all:
                    self._all.discard(c)
                    self._live -= 1
        for c in busy:
            with contextlib.suppress(Exception):
                c.sock.shutdown(socket.SHUT_RDWR)


def _map_errors(exc: BaseException, *, during_login: bool = False) -> MailhubError:
    if isinstance(exc, MailhubError):
        return exc
    if (
        during_login
        and isinstance(exc, imaplib.IMAP4.error)
        and not isinstance(exc, imaplib.IMAP4.abort)
    ):
        return AuthExpired(f"login rejected: {exc}")
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        problem = explain_smtp_error(exc.smtp_code, exc.smtp_error)
        if problem is not None:  # e.g. SMTP AUTH turned off by the tenant: signing in won't help
            return Rejected(f"{problem.title} {problem.message}")
        return AuthExpired(f"SMTP login rejected: {exc.smtp_code}")
    if isinstance(exc, smtplib.SMTPRecipientsRefused | smtplib.SMTPSenderRefused):
        return Rejected(f"server refused the message: {exc}")
    if isinstance(exc, smtplib.SMTPResponseException) and 500 <= exc.smtp_code < 600:
        return Rejected(f"SMTP {exc.smtp_code}: {exc.smtp_error!r}")
    if isinstance(exc, OSError | imaplib.IMAP4.abort | smtplib.SMTPException | EOFError):
        return ProviderUnavailable(f"{type(exc).__name__}: {exc}")
    if isinstance(exc, imaplib.IMAP4.error):
        return Rejected(str(exc))
    return ProviderUnavailable(f"{type(exc).__name__}: {exc}")


class ImapSmtpProvider:
    def __init__(
        self,
        config: ImapSmtpConfig,
        credential: Credential,
        *,
        sleeper: Sleeper = asyncio.sleep,
        poll_interval: float = POLL_INTERVAL,
        idle_chunk: float = IDLE_CHUNK,
        page_size: int = PAGE_SIZE,
    ) -> None:
        self.config = config
        self._credential = credential
        self._sleep = sleeper
        self.poll_interval = poll_interval
        self.idle_chunk = idle_chunk
        self.page_size = page_size
        self.pool = ConnectionPool(self._open)
        self.capabilities: frozenset[str] = frozenset()
        self.header_fetches = 0  # counted for tests: unchanged messages are never refetched
        self._folders: list[RemoteFolder] | None = None

    # -- connections -------------------------------------------------------------------------

    def _open(self) -> imaplib.IMAP4:
        c = self.config
        cred = self._credential
        # A fresh token per new connection (cached by the token source until near expiry).
        token = None if isinstance(cred, str) else cred.access_token()
        try:
            conn: imaplib.IMAP4
            if c.imap_security == "ssl":
                conn = imaplib.IMAP4_SSL(
                    c.imap_host,
                    c.imap_port,
                    ssl_context=ssl.create_default_context(),
                    timeout=c.timeout,
                )
            else:
                conn = imaplib.IMAP4(c.imap_host, c.imap_port, timeout=c.timeout)
                if c.imap_security == "starttls":
                    conn.starttls(ssl.create_default_context())
        except Exception as exc:
            raise _map_errors(exc) from exc
        with contextlib.suppress(OSError):  # avoid Nagle + delayed-ACK stalls on literals
            conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            if token is not None:
                sasl = xoauth2_bytes(c.username, token)
                conn.authenticate("XOAUTH2", lambda _: sasl)
            else:
                assert isinstance(cred, str)
                conn.login(c.username, cred)
        except Exception as exc:
            with contextlib.suppress(Exception):
                conn.shutdown()
            raise _map_errors(exc, during_login=True) from exc
        self.capabilities = frozenset(x.upper() for x in conn.capabilities)
        return conn

    async def _run(self, fn: Callable[[imaplib.IMAP4], T]) -> T:
        def call() -> T:
            try:
                with self.pool.connection() as conn:
                    return fn(conn)
            except (imaplib.IMAP4.abort, ConnectionError):
                # A pooled connection can be dropped by the server between uses (idle timeout,
                # selected folder deleted elsewhere). Linux reports this as an IMAP abort,
                # Windows as ConnectionAbortedError. Retry once on a fresh connection.
                with self.pool.connection() as conn:
                    return fn(conn)

        try:
            return await asyncio.to_thread(call)
        except MailhubError:
            raise
        except Exception as exc:
            raise _map_errors(exc) from exc

    async def connect(self) -> None:
        await self._run(lambda conn: conn.noop())

    async def close(self) -> None:
        await asyncio.to_thread(self.pool.close_all)

    # -- folders -----------------------------------------------------------------------------

    async def list_folders(self) -> list[RemoteFolder]:
        def run(conn: imaplib.IMAP4) -> list[RemoteFolder]:
            typ, data = conn.list()
            if typ != "OK":
                raise ProviderUnavailable("LIST failed")
            out = []
            for line in data:
                if not isinstance(line, bytes):
                    continue
                m = _LIST_RE.match(line)
                if not m:
                    continue
                flags = m.group("flags").lower().split()
                if b"\\noselect" in flags or b"\\nonexistent" in flags:
                    continue
                name = _unquote(m.group("name"))
                role = next((_ROLE_BY_FLAG[f] for f in flags if f in _ROLE_BY_FLAG), None)
                if role is None:
                    leaf = name.split("/")[-1].split(".")[-1].lower()
                    role = "inbox" if name.upper() == "INBOX" else _ROLE_BY_NAME.get(leaf)
                out.append(RemoteFolder(remote_id=name, name=name, role=role))
            return out

        self._folders = await self._run(run)
        return self._folders

    def _select(self, conn: imaplib.IMAP4, folder: str, readonly: bool) -> int:
        typ, _ = conn.select(_quote(folder), readonly=readonly)
        if typ != "OK":
            raise NotFound(f"folder {folder!r} not found")
        _, validity = conn.response("UIDVALIDITY")
        if not validity or validity[0] is None:
            raise ProviderUnavailable("server did not report UIDVALIDITY")
        return int(validity[0])

    # -- sync --------------------------------------------------------------------------------

    def _search(self, conn: imaplib.IMAP4, *criteria: str) -> list[int]:
        typ, data = conn.uid("SEARCH", *criteria)
        if typ != "OK":
            raise ProviderUnavailable(f"SEARCH failed: {data!r}")
        raw = b" ".join(d for d in data if isinstance(d, bytes))
        return sorted({int(x) for x in raw.split()})

    def _fetch_headers(
        self, conn: imaplib.IMAP4, validity: int, uids: list[int]
    ) -> list[RemoteMessage]:
        if not uids:
            return []
        self.header_fetches += len(uids)
        typ, data = conn.uid(
            "FETCH",
            ",".join(str(u) for u in uids),
            "(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER])",
        )
        if typ != "OK":
            raise ProviderUnavailable(f"FETCH failed: {data!r}")
        out = []
        for item in data:
            if not isinstance(item, tuple):
                continue
            meta, body = item[0], item[1]
            m = _META_RE.search(meta)
            if not m:
                continue
            flags = _FLAGS_RE.search(meta)
            date_m = _DATE_RE.search(meta)
            size_m = _SIZE_RE.search(meta)
            internal: datetime | None = None
            if date_m:
                with contextlib.suppress(Exception):
                    t = imaplib.Internaldate2tuple(b'INTERNALDATE "' + date_m.group(1) + b'"')
                    if t:
                        internal = datetime(*t[:6], tzinfo=UTC)
            out.append(
                RemoteMessage(
                    remote_id=f"{validity}:{int(m.group(1))}",
                    header_bytes=body,
                    flags=frozenset(flags.group(1).decode().split()) if flags else frozenset(),
                    internal_date=internal,
                    size=int(size_m.group(1)) if size_m else 0,
                )
            )
        return out

    def _fetch_flags(
        self, conn: imaplib.IMAP4, validity: int, lo: int, hi: int
    ) -> dict[str, frozenset[str]]:
        typ, data = conn.uid("FETCH", f"{lo}:{hi}", "(UID FLAGS)")
        if typ != "OK":
            raise ProviderUnavailable(f"FETCH FLAGS failed: {data!r}")
        out: dict[str, frozenset[str]] = {}
        for item in data:
            meta = item[0] if isinstance(item, tuple) else item
            if not isinstance(meta, bytes):
                continue
            m = _META_RE.search(meta)
            f = _FLAGS_RE.search(meta)
            if m:
                uid = int(m.group(1))
                if lo <= uid <= hi:
                    out[f"{validity}:{uid}"] = (
                        frozenset(f.group(1).decode().split()) if f else frozenset()
                    )
        return out

    async def fetch_changes(
        self, folder: RemoteFolder, cursor: dict[str, Any] | None, since: datetime
    ) -> ChangeSet:
        page_size = self.page_size

        def run(conn: imaplib.IMAP4) -> ChangeSet:
            validity = self._select(conn, folder.remote_id, readonly=True)
            reset = cursor is not None and cursor.get("uidvalidity") != validity
            cur: dict[str, Any]
            if cursor is None or reset:
                cur = {"uidvalidity": validity, "high": 0, "low": None, "initial_done": False}
            else:
                cur = dict(cursor)

            if not cur["initial_done"]:
                window = self._search(conn, "SINCE", imap_date(since))
                low = cur["low"]
                candidates = [u for u in reversed(window) if low is None or u < low]
                page = candidates[:page_size]
                more = len(candidates) > page_size
                new = self._fetch_headers(conn, validity, sorted(page, reverse=True))
                if page:
                    cur["high"] = max(cur["high"], max(page))
                    cur["low"] = min(page)
                cur["initial_done"] = not more
                if cur["low"] is None:  # empty window: track from the current top
                    top = self._search(conn, "ALL")
                    cur["high"] = max(top) if top else 0
                    cur["low"] = cur["high"] + 1
                return ChangeSet(
                    cursor=cur,
                    new=new,
                    reset=reset,
                    more=more,
                    generation=f"{validity}:",
                    initial_done=cur["initial_done"],
                )

            high = cur["high"]
            above = [u for u in self._search(conn, "UID", f"{high + 1}:*") if u > high]
            page = above[:page_size]
            more = len(above) > page_size
            new = self._fetch_headers(conn, validity, page)
            if page:
                cur["high"] = max(page)
            flags: dict[str, frozenset[str]] = {}
            if cur["low"] is not None and cur["low"] <= high:
                flags = self._fetch_flags(conn, validity, cur["low"], high)
            lo = cur["low"]

            def covers(remote_id: str) -> bool:
                try:
                    v, uid = split_remote_id(remote_id)
                except ValueError:  # e.g. "pending:" rows moved here locally
                    return False
                return v == validity and lo is not None and lo <= uid <= high

            return ChangeSet(
                cursor=cur,
                new=new,
                flags=flags,
                full_snapshot=True,
                more=more,
                generation=f"{validity}:",
                covers=covers,
            )

        return await self._run(run)

    async def fetch_body(self, folder: str, remote_id: str) -> bytes:
        validity, uid = split_remote_id(remote_id)

        def run(conn: imaplib.IMAP4) -> bytes:
            if self._select(conn, folder, readonly=True) != validity:
                raise NotFound("message id is stale (UIDVALIDITY changed)")
            typ, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
            for item in data:
                if typ == "OK" and isinstance(item, tuple):
                    return bytes(item[1])
            raise NotFound(f"message {remote_id} not found")

        return await self._run(run)

    # -- server search (SRCH-3) --------------------------------------------------------------

    def _search_criteria(self, query: ServerQuery) -> tuple[list[str], list[tuple[str, bytes]]]:
        """ASCII criteria as quoted strings, plus (key, UTF-8 value) pairs that need literals."""
        ascii_part: list[str] = []
        literals: list[tuple[str, bytes]] = []
        keyed = (
            [("TEXT", v) for v in query.text]
            + [("SUBJECT", v) for v in query.subject]
            + [("FROM", v) for v in query.from_]
            + [("TO", v) for v in query.to]
        )
        for key, value in keyed:
            value = " ".join(value.split())  # no CR/LF inside a string
            if not value:
                continue
            if value.isascii():
                ascii_part += [key, _quote(value)]
            else:
                literals.append((key, value.encode("utf-8")))
        if query.since is not None:
            ascii_part += ["SINCE", imap_date(datetime(*query.since.timetuple()[:3]))]
        if query.before is not None:
            ascii_part += ["BEFORE", imap_date(datetime(*query.before.timetuple()[:3]))]
        if query.unread:
            ascii_part.append("UNSEEN")
        if query.flagged:
            ascii_part.append("FLAGGED")
        return ascii_part, literals

    async def search(self, folder: str, query: ServerQuery) -> list[str]:
        """``UID SEARCH``. imaplib sends at most one literal per command, so each non-ASCII
        value after the first runs as its own SEARCH and the UID sets are intersected."""
        ascii_part, literals = self._search_criteria(query)
        if not ascii_part and not literals:
            return []

        def one(
            conn: imaplib.IMAP4, criteria: list[str], lit: tuple[str, bytes] | None
        ) -> set[int]:
            if lit is None:
                return set(self._search(conn, *criteria))
            conn.literal = lit[1]  # type: ignore[assignment]  # imaplib sends bytes literals
            return set(self._search(conn, "CHARSET", "UTF-8", *criteria, lit[0]))

        def run(conn: imaplib.IMAP4) -> list[str]:
            validity = self._select(conn, folder, readonly=True)
            uids = one(conn, ascii_part or ["ALL"], literals[0] if literals else None)
            for lit in literals[1:]:
                if not uids:
                    break
                uids &= one(conn, [], lit)
            newest = sorted(uids)[-query.limit :] if query.limit > 0 else []
            return [f"{validity}:{u}" for u in newest]

        return await self._run(run)

    async def fetch_headers(self, folder: str, remote_ids: list[str]) -> list[RemoteMessage]:
        def run(conn: imaplib.IMAP4) -> list[RemoteMessage]:
            validity = self._select(conn, folder, readonly=True)
            uids = []
            for rid in remote_ids:
                with contextlib.suppress(ValueError):
                    v, uid = split_remote_id(rid)
                    if v == validity:
                        uids.append(uid)
            return self._fetch_headers(conn, validity, sorted(set(uids)))

        return await self._run(run)

    # -- actions -----------------------------------------------------------------------------

    async def apply(self, op: MailOperation) -> None:
        def run(conn: imaplib.IMAP4) -> None:
            validity = self._select(conn, op.folder, readonly=False)
            uids = []
            for rid in op.remote_ids:
                v, uid = split_remote_id(rid)
                if v != validity:
                    raise Rejected("message ids are stale (UIDVALIDITY changed)")
                uids.append(str(uid))
            uid_set = ",".join(uids)
            store = {
                "flag": ("+FLAGS", "(\\Flagged)"),
                "unflag": ("-FLAGS", "(\\Flagged)"),
                "mark_read": ("+FLAGS", "(\\Seen)"),
                "mark_unread": ("-FLAGS", "(\\Seen)"),
            }
            if op.kind in store:
                typ, data = conn.uid("STORE", uid_set, *store[op.kind])
            elif op.kind == "move":
                if not op.target:
                    raise ValidationError("move needs a target folder")
                if "MOVE" in self.capabilities:
                    typ, data = conn.uid("MOVE", uid_set, _quote(op.target))
                else:
                    typ, data = conn.uid("COPY", uid_set, _quote(op.target))
                    if typ == "OK":
                        conn.uid("STORE", uid_set, "+FLAGS", "(\\Deleted)")
                        typ, data = conn.uid("EXPUNGE", uid_set)
            elif op.kind == "delete":
                conn.uid("STORE", uid_set, "+FLAGS", "(\\Deleted)")
                typ, data = conn.uid("EXPUNGE", uid_set)
            else:
                raise ValidationError(f"unknown operation {op.kind!r}")
            if typ != "OK":
                raise Rejected(f"{op.kind} refused by server: {data!r}")

        await self._run(run)

    def _sent_folder(self) -> str:
        for f in self._folders or []:
            if f.role == "sent":
                return f.remote_id
        return "Sent"

    async def send(self, msg: OutgoingMessage) -> None:
        c = self.config

        def smtp_send() -> None:
            try:
                with open_smtp(c, self._credential) as server:
                    server.sendmail(msg.from_addr, list(msg.recipients), msg.raw)
            except Exception as exc:
                raise _map_errors(exc) from exc

        await asyncio.to_thread(smtp_send)
        if c.append_sent:
            if self._folders is None:
                await self.list_folders()
            sent = self._sent_folder()

            def append(conn: imaplib.IMAP4) -> None:
                conn.create(_quote(sent))  # no-op error if it exists
                conn.append(
                    _quote(sent), "\\Seen", imaplib.Time2Internaldate(datetime.now(UTC)), msg.raw
                )

            with contextlib.suppress(MailhubError):  # message is already sent; never fail here
                await self._run(append)

    async def sent_contains(self, message_id: str) -> bool:
        if self._folders is None:
            await self.list_folders()
        sent = self._sent_folder()

        def run(conn: imaplib.IMAP4) -> bool:
            typ, _ = conn.select(_quote(sent), readonly=True)
            if typ != "OK":
                return False
            return bool(self._search(conn, "HEADER", "Message-ID", _quote(message_id)))

        return await self._run(run)

    # -- watch -------------------------------------------------------------------------------

    def _idle_once(self, conn: imaplib.IMAP4, folder: str, timeout: float) -> bool:
        """Run one IDLE round. True if the server reported a change."""
        self._select(conn, folder, readonly=True)
        tag = conn._new_tag()
        conn.send(tag + b" IDLE\r\n")
        line = conn.readline()
        if not line.startswith(b"+"):
            raise ProviderUnavailable(f"IDLE refused: {line!r}")
        sock: socket.socket = conn.sock
        sock.settimeout(timeout)
        changed = False
        try:
            while True:
                line = conn.readline()
                if not line:
                    raise ProviderUnavailable("connection closed during IDLE")
                if re.search(rb"\b(EXISTS|EXPUNGE|FETCH)\b", line):
                    changed = True
                    break
        except TimeoutError:
            pass
        finally:
            sock.settimeout(self.config.timeout)
            conn.send(b"DONE\r\n")
            while True:
                line = conn.readline()
                if not line or line.startswith(tag):
                    break
        return changed

    async def watch(self, folder: RemoteFolder) -> AsyncIterator[ChangeHint]:
        while True:
            if "IDLE" in self.capabilities:
                changed = await self._run(
                    lambda conn: self._idle_once(conn, folder.remote_id, self.idle_chunk)
                )
                if changed:
                    yield ChangeHint(folder.remote_id)
            else:
                await self._sleep(self.poll_interval)
                yield ChangeHint(folder.remote_id)


def _server_says(exc: BaseException) -> str:
    """The server's own reason, cleaned up, e.g. ' (server said: Invalid credentials)'."""
    cause: BaseException | None = exc.__cause__ or exc
    raw: object = cause
    if isinstance(cause, smtplib.SMTPAuthenticationError):
        raw = cause.smtp_error
    elif isinstance(cause, imaplib.IMAP4.error) and cause.args:
        raw = cause.args[0]
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    text = " ".join(str(raw).split()).removeprefix("login rejected: ")
    m = re.fullmatch(r"""b(['"])(.*)\1""", text)  # imaplib puts bytes reprs in its messages
    if m:
        text = m.group(2)
    if not text:
        return ""
    return f" (server said: {text[:200]})"


async def check_connection(config: ImapSmtpConfig, credential: Credential) -> str | None:
    """Check IMAP login and SMTP reachability/login. Raises ValidationError with a clear reason.

    Returns a warning code when the account works for reading but not for sending
    ("smtp_disabled": a Microsoft tenant turned SMTP AUTH off).
    """
    oauth = not isinstance(credential, str)
    provider = ImapSmtpProvider(config, credential)
    try:
        await provider.connect()
    except AuthExpired as exc:
        if oauth and isinstance(exc.__cause__, imaplib.IMAP4.error):
            raise ValidationError(
                f"{IMAP_REFUSED.title} {IMAP_REFUSED.message}{_server_says(exc)}"
            ) from exc
        if oauth:  # the token itself could not be refreshed
            raise ValidationError(f"Microsoft sign-in failed: {exc}") from exc
        raise ValidationError(
            f"IMAP sign-in failed{_server_says(exc)}. {sign_in_hint(config)}"
        ) from exc
    except MailhubError as exc:
        raise ValidationError(
            f"Cannot reach the IMAP server {config.imap_host}:{config.imap_port} ({exc})"
        ) from exc
    finally:
        await provider.close()

    def smtp_check() -> None:
        with open_smtp(config, credential):
            pass

    try:
        await asyncio.to_thread(smtp_check)
    except MailhubError:
        raise
    except smtplib.SMTPAuthenticationError as exc:
        if oauth and explain_smtp_error(exc.smtp_code, exc.smtp_error) is not None:
            return "smtp_disabled"
        raise ValidationError(
            f"SMTP sign-in failed{_server_says(exc)}. {sign_in_hint(config)}"
        ) from exc
    except Exception as exc:
        raise ValidationError(
            f"Cannot reach the SMTP server {config.smtp_host}:{config.smtp_port} ({exc})"
        ) from exc
    return None


def parse_internal_date(value: str) -> datetime | None:
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
