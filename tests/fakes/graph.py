"""An in-process fake of the Microsoft Graph mail API (``graph.microsoft.com/v1.0/me``), for
``HostRouter``. It serves only mail paths and ``/me``:

* ``GET /me``
* ``GET /me/mailFolders``, ``/me/mailFolders/{id or well-known name}``, ``.../childFolders``
* ``GET /me/mailFolders/{id}/messages`` (``$select``, ``$top``, ``$skip``, ``$orderby``
  ``lastModifiedDateTime desc``, ``$filter`` ``internetMessageId eq '...'``, a ``$search``
  subset: words, ``subject:``, ``from:``, ``to:``, ``body:``, ``received>=``/``<``)
* ``GET /me/mailFolders/{id}/messages/delta`` with ``$select``, ``$filter=receivedDateTime ge``,
  ``Prefer: odata.maxpagesize``, ``@odata.nextLink`` / ``@odata.deltaLink`` / ``@removed``
* ``GET|PATCH|DELETE /me/messages/{id}``, ``GET /me/messages/{id}/$value`` (the MIME),
  ``POST /me/messages/{id}/move`` (the moved message gets a NEW id, like Graph),
  ``POST /me/messages/{id}/permanentDelete``
* ``POST /me/sendMail`` (base64 MIME as ``text/plain``): recorded and filed into Sent Items

Any other path gets a 404 marked ``X-Fake-Unserved: 1`` so another fake for the same host (the
calendar fake) can be chained in front of or behind this one (``chain``).

Switches: ``expire_delta(user)`` makes every delta and next link of that user answer 410 Gone
(an expired delta token); ``expire_token_at(n)`` makes the token used on the n-th call expire
there (401; a forced refresh gives a new one); ``inject(n, status, headers)`` answers the n-th
call with an error (e.g. 429 with Retry-After).

Access tokens: a user's token, or ``<token>.r<n>`` (what ``FakeMicrosoft`` issues after a forced
refresh), unless expired.
"""

from __future__ import annotations

import base64
import email
import hashlib
import json
import re
import secrets
import shlex
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from email import policy
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any
from urllib.parse import urlencode

import httpx

GRAPH_HOST = "graph.microsoft.com"
ROOT = f"https://{GRAPH_HOST}/v1.0"
WELL_KNOWN = (
    ("inbox", "Inbox"),
    ("sentitems", "Sent Items"),
    ("deleteditems", "Deleted Items"),
    ("drafts", "Drafts"),
    ("junkemail", "Junk Email"),
    ("archive", "Archive"),
)
DEFAULT_PAGE = 10


def _new_id(prefix: str) -> str:
    return f"AAMk{prefix}{secrets.token_urlsafe(18)}"


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


@dataclass
class GFolder:
    id: str
    name: str
    parent: str | None = None
    well_known: str | None = None


@dataclass
class GMessage:
    id: str
    folder: str
    raw: bytes
    received: datetime
    is_read: bool = False
    flagged: bool = False
    version: int = 0
    modified: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def parsed(self) -> email.message.EmailMessage:
        msg = email.message_from_bytes(self.raw, policy=policy.default)
        assert isinstance(msg, email.message.EmailMessage)
        return msg

    @property
    def message_id(self) -> str:
        return str(self.parsed.get("Message-ID", "")).strip()


def _addresses(value: str) -> list[dict[str, Any]]:
    return [
        {"emailAddress": {"name": name or addr, "address": addr}}
        for name, addr in getaddresses([value])
        if addr
    ]


