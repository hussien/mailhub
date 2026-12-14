"""An in-process fake of Google for tests: the consent page (``accounts.google.com``), the
token endpoint (``oauth2.googleapis.com``) and the Gmail API (``gmail.googleapis.com``).

Use it through ``HostRouter``: ``FakeGoogle().install(router)``.

The Gmail part keeps labels, messages (raw bytes + labelIds + internalDate) and a history log
with real historyId semantics: every change bumps the mailbox historyId and adds a record;
``history.list`` returns the records after ``startHistoryId`` and 404 for ids older than the
oldest one kept (``expire_history``). It supports the ``q`` subset the adapter sends.

Error injection: ``expire_tokens_after(n)`` (every access token stops working on the n-th
Gmail call from now), ``fail_next(status, times)`` (e.g. 429), ``consent_error`` and
``granted_scopes`` for the consent page, and ``revoke(email)`` for refresh tokens.
"""

from __future__ import annotations

import base64
import email
import email.policy
import hashlib
import json
import re
import secrets
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parseaddr
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from mailhub.domain.google import SCOPES
from tests.fakes.router import HostRouter

GMAIL_HOST = "gmail.googleapis.com"
TOKEN_HOST = "oauth2.googleapis.com"
AUTH_HOST = "accounts.google.com"
FULL_SCOPE = "https://mail.google.com/"
GMAIL_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
SYSTEM_LABELS = (
    "INBOX",
    "SENT",
    "DRAFT",
    "TRASH",
    "SPAM",
    "UNREAD",
    "STARRED",
    "IMPORTANT",
    "CHAT",
    "CATEGORY_PERSONAL",
    "CATEGORY_SOCIAL",
    "CATEGORY_PROMOTIONS",
    "CATEGORY_UPDATES",
    "CATEGORY_FORUMS",
)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value.encode("ascii") + b"=" * (-len(value) % 4))


def _json(status: int, body: Any = None) -> httpx.Response:
    if body is None:
        return httpx.Response(status)
    return httpx.Response(status, json=body)


def _api_error(code: int, status: str, message: str, reason: str = "") -> httpx.Response:
    err: dict[str, Any] = {"code": code, "message": message, "status": status}
    if reason:
        err["errors"] = [{"reason": reason, "message": message}]
    return _json(code, {"error": err})


@dataclass
class GMessage:
    id: str
    thread_id: str
    raw: bytes
    labels: set[str]
    internal_ms: int

    def header(self, name: str) -> str:
        msg = email.message_from_bytes(self.raw, policy=email.policy.compat32)
        return str(msg.get(name, "") or "")


@dataclass
class GUser:
    email: str
    name: str = "Test User"
    labels: dict[str, dict[str, Any]] = field(default_factory=dict)
    messages: dict[str, GMessage] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)
    history_id: int = 1000
    oldest_history: int = 1000  # startHistoryId below this: 404
    sent: list[bytes] = field(default_factory=list)
    next_label: int = 1


