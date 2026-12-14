"""Google OAuth 2.0 for installed apps (loopback redirect, PKCE S256), with plain httpx.

* ``GoogleOAuth.begin`` builds Google's consent URL (``access_type=offline`` and
  ``prompt=consent``, so Google always returns a refresh token; ``login_hint`` on re-sign-in).
* ``GoogleOAuth.finish`` exchanges the code (client ID and secret both sent, as Google wants
  for desktop clients) and reads the email from the ID token (or Gmail's profile).
* ``GoogleTokens`` is the ``BearerTokens`` source of one account: it refreshes the access
  token when it has expired or will within a minute (or on ``force_refresh`` after a 401), and
  writes the token store back through ``persist`` when it changed.

The token store is small JSON: refresh_token, access_token, expiry, scope, email. Tokens and
the client secret are never logged. Blocking ``httpx.Client`` calls run in worker threads; a
transport can be injected so tests talk to an in-process fake.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx

from mailhub.clock import Clock, SystemClock
from mailhub.domain.errors import AuthExpired, ProviderUnavailable
from mailhub.domain.google import (
    AUTH_URL,
    GMAIL_API,
    SCOPES,
    TOKEN_URL,
    GoogleAuthStart,
    GoogleOAuthError,
    GoogleSignedIn,
    explain_google_error,
    id_token_claims,
)
from mailhub.domain.oauth import Persist

log = logging.getLogger(__name__)
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
REFRESH_MARGIN = timedelta(seconds=60)
# Several requests that got a 401 at once ask for a forced refresh; one refresh serves them.
FORCE_DEBOUNCE_S = 2.0


def pkce_pair() -> tuple[str, str]:
    """(code_verifier, S256 code_challenge)."""
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _oauth_error(resp: httpx.Response) -> GoogleOAuthError:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    err = body.get("error")
    if isinstance(err, dict):  # API-style error body
        return GoogleOAuthError(str(err.get("status") or resp.status_code), str(err.get("message")))
    return GoogleOAuthError(
        str(err or f"http_{resp.status_code}"), str(body.get("error_description") or "")
    )


class GoogleOAuth:
    """The sign-in steps. ``transport`` is None in production."""

    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        *,
        auth_url: str = AUTH_URL,
        token_url: str = TOKEN_URL,
        clock: Clock | None = None,
    ) -> None:
        self._transport = transport
        self._auth_url = auth_url
        self._token_url = token_url
        self._clock = clock or SystemClock()

    def _client(self) -> httpx.Client:
        return httpx.Client(transport=self._transport, timeout=TIMEOUT, follow_redirects=False)

    def begin(
        self, client_id: str, redirect_uri: str, *, login_hint: str | None = None
    ) -> GoogleAuthStart:
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(24)
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
        }
        if login_hint:
            params["login_hint"] = login_hint
        return GoogleAuthStart(f"{self._auth_url}?{urlencode(params)}", state, verifier)

    def finish(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        code: str,
        verifier: str,
    ) -> GoogleSignedIn:
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        }
        try:
            with self._client() as c:
                resp = c.post(self._token_url, data=data)
                if resp.status_code >= 500:
                    raise ProviderUnavailable(f"Google sign-in service: HTTP {resp.status_code}")
                if resp.status_code != 200:
                    raise _oauth_error(resp)
                body = resp.json()
                access = str(body.get("access_token") or "")
                refresh = str(body.get("refresh_token") or "")
                if not access or not refresh:
                    raise GoogleOAuthError(
                        "invalid_grant", "Google returned no refresh token; sign in again"
                    )
                scope = str(body.get("scope") or "")
                claims = id_token_claims(str(body.get("id_token") or ""))
                email = str(claims.get("email") or "").strip()
                name = str(claims.get("name") or "")
                if "@" not in email:  # no ID token: ask Gmail who this is
                    prof = c.get(
                        GMAIL_API + "profile", headers={"Authorization": f"Bearer {access}"}
                    )
                    if prof.status_code == 200:
                        email = str(prof.json().get("emailAddress") or "").strip()
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"cannot reach Google: {type(exc).__name__}") from exc
        except ValueError as exc:
            raise ProviderUnavailable("Google sent an unreadable answer") from exc
        if "@" not in email:
            raise GoogleOAuthError("invalid_request", "Google did not say which account this is")
        expiry = self._clock.now() + timedelta(seconds=int(body.get("expires_in") or 3600))
        store = dump_store(
            {
                "refresh_token": refresh,
                "access_token": access,
                "expiry": expiry.isoformat(),
                "scope": scope,
                "email": email,
            }
        )
        return GoogleSignedIn(email, name, tuple(scope.split()), store)


def dump_store(data: Mapping[str, Any]) -> str:
    return json.dumps(dict(data), sort_keys=True, separators=(",", ":"))


def load_store(value: str) -> dict[str, Any]:
    try:
        data = json.loads(value) if value else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class GoogleTokens:
    """Access tokens for one account (implements ``domain.oauth.BearerTokens``)."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        store: str,
        persist: Persist | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Clock | None = None,
        token_url: str = TOKEN_URL,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._data = load_store(store)
        self._persist = persist
        self._transport = transport
        self._clock = clock or SystemClock()
        self._token_url = token_url
        self._lock = threading.Lock()
        self._refreshed_mono: float | None = None
        self.refreshes = 0  # counted for tests

    @property
    def email(self) -> str:
        return str(self._data.get("email") or "")

    @property
    def scopes(self) -> tuple[str, ...]:
        return tuple(str(self._data.get("scope") or "").split())

    def _valid(self) -> bool:
        token = self._data.get("access_token")
        expiry = self._data.get("expiry")
        if not token or not expiry:
            return False
        try:
            when = datetime.fromisoformat(str(expiry))
        except ValueError:
            return False
        return when - REFRESH_MARGIN > self._clock.now()

    def access_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            recently = (
                self._refreshed_mono is not None
                and time.monotonic() - self._refreshed_mono < FORCE_DEBOUNCE_S
            )
            if self._valid() and (not force_refresh or recently):
                return str(self._data["access_token"])
            self._refresh()
            return str(self._data["access_token"])

    def _refresh(self) -> None:
        refresh = str(self._data.get("refresh_token") or "")
        if not refresh:
            raise AuthExpired("no Google sign-in is stored; sign in with Google again")
        if not self._client_id or not self._client_secret:
            raise AuthExpired(
                "Google sign-in is not set up (Client ID and secret); set it up and sign in again"
            )
        data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": self._client_id,
            "client_secret": self._client_secret,
        }
        try:
            with httpx.Client(transport=self._transport, timeout=TIMEOUT) as c:
                resp = c.post(self._token_url, data=data)
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"cannot reach Google: {type(exc).__name__}") from exc
        if resp.status_code >= 500 or resp.status_code == 429:
            raise ProviderUnavailable(f"Google sign-in service: HTTP {resp.status_code}")
        if resp.status_code != 200:
            err = _oauth_error(resp)
            problem = explain_google_error(err.error, err.description)
            log.info("Google token refresh refused: %s", err.error)
            raise AuthExpired(f"{problem.title} {problem.message}")
        try:
            body = resp.json()
        except ValueError as exc:
            raise ProviderUnavailable("Google sent an unreadable token answer") from exc
        self.refreshes += 1
        self._refreshed_mono = time.monotonic()
        expiry = self._clock.now() + timedelta(seconds=int(body.get("expires_in") or 3600))
        self._data["access_token"] = str(body["access_token"])
        self._data["expiry"] = expiry.isoformat()
        if body.get("refresh_token"):  # Google rarely rotates it; keep the new one if it does
            self._data["refresh_token"] = str(body["refresh_token"])
        if body.get("scope"):
            self._data["scope"] = str(body["scope"])
        if self._persist is not None:
            self._persist(dump_store(self._data))