def _body_text(msg: email.message.EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        return str(part.get_content())
    except (LookupError, KeyError):
        return ""


@dataclass
class GraphUser:
    email: str
    token: str
    name: str = "Graph User"
    folders: dict[str, GFolder] = field(default_factory=dict)
    messages: dict[str, GMessage] = field(default_factory=dict)
    tombstones: list[tuple[int, str, str]] = field(default_factory=list)  # (version, folder, id)
    version: int = 0
    sent: list[bytes] = field(default_factory=list)
    delta_epoch: int = 0
    # False: signed in, but no Exchange Online mailbox (Graph answers 404 on mail paths).
    has_mailbox: bool = True
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        for wk, name in WELL_KNOWN:
            fid = _new_id("F")
            self.folders[fid] = GFolder(fid, name, None, wk)

    # -- folders ----------------------------------------------------------------------------

    def folder(self, ref: str) -> GFolder | None:
        """By id or well-known name (case-insensitive)."""
        if ref in self.folders:
            return self.folders[ref]
        low = ref.lower()
        return next((f for f in self.folders.values() if f.well_known == low), None)

    def folder_id(self, ref: str) -> str:
        f = self.folder(ref)
        assert f is not None, f"no folder {ref}"
        return f.id

    def add_folder(self, name: str, parent: str | None = None) -> str:
        fid = _new_id("F")
        self.folders[fid] = GFolder(fid, name, self.folder_id(parent) if parent else None)
        return fid

    def remove_folder(self, ref: str) -> None:
        fid = self.folder_id(ref)
        for m in [m for m in self.messages.values() if m.folder == fid]:
            self._tombstone(m)
        del self.folders[fid]

    # -- messages ---------------------------------------------------------------------------

    def bump(self) -> int:
        self.version += 1
        return self.version

    def add_message(
        self,
        raw: bytes,
        folder: str = "inbox",
        *,
        received: datetime | None = None,
        is_read: bool = False,
        flagged: bool = False,
    ) -> str:
        mid = _new_id("M")
        self.messages[mid] = GMessage(
            mid,
            self.folder_id(folder),
            raw,
            (received or self.now()).astimezone(UTC),
            is_read,
            flagged,
            self.bump(),
            self.now(),
        )
        return mid

    def in_folder(self, ref: str) -> list[GMessage]:
        fid = self.folder_id(ref)
        return [m for m in self.messages.values() if m.folder == fid]

    def by_message_id(self, message_id: str, folder: str | None = None) -> GMessage:
        for m in self.messages.values():
            if m.message_id == message_id and (
                folder is None or m.folder == self.folder_id(folder)
            ):
                return m
        raise AssertionError(f"{message_id} not found")

    def set_flags(
        self, mid: str, *, is_read: bool | None = None, flagged: bool | None = None
    ) -> None:
        m = self.messages[mid]
        if is_read is not None:
            m.is_read = is_read
        if flagged is not None:
            m.flagged = flagged
        m.version, m.modified = self.bump(), self.now()

    def _tombstone(self, m: GMessage) -> None:
        self.tombstones.append((self.bump(), m.folder, m.id))
        del self.messages[m.id]

    def move(self, mid: str, folder: str) -> str:
        """Moves like Graph: the copy in the target folder has a new id."""
        m = self.messages[mid]
        dest = self.folder_id(folder)
        self._tombstone(m)
        new = GMessage(
            _new_id("M"), dest, m.raw, m.received, m.is_read, m.flagged, self.bump(), self.now()
        )
        self.messages[new.id] = new
        return new.id

    def delete(self, mid: str) -> None:
        self._tombstone(self.messages[mid])

    # -- JSON ---------------------------------------------------------------------------------

    def message_json(self, m: GMessage, select: Iterable[str] | None = None) -> dict[str, Any]:
        msg = m.parsed
        subject = str(msg.get("Subject", ""))
        core = re.sub(r"^((re|fw|fwd|aw|sv)\s*:\s*)+", "", subject, flags=re.I).strip().lower()
        try:
            sent = parsedate_to_datetime(str(msg.get("Date"))) if msg.get("Date") else m.received
        except (TypeError, ValueError):
            sent = m.received
        sender = _addresses(str(msg.get("From", "")))
        out: dict[str, Any] = {
            "@odata.etag": f'W/"{m.version}"',
            "id": m.id,
            "internetMessageId": str(msg.get("Message-ID", "")).strip() or None,
            "subject": subject,
            "from": sender[0] if sender else None,
            "sender": sender[0] if sender else None,
            "toRecipients": _addresses(str(msg.get("To", ""))),
            "ccRecipients": _addresses(str(msg.get("Cc", ""))),
            "receivedDateTime": _iso(m.received),
            "sentDateTime": _iso(sent if sent.tzinfo else sent.replace(tzinfo=UTC)),
            "lastModifiedDateTime": _iso(m.modified),
            "isRead": m.is_read,
            "flag": {"flagStatus": "flagged" if m.flagged else "notFlagged"},
            "hasAttachments": any(True for _ in msg.iter_attachments()),
            "conversationId": "C" + hashlib.sha256(core.encode()).hexdigest()[:24],
            "parentFolderId": m.folder,
            "bodyPreview": _body_text(msg)[:255],
        }
        if select:
            keep = set(select) | {"id", "@odata.etag"}
            out = {k: v for k, v in out.items() if k in keep}
        return out

    def folder_json(self, f: GFolder) -> dict[str, Any]:
        msgs = [m for m in self.messages.values() if m.folder == f.id]
        return {
            "id": f.id,
            "displayName": f.name,
            "parentFolderId": f.parent or "root",
            "childFolderCount": sum(1 for c in self.folders.values() if c.parent == f.id),
            "totalItemCount": len(msgs),
            "unreadItemCount": sum(1 for m in msgs if not m.is_read),
            "isHidden": False,
        }


def _error(status: int, code: str, message: str = "", **headers: str) -> httpx.Response:
    return httpx.Response(
        status, json={"error": {"code": code, "message": message or code}}, headers=headers
    )


def unserved(path: str) -> httpx.Response:
    return _error(
        404, "UnknownPath", f"fake Graph mail does not serve {path}", **{"X-Fake-Unserved": "1"}
    )


def chain(*fakes: Any) -> Callable[[httpx.Request], httpx.Response]:
    """One handler for several fakes on the same host: the first answer that is not an
    "unserved" 404 wins."""

    def handle(request: httpx.Request) -> httpx.Response:
        resp: httpx.Response | None = None
        for f in fakes:
            resp = f.handle(request)
            if resp.headers.get("X-Fake-Unserved") != "1":
                return resp
        return resp if resp is not None else unserved(request.url.path)

    return handle


@dataclass
class _DeltaPage:
    user: GraphUser
    folder: str
    removed: list[str]
    ids: list[str]
    version: int
    since: datetime | None
    select: list[str] | None
    epoch: int


_SEARCH_TERM = re.compile(r"^(\w+)(>=|<=|<|>|:)(.*)$")


def _search_tokens(expr: str) -> list[str]:
    v = expr.strip()
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        v = v[1:-1]
    v = v.replace('\\"', '"')
    return shlex.split(v)


def _search_match(user: GraphUser, m: GMessage, tokens: list[str]) -> bool:
    msg = m.parsed
    fields = {
        "subject": str(msg.get("Subject", "")),
        "from": str(msg.get("From", "")),
        "to": f"{msg.get('To', '')} {msg.get('Cc', '')}",
        "body": _body_text(msg),
    }
    for tok in tokens:
        hit = _SEARCH_TERM.match(tok)
        if hit and hit.group(1).lower() in ("received", "sent"):
            day = date.fromisoformat(hit.group(3)[:10])
            got = m.received.date()
            op = hit.group(2)
            ok = {
                ":": got == day,
                ">=": got >= day,
                ">": got > day,
                "<": got < day,
                "<=": got <= day,
            }[op]
            if not ok:
                return False
            continue
        if hit and hit.group(1).lower() in fields and hit.group(2) == ":":
            if hit.group(3).lower() not in fields[hit.group(1).lower()].lower():
                return False
            continue
        if not any(tok.lower() in v.lower() for v in fields.values()):
            return False
    return True


class FakeGraph:
    def __init__(self, now: Callable[[], datetime] | None = None) -> None:
        self.users: dict[str, GraphUser] = {}  # by token
        self.now = now or (lambda: datetime.now(UTC))
        self.calls: list[tuple[str, str, dict[str, str]]] = []  # (method, path, query)
        self.expired: set[str] = set()
        self._expire_at: set[int] = set()
        self._expire_when: list[Callable[[str, str, dict[str, str]], bool]] = []
        self._inject: dict[int, httpx.Response] = {}
        self._pages: dict[str, _DeltaPage] = {}
        self._lock = threading.RLock()

    # -- setup and switches ---------------------------------------------------------------

    def add_user(
        self, email_addr: str, token: str | None = None, name: str = "Graph User"
    ) -> GraphUser:
        user = GraphUser(email_addr, token or secrets.token_hex(12), name, now=self.now)
        self.users[user.token] = user
        return user

    def expire_delta(self, user: GraphUser) -> None:
        """Every delta token and next link of ``user`` now answers 410 Gone."""
        user.delta_epoch += 1

    def expire_token_at(self, call: int) -> None:
        """The token used on call number ``call`` (1-based, over the fake's life) expires
        there: that call and any later use of the token get 401."""
        self._expire_at.add(call)

    def expire_token_when(self, pred: Callable[[str, str, dict[str, str]], bool]) -> None:
        """One shot: the token of the first call for which ``pred(method, path, query)`` holds
        expires there (401)."""
        self._expire_when.append(pred)

    def inject(self, call: int, status: int, headers: dict[str, str] | None = None) -> None:
        self._inject[call] = _error(status, "Injected", f"injected {status}", **(headers or {}))

    def count(self, method: str | None = None, contains: str = "") -> int:
        return sum(1 for m, p, _ in self.calls if (method is None or m == method) and contains in p)

    # -- dispatch ---------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if not (path == "/v1.0/me" or path.startswith("/v1.0/me/")):
            return unserved(path)
        rest = path[len("/v1.0/me") :].rstrip("/")
        route = self._route(request.method, rest)
        if route is None:
            return unserved(path)
        with self._lock:
            self.calls.append((request.method, rest, dict(request.url.params)))
            n = len(self.calls)
            token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            query = dict(request.url.params)
            if n in self._expire_at:
                self.expired.add(token)
            for pred in list(self._expire_when):
                if pred(request.method, rest, query):
                    self._expire_when.remove(pred)
                    self.expired.add(token)
            user = self.users.get(token.split(".r")[0])
            if user is None or token in self.expired:
                return _error(401, "InvalidAuthenticationToken", "Access token has expired.")
            if n in self._inject:
                return self._inject.pop(n)
            handler, args = route
            if not user.has_mailbox and handler != self._me:
                return _error(404, "MailboxNotEnabledForRESTAPI", "The mailbox is either inactive")
            return handler(request, user, *args)

    def _route(
        self, method: str, rest: str
    ) -> tuple[Callable[..., httpx.Response], tuple[str, ...]] | None:
        parts = [p for p in rest.split("/") if p]
        if method == "GET" and not parts:
            return self._me, ()
        if parts[:1] == ["mailFolders"]:
            if method == "GET" and len(parts) == 1:
                return self._folders, ("",)
            if method == "GET" and len(parts) == 2:
                return self._folder, (parts[1],)
            if method == "GET" and len(parts) == 3 and parts[2] == "childFolders":
                return self._folders, (parts[1],)
            if method == "GET" and len(parts) == 3 and parts[2] == "messages":
                return self._list, (parts[1],)
            if method == "GET" and parts[2:] == ["messages", "delta"]:
                return self._delta, (parts[1],)
            return None
        if parts[:1] == ["messages"] and len(parts) >= 2:
            if len(parts) == 2 and method in ("GET", "PATCH", "DELETE"):
                return self._message, (parts[1],)
            if len(parts) == 3 and method == "GET" and parts[2] == "$value":
                return self._value, (parts[1],)
            if len(parts) == 3 and method == "POST" and parts[2] in ("move", "permanentDelete"):
                return self._action, (parts[1], parts[2])
            return None
        if parts == ["sendMail"] and method == "POST":
            return self._send, ()
        return None

    # -- handlers ---------------------------------------------------------------------------

    def _me(self, request: httpx.Request, user: GraphUser) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": hashlib.sha256(user.email.encode()).hexdigest()[:16],
                "displayName": user.name,
                "mail": user.email,
                "userPrincipalName": user.email,
            },
        )

    def _page(
        self, request: httpx.Request, items: list[dict[str, Any]], default_top: int = DEFAULT_PAGE
    ) -> httpx.Response:
        params = request.url.params
        top = int(params.get("$top") or default_top)
        skip = int(params.get("$skip") or 0)
        body: dict[str, Any] = {"value": items[skip : skip + top]}
        if skip + top < len(items):
            q = {k: v for k, v in params.items() if k != "$skip"}
            q["$skip"] = str(skip + top)
            body["@odata.nextLink"] = f"{request.url.copy_with(query=None)}?{urlencode(q)}"
        return httpx.Response(200, json=body)

    def _folders(self, request: httpx.Request, user: GraphUser, parent: str) -> httpx.Response:
        pid: str | None = None
        if parent:
            f = user.folder(parent)
            if f is None:
                return _error(404, "ErrorItemNotFound")
            pid = f.id
        items = [user.folder_json(f) for f in user.folders.values() if f.parent == pid]
        return self._page(request, items)

    def _folder(self, request: httpx.Request, user: GraphUser, ref: str) -> httpx.Response:
        f = user.folder(ref)
        if f is None:
            return _error(404, "ErrorItemNotFound", "The specified object was not found.")
        return httpx.Response(200, json=user.folder_json(f))

    def _select(self, request: httpx.Request) -> list[str] | None:
        sel = request.url.params.get("$select")
        return [s.strip() for s in sel.split(",")] if sel else None

    def _list(self, request: httpx.Request, user: GraphUser, ref: str) -> httpx.Response:
        f = user.folder(ref)
        if f is None:
            return _error(404, "ErrorItemNotFound")
        params = request.url.params
        msgs = user.in_folder(f.id)
        search = params.get("$search")
        flt = params.get("$filter") or ""
        if search:
            if params.get("$orderby"):
                return _error(400, "ErrorInvalidUrlQuery", "$search with $orderby")
            tokens = _search_tokens(search)
            msgs = [m for m in msgs if _search_match(user, m, tokens)]
        if flt:
            hit = re.fullmatch(r"internetMessageId eq '(.*)'", flt)
            if hit is None:
                return _error(400, "ErrorInvalidUrlQuery", f"unsupported $filter {flt}")
            want = hit.group(1).replace("''", "'")
            msgs = [m for m in msgs if m.message_id == want]
        if params.get("$orderby") == "lastModifiedDateTime desc":
            msgs.sort(key=lambda m: (m.modified, m.version), reverse=True)
        else:
            msgs.sort(key=lambda m: m.received, reverse=True)
        sel = self._select(request)
        return self._page(request, [user.message_json(m, sel) for m in msgs])

    def _delta(self, request: httpx.Request, user: GraphUser, ref: str) -> httpx.Response:
        params = request.url.params
        size = DEFAULT_PAGE
        hit = re.search(r"odata\.maxpagesize=(\d+)", request.headers.get("prefer", ""))
        if hit:
            size = int(hit.group(1))
        with self._lock:
            if "$skiptoken" in params or "$deltatoken" in params:
                key = params.get("$skiptoken") or params.get("$deltatoken") or ""
                state = self._pages.get(key)
                if state is None or state.user is not user or state.epoch != user.delta_epoch:
                    return _error(410, "SyncStateNotFound", "The sync state is no longer valid.")
                if "$deltatoken" in params:
                    state = self._changes(user, state)
                else:
                    del self._pages[key]
            else:
                f = user.folder(ref)
                if f is None:
                    return _error(404, "ErrorItemNotFound")
                since = None
                flt = params.get("$filter") or ""
                if flt:
                    m = re.fullmatch(r"receivedDateTime (ge|gt) (\S+)", flt)
                    if m is None:
                        return _error(400, "ErrorInvalidUrlQuery", f"delta: bad $filter {flt}")
                    since = _parse_iso(m.group(2))
                ids = [
                    m.id
                    for m in sorted(user.in_folder(f.id), key=lambda m: m.received, reverse=True)
                    if since is None or m.received >= since
                ]
                state = _DeltaPage(
                    user,
                    f.id,
                    [],
                    ids,
                    user.version,
                    since,
                    self._select(request),
                    user.delta_epoch,
                )
            return self._emit(state, size)

    def _changes(self, user: GraphUser, prev: _DeltaPage) -> _DeltaPage:
        if prev.folder not in user.folders:
            return _DeltaPage(
                user, prev.folder, [], [], user.version, prev.since, prev.select, prev.epoch
            )
        current = {m.id for m in user.in_folder(prev.folder)}
        removed = []
        for version, folder, mid in user.tombstones:
            fresh = version > prev.version and folder == prev.folder
            if fresh and mid not in current and mid not in removed:
                removed.append(mid)
        changed = [
            m.id
            for m in sorted(user.in_folder(prev.folder), key=lambda m: m.received, reverse=True)
            if m.version > prev.version and (prev.since is None or m.received >= prev.since)
        ]
        return _DeltaPage(
            user, prev.folder, removed, changed, user.version, prev.since, prev.select, prev.epoch
        )

    def _emit(self, state: _DeltaPage, size: int) -> httpx.Response:
        user = state.user
        out: list[dict[str, Any]] = []
        while state.removed and len(out) < size:
            mid = state.removed.pop(0)
            out.append({"id": mid, "@removed": {"reason": "deleted"}})
        while state.ids and len(out) < size:
            m = user.messages.get(state.ids.pop(0))
            if m is not None and m.folder == state.folder:
                out.append(user.message_json(m, state.select))
        key = secrets.token_urlsafe(16)
        self._pages[key] = state
        base = f"{ROOT}/me/mailFolders/{state.folder}/messages/delta"
        body: dict[str, Any] = {"value": out}
        if state.removed or state.ids:
            body["@odata.nextLink"] = f"{base}?$skiptoken={key}"
        else:
            body["@odata.deltaLink"] = f"{base}?$deltatoken={key}"
        return httpx.Response(200, json=body)

    def _message(self, request: httpx.Request, user: GraphUser, mid: str) -> httpx.Response:
        m = user.messages.get(mid)
        if m is None:
            return _error(404, "ErrorItemNotFound", "The specified object was not found.")
        if request.method == "GET":
            return httpx.Response(200, json=user.message_json(m, self._select(request)))
        if request.method == "DELETE":  # Graph: moves the message to Deleted Items
            user.move(mid, "deleteditems")
            return httpx.Response(204)
        body = json.loads(request.content or b"{}")
        is_read = body.get("isRead")
        flag = body.get("flag")
        flagged = None
        if isinstance(flag, dict) and "flagStatus" in flag:
            flagged = flag["flagStatus"] == "flagged"
        user.set_flags(mid, is_read=is_read, flagged=flagged)
        return httpx.Response(200, json=user.message_json(user.messages[mid]))

    def _value(self, request: httpx.Request, user: GraphUser, mid: str) -> httpx.Response:
        m = user.messages.get(mid)
        if m is None:
            return _error(404, "ErrorItemNotFound")
        return httpx.Response(200, content=m.raw, headers={"Content-Type": "text/plain"})

    def _action(
        self, request: httpx.Request, user: GraphUser, mid: str, action: str
    ) -> httpx.Response:
        if mid not in user.messages:
            return _error(404, "ErrorItemNotFound")
        if action == "permanentDelete":
            user.delete(mid)
            return httpx.Response(204)
        body = json.loads(request.content or b"{}")
        dest = user.folder(str(body.get("destinationId", "")))
        if dest is None:
            return _error(400, "ErrorInvalidIdMalformed", "bad destinationId")
        new_id = user.move(mid, dest.id)
        return httpx.Response(201, json=user.message_json(user.messages[new_id]))

    def _send(self, request: httpx.Request, user: GraphUser) -> httpx.Response:
        if not request.headers.get("content-type", "").startswith("text/plain"):
            return _error(400, "ErrorMimeContentInvalid", "expected base64 MIME as text/plain")
        try:
            raw = base64.b64decode(request.content, validate=True)
        except ValueError:
            return _error(400, "ErrorMimeContentInvalidBase64String")
        user.sent.append(raw)
        user.add_message(raw, "sentitems", is_read=True)
        return httpx.Response(202)
