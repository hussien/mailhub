"""A fake Microsoft identity platform: the same ``client``/``token_source`` interface as
``providers/microsoft/oauth.MicrosoftIdentity``, with no network.

``authorize_url`` is where ``begin`` sends the browser (E2E: a tiny local page that redirects
back to the callback with a code). ``users[code]`` says who signs in with that code; the
"access token" is the GreenMail password, which the XOAUTH2 proxy logs in with (IMAP), or the
fake Graph user's token (``tests/fakes/graph.py``).

Token sources are scope-aware like MSAL's (``scopes`` is recorded) and support
``access_token(force_refresh=True)``: a forced refresh issues a new token ``<token>.r<n>``,
which the fake Graph accepts for the same user (T-SYNC-04).
"""

from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from mailhub.domain.errors import AuthExpired
from mailhub.domain.microsoft import SCOPES, AuthStart, OAuthFailure, SignedIn


@dataclass
class FakeUser:
    email: str
    login: str
    token: str
    name: str = "Test User"


@dataclass
class FakeMicrosoft:
    authorize_url: str = "https://login.example.test/authorize"
    users: dict[str, FakeUser] = field(default_factory=dict)
    # What ``finish`` raises instead of signing in (e.g. OAuthFailure("invalid_grant")).
    finish_error: Exception | None = None
    begin_error: Exception | None = None
    # Set to make every refresh fail like a revoked refresh token.
    refresh_fails: bool = False
    # Each refresh rotates the stored refresh token (so the cache is persisted).
    rotate: bool = False
    begun: list[dict[str, Any]] = field(default_factory=list)
    finished: list[dict[str, str]] = field(default_factory=list)
    clients: list[tuple[str, str]] = field(default_factory=list)
    persisted: list[str] = field(default_factory=list)
    tokens_issued: int = 0
    forced_refreshes: int = 0
    # Scopes of every token source made (IMAP accounts: Outlook scopes; Graph: Graph scopes).
    token_scopes: list[tuple[str, ...]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add_user(self, email: str, login: str, token: str) -> str:
        code = "code-" + secrets.token_hex(6)
        self.users[code] = FakeUser(email, login, token)
        return code

    def client(self, client_id: str, authority: str) -> FakeClient:
        self.clients.append((client_id, authority))
        return FakeClient(self, client_id, authority)

    def token_source(
        self,
        client_id: str,
        authority: str,
        username: str,
        cache: str,
        persist: Callable[[str], None] | None = None,
        *,
        scopes: Sequence[str] = SCOPES,
    ) -> FakeTokenSource:
        self.token_scopes.append(tuple(scopes))
        return FakeTokenSource(self, username, cache, persist, tuple(scopes))


@dataclass
class FakeClient:
    ms: FakeMicrosoft
    client_id: str
    authority: str

    def begin(
        self,
        redirect_uri: str,
        *,
        login_hint: str | None = None,
        scopes: Sequence[str] = SCOPES,
    ) -> AuthStart:
        if self.ms.begin_error is not None:
            raise self.ms.begin_error
        state = secrets.token_urlsafe(16)
        flow = {
            "state": state,
            "redirect_uri": redirect_uri,
            "login_hint": login_hint,
            "scopes": list(scopes),
        }
        self.ms.begun.append(flow)
        q = urlencode({"state": state, "redirect_uri": redirect_uri, "client_id": self.client_id})
        return AuthStart(f"{self.ms.authorize_url}?{q}", state, flow)

    def finish(self, flow: dict[str, Any], params: Mapping[str, str]) -> SignedIn:
        self.ms.finished.append(dict(params))
        if params.get("state") != flow["state"]:
            raise OAuthFailure("invalid_request", "state mismatch")
        if self.ms.finish_error is not None:
            raise self.ms.finish_error
        user = self.ms.users.get(params.get("code", ""))
        if user is None:
            raise OAuthFailure("invalid_grant", "AADSTS70000: The provided code is invalid.")
        cache = json.dumps({"user": user.login, "token": user.token, "rt": 1})
        return SignedIn(user.email, user.login, user.name, cache)


class FakeTokenSource:
    def __init__(
        self,
        ms: FakeMicrosoft,
        username: str,
        cache: str,
        persist: Callable[[str], None] | None,
        scopes: tuple[str, ...] = SCOPES,
    ) -> None:
        self.ms = ms
        self.username = username
        self.cache = json.loads(cache)
        self.persist = persist
        self.scopes = scopes
        self.current = str(self.cache["token"])

    def access_token(self, *, force_refresh: bool = False) -> str:
        if self.ms.refresh_fails:
            raise AuthExpired("Your Microsoft sign-in has expired. Sign in with Microsoft again.")
        with self.ms._lock:
            self.ms.tokens_issued += 1
            if force_refresh:
                self.ms.forced_refreshes += 1
                self.current = f"{self.cache['token']}.r{self.ms.forced_refreshes}"
            if self.ms.rotate:
                self.cache["rt"] = int(self.cache["rt"]) + 1
                value = json.dumps(self.cache)
                self.ms.persisted.append(value)
                if self.persist is not None:
                    self.persist(value)
            return self.current