@dataclass
class FakeGoogle:
    clients: dict[str, str] = field(default_factory=dict)  # client_id -> secret
    users: dict[str, GUser] = field(default_factory=dict)
    # Consent page: who signs in next, and what they grant.
    next_user: str = ""
    granted_scopes: tuple[str, ...] = SCOPES
    consent_error: str = ""  # e.g. "access_denied": the user said no
    token_error: str = ""  # the code exchange fails with this OAuth error
    expires_in: int = 3600
    # Counters and logs for assertions.
    gmail_calls: int = 0
    calls: list[tuple[str, str, dict[str, list[str]]]] = field(default_factory=list)
    refreshes: int = 0
    exchanges: int = 0
    consents: list[dict[str, list[str]]] = field(default_factory=list)
    _codes: dict[str, dict[str, Any]] = field(default_factory=dict)
    _access: dict[str, dict[str, Any]] = field(default_factory=dict)
    _refresh: dict[str, dict[str, Any]] = field(default_factory=dict)
    _expire_at_call: int | None = None
    _failures: list[int] = field(default_factory=list)
    _lock: threading.RLock = field(default_factory=threading.RLock)
    _seq: int = 0

    # -- setup -------------------------------------------------------------------------------

    def install(self, router: HostRouter) -> FakeGoogle:
        for host in (GMAIL_HOST, TOKEN_HOST, AUTH_HOST):
            router.add(host, self)
        return self

    def add_client(self, client_id: str = "", secret: str = "") -> tuple[str, str]:
        client_id = client_id or f"{secrets.token_hex(6)}-fake.apps.googleusercontent.com"
        secret = secret or "GOCSPX-" + secrets.token_hex(8)
        self.clients[client_id] = secret
        return client_id, secret

    def add_user(self, address: str, name: str = "Test User") -> GUser:
        with self._lock:
            u = GUser(address, name)
            for lid in SYSTEM_LABELS:
                u.labels[lid] = {"id": lid, "name": lid, "type": "system"}
            self.users[address.lower()] = u
            return u

    def user(self, address: str) -> GUser:
        return self.users[address.lower()]

    def add_label(self, address: str, name: str) -> str:
        with self._lock:
            u = self.user(address)
            lid = f"Label_{u.next_label}"
            u.next_label += 1
            u.labels[lid] = {"id": lid, "name": name, "type": "user"}
            return lid

    def issue_tokens(
        self, address: str, client_id: str, scopes: tuple[str, ...] = SCOPES
    ) -> dict[str, Any]:
        """Tokens as if the user had signed in (for tests that skip the consent page)."""
        with self._lock:
            refresh = "1//rt-" + secrets.token_hex(12)
            self._refresh[refresh] = {
                "email": address.lower(),
                "client_id": client_id,
                "scopes": tuple(scopes),
            }
            access = self._new_access(address.lower(), tuple(scopes))
            return {
                "refresh_token": refresh,
                "access_token": access,
                "expiry": datetime.fromtimestamp(4_000_000_000, UTC).isoformat(),
                "scope": " ".join(scopes),
                "email": address,
            }

    def _new_access(self, address: str, scopes: tuple[str, ...]) -> str:
        token = "ya29.fake-" + secrets.token_hex(12)
        self._access[token] = {"email": address, "scopes": scopes, "valid": True}
        return token

    # -- error injection ---------------------------------------------------------------------

    def expire_tokens_after(self, n: int) -> None:
        """Every access token issued so far stops working at the n-th Gmail call from now."""
        self._expire_at_call = self.gmail_calls + n

    def fail_next(self, status: int, times: int = 1) -> None:
        self._failures.extend([status] * times)

    def expire_history(self, address: str) -> None:
        """Gmail no longer has history before now: older startHistoryIds get 404."""
        with self._lock:
            u = self.user(address)
            u.oldest_history = u.history_id + 1
            u.history.clear()

    def revoke(self, address: str) -> None:
        with self._lock:
            for rt, info in list(self._refresh.items()):
                if info["email"] == address.lower():
                    del self._refresh[rt]

    # -- mailbox changes ("server side") -----------------------------------------------------

    def _record(self, u: GUser, kind: str, m: GMessage, changed: list[str] | None = None) -> None:
        u.history_id += 1
        msg = {"id": m.id, "threadId": m.thread_id, "labelIds": sorted(m.labels)}
        rec: dict[str, Any] = {"id": str(u.history_id), "messages": [msg]}
        entry: dict[str, Any] = {"message": msg}
        if changed is not None:
            entry["labelIds"] = changed
        rec[kind] = [entry]
        u.history.append(rec)

    def insert(
        self,
        address: str,
        raw: bytes,
        *,
        labels: set[str] | list[str] | tuple[str, ...] = ("INBOX", "UNREAD"),
        when: datetime | None = None,
    ) -> str:
        with self._lock:
            u = self.user(address)
            self._seq += 1
            mid = f"{0x18C0000000 + self._seq:x}{secrets.token_hex(3)}"
            when = when or datetime.now(UTC)
            m = GMessage(mid, mid, raw, set(labels), int(when.timestamp() * 1000))
            u.messages[mid] = m
            self._record(u, "messagesAdded", m)
            return mid

    def modify(
        self,
        address: str,
        mid: str,
        add: list[str] | tuple[str, ...] = (),
        remove: list[str] | tuple[str, ...] = (),
    ) -> None:
        with self._lock:
            u = self.user(address)
            m = u.messages[mid]
            really_add = [lid for lid in add if lid not in m.labels]
            really_remove = [lid for lid in remove if lid in m.labels]
            m.labels |= set(really_add)
            m.labels -= set(really_remove)
            if really_add:
                self._record(u, "labelsAdded", m, really_add)
            if really_remove:
                self._record(u, "labelsRemoved", m, really_remove)

    def delete_forever(self, address: str, mid: str) -> None:
        with self._lock:
            u = self.user(address)
            m = u.messages.pop(mid)
            self._record(u, "messagesDeleted", m)

    def find(self, address: str, message_id: str) -> GMessage:
        for m in self.user(address).messages.values():
            if m.header("Message-ID").strip() == message_id.strip():
                return m
        raise KeyError(message_id)

    # -- dispatch ----------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            host = request.url.host
            if host == AUTH_HOST:
                return self._consent(request)
            if host == TOKEN_HOST:
                return self._token(request)
            return self._gmail(request)

    # -- consent page ------------------------------------------------------------------------

    def consent_redirect(self, url: str) -> str:
        """Where Google's consent page sends the browser for this authorization URL."""
        q = parse_qs(urlsplit(url).query)
        self.consents.append(q)
        back = q["redirect_uri"][0]
        state = q.get("state", [""])[0]
        if self.consent_error:
            return back + "?" + urlencode({"error": self.consent_error, "state": state})
        if q.get("client_id", [""])[0] not in self.clients:
            return back + "?" + urlencode({"error": "invalid_client", "state": state})
        code = "4/fake-" + secrets.token_hex(10)
        self._codes[code] = {
            "email": (self.next_user or "").lower(),
            "client_id": q["client_id"][0],
            "redirect_uri": back,
            "challenge": q.get("code_challenge", [""])[0],
            "scopes": tuple(self.granted_scopes),
        }
        return (
            back
            + "?"
            + urlencode({"code": code, "scope": " ".join(self.granted_scopes), "state": state})
        )

    def _consent(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": self.consent_redirect(str(request.url))})

    # -- token endpoint ----------------------------------------------------------------------

    def _token(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/token" or request.method != "POST":
            return _json(404, {"error": "not_found"})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        cid, secret = form.get("client_id", ""), form.get("client_secret", "")
        if self.clients.get(cid) != secret or not secret:
            return _json(401, {"error": "invalid_client", "error_description": "Unauthorized"})
        grant = form.get("grant_type")
        if grant == "authorization_code":
            self.exchanges += 1
            if self.token_error:
                return _json(400, {"error": self.token_error, "error_description": "fake"})
            info = self._codes.pop(form.get("code", ""), None)
            if info is None or info["client_id"] != cid:
                return _json(400, {"error": "invalid_grant", "error_description": "Bad code"})
            if info["redirect_uri"] != form.get("redirect_uri"):
                return _json(400, {"error": "redirect_uri_mismatch"})
            digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
            if _b64url(digest) != info["challenge"]:
                return _json(400, {"error": "invalid_grant", "error_description": "PKCE"})
            u = self.users[info["email"]]
            tokens = self.issue_tokens(u.email, cid, info["scopes"])
            claims = {"email": u.email, "email_verified": True, "name": u.name, "aud": cid}
            id_token = ".".join(
                [_b64url(b'{"alg":"none"}'), _b64url(json.dumps(claims).encode()), "sig"]
            )
            return _json(
                200,
                {
                    "access_token": tokens["access_token"],
                    "refresh_token": tokens["refresh_token"],
                    "expires_in": self.expires_in,
                    "scope": " ".join(info["scopes"]),
                    "token_type": "Bearer",
                    "id_token": id_token,
                },
            )
        if grant == "refresh_token":
            info = self._refresh.get(form.get("refresh_token", ""))
            if info is None or info["client_id"] != cid:
                return _json(
                    400,
                    {
                        "error": "invalid_grant",
                        "error_description": "Token has been expired or revoked.",
                    },
                )
            self.refreshes += 1
            access = self._new_access(info["email"], info["scopes"])
            return _json(
                200,
                {
                    "access_token": access,
                    "expires_in": self.expires_in,
                    "scope": " ".join(info["scopes"]),
                    "token_type": "Bearer",
                },
            )
        return _json(400, {"error": "unsupported_grant_type"})

    # -- Gmail API ---------------------------------------------------------------------------

    def _gmail(self, request: httpx.Request) -> httpx.Response:
        self.gmail_calls += 1
        params = parse_qs(request.url.query.decode())
        self.calls.append((request.method, request.url.path, params))
        if self._expire_at_call is not None and self.gmail_calls >= self._expire_at_call:
            for info in self._access.values():
                info["valid"] = False
            self._expire_at_call = None
        if self._failures:
            status = self._failures.pop(0)
            return httpx.Response(
                status,
                headers={"Retry-After": "1"},
                json={"error": {"code": status, "message": "injected", "status": "INJECTED"}},
            )
        auth = request.headers.get("authorization", "")
        info = self._access.get(auth[7:]) if auth.lower().startswith("bearer ") else None
        if info is None or not info["valid"]:
            return _api_error(401, "UNAUTHENTICATED", "Invalid Credentials", "authError")
        if not ({GMAIL_MODIFY, FULL_SCOPE} & set(info["scopes"])):
            return _api_error(
                403, "PERMISSION_DENIED", "Insufficient Permission", "insufficientPermissions"
            )
        prefix = "/gmail/v1/users/me/"
        path = request.url.path
        if not path.startswith(prefix):
            return _api_error(404, "NOT_FOUND", "Not Found")
        u = self.users[info["email"]]
        rest = path[len(prefix) :].strip("/").split("/")
        method = request.method
        body: dict[str, Any] = json.loads(request.content) if request.content else {}
        if rest == ["profile"]:
            return _json(
                200,
                {
                    "emailAddress": u.email,
                    "messagesTotal": len(u.messages),
                    "historyId": str(u.history_id),
                },
            )
        if rest == ["labels"]:
            return _json(200, {"labels": list(u.labels.values())})
        if rest == ["history"]:
            return self._history(u, params)
        if rest[0] != "messages":
            return _api_error(404, "NOT_FOUND", "Not Found")
        if len(rest) == 1 and method == "GET":
            return self._list(u, params)
        if rest[1:] == ["batchModify"] and method == "POST":
            for mid in body.get("ids", []):
                if mid in u.messages:
                    self.modify(
                        u.email, mid, body.get("addLabelIds", []), body.get("removeLabelIds", [])
                    )
            return httpx.Response(204)
        if rest[1:] == ["send"] and method == "POST":
            raw = _unb64url(body["raw"])
            u.sent.append(raw)
            mid = self.insert(u.email, raw, labels={"SENT"})
            return _json(200, {"id": mid, "threadId": mid, "labelIds": ["SENT"]})
        mid = rest[1]
        m = u.messages.get(mid)
        if m is None:
            return _api_error(404, "NOT_FOUND", "Requested entity was not found.")
        if len(rest) == 2 and method == "GET":
            return _json(200, self._message(m, params.get("format", ["full"])[0]))
        if len(rest) == 2 and method == "DELETE":
            if FULL_SCOPE not in info["scopes"]:
                return _api_error(
                    403, "PERMISSION_DENIED", "Insufficient Permission", "insufficientPermissions"
                )
            self.delete_forever(u.email, mid)
            return httpx.Response(204)
        if rest[2:] == ["trash"] and method == "POST":
            self.modify(u.email, mid, ["TRASH"], [])
            return _json(200, self._message(m, "minimal"))
        if rest[2:] == ["untrash"] and method == "POST":
            self.modify(u.email, mid, [], ["TRASH"])
            return _json(200, self._message(m, "minimal"))
        if rest[2:] == ["modify"] and method == "POST":
            self.modify(u.email, mid, body.get("addLabelIds", []), body.get("removeLabelIds", []))
            return _json(200, self._message(m, "minimal"))
        return _api_error(404, "NOT_FOUND", "Not Found")

    def _message(self, m: GMessage, fmt: str) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": m.id,
            "threadId": m.thread_id,
            "labelIds": sorted(m.labels),
            "internalDate": str(m.internal_ms),
            "sizeEstimate": len(m.raw),
            "historyId": "1",
        }
        if fmt == "raw":
            out["raw"] = _b64url(m.raw)
        elif fmt in ("metadata", "full"):
            msg = email.message_from_bytes(m.raw, policy=email.policy.compat32)
            out["payload"] = {
                "mimeType": msg.get_content_type(),
                "headers": [{"name": k, "value": str(v)} for k, v in msg.items()],
            }
        return out

    def _list(self, u: GUser, params: dict[str, list[str]]) -> httpx.Response:
        label_ids = params.get("labelIds", [])
        q = params.get("q", [""])[0]
        include = params.get("includeSpamTrash", ["false"])[0] == "true"
        size = int(params.get("maxResults", ["100"])[0])
        start = int(params.get("pageToken", ["0"])[0] or 0)
        hits = []
        for m in u.messages.values():
            if any(lid not in m.labels for lid in label_ids):
                continue
            hidden = {"TRASH", "SPAM"} & m.labels
            if hidden and not include and not (set(label_ids) & hidden):
                continue
            if not matches(m, q):
                continue
            hits.append(m)
        hits.sort(key=lambda m: (m.internal_ms, m.id), reverse=True)
        page = hits[start : start + size]
        body: dict[str, Any] = {"resultSizeEstimate": len(hits)}
        if page:
            body["messages"] = [{"id": m.id, "threadId": m.thread_id} for m in page]
        if start + size < len(hits):
            body["nextPageToken"] = str(start + size)
        return _json(200, body)

    def _history(self, u: GUser, params: dict[str, list[str]]) -> httpx.Response:
        start = int(params.get("startHistoryId", ["0"])[0])
        if start < u.oldest_history - 1 or start > u.history_id:
            return _api_error(404, "NOT_FOUND", "Requested entity was not found.")
        size = int(params.get("maxResults", ["100"])[0])
        offset = int(params.get("pageToken", ["0"])[0] or 0)
        label = params.get("labelId", [""])[0]
        recs = [r for r in u.history if int(r["id"]) > start]
        if label:
            recs = [r for r in recs if any(label in m.get("labelIds", []) for m in r["messages"])]
        page = recs[offset : offset + size]
        body: dict[str, Any] = {"historyId": str(u.history_id)}
        if page:
            body["history"] = page
        if offset + size < len(recs):
            body["nextPageToken"] = str(offset + size)
        return _json(200, body)


# -- the q subset ------------------------------------------------------------------------------

_TOKEN = re.compile(r'(-?)(?:([a-z0-9]+):)?(?:"([^"]*)"|(\S+))')
_IN = {
    "inbox": "INBOX",
    "sent": "SENT",
    "drafts": "DRAFT",
    "trash": "TRASH",
    "spam": "SPAM",
    "chats": "CHAT",
}


def _date_ms(value: str) -> int:
    if value.isdigit():
        return int(value) * 1000
    y, mo, d = (int(x) for x in value.split("/"))
    return int(datetime(y, mo, d, tzinfo=UTC).timestamp() * 1000)


def matches(m: GMessage, q: str) -> bool:
    for neg, op, quoted, word in _TOKEN.findall(q):
        value = quoted if quoted else word
        ok = _term(m, op, value)
        if bool(neg) == ok:
            return False
    return True


def _term(m: GMessage, op: str, value: str) -> bool:
    low = value.lower()
    if op == "after":
        return m.internal_ms >= _date_ms(value)
    if op == "before":
        return m.internal_ms < _date_ms(value)
    if op == "is":
        return {"unread": "UNREAD" in m.labels, "starred": "STARRED" in m.labels}.get(low, False)
    if op == "in":
        return _IN.get(low, low.upper()) in m.labels
    if op == "rfc822msgid":
        return m.header("Message-ID").strip().strip("<>").lower() == low.strip("<>")
    if op == "subject":
        return low in m.header("Subject").lower()
    if op == "from":
        return low in m.header("From").lower() or low in parseaddr(m.header("From"))[1].lower()
    if op == "to":
        return low in (m.header("To") + " " + m.header("Cc")).lower()
    text = m.raw.decode("utf-8", "replace").lower()
    return low in text
