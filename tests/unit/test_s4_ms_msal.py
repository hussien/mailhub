"""The MSAL wrapper (T-ACC-01) with the real MSAL library and a fake HTTP client in place of
login.microsoftonline.com: the auth-code flow with PKCE and state, the token cache that is
kept (refresh token only, no access or ID token), silent refresh, and refresh failures."""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import msal  # type: ignore[import-untyped]
import pytest
import requests

from mailhub.domain.errors import AuthExpired, ProviderUnavailable
from mailhub.domain.microsoft import SCOPES, OAuthFailure
from mailhub.providers.microsoft.oauth import MicrosoftIdentity, slim_cache

CID = "0a1b2c3d-1234-5678-9abc-0123456789ab"
AUTHORITY = "https://login.microsoftonline.com/common"
TENANT = "72f988bf-0000-0000-0000-000000000000"
REDIRECT = "http://localhost:8765/auth/microsoft/callback"


def _b64(data: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


@dataclass
class Resp:
    status_code: int
    text: str
    headers: dict[str, str] = field(default_factory=dict)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


@dataclass
class FakeLogin:
    """Just enough of the Microsoft identity platform for MSAL."""

    email: str = "student@uni.example"
    nonce: str = ""
    refresh_error: str | None = None
    offline: bool = False
    posts: list[dict[str, Any]] = field(default_factory=list)
    issued: int = 0

    def get(self, url: str, params: Any = None, headers: Any = None, **_: Any) -> Resp:
        if self.offline:
            raise requests.ConnectionError("offline")
        if url.endswith("/discovery/instance"):
            body = {"tenant_discovery_endpoint": "x", "metadata": []}
            return Resp(200, json.dumps(body))
        assert url.endswith("/v2.0/.well-known/openid-configuration"), url
        base = "https://login.microsoftonline.com/common"
        return Resp(
            200,
            json.dumps(
                {
                    "authorization_endpoint": f"{base}/oauth2/v2.0/authorize",
                    "token_endpoint": f"{base}/oauth2/v2.0/token",
                    "issuer": "https://login.microsoftonline.com/{tenantid}/v2.0",
                    "device_authorization_endpoint": f"{base}/oauth2/v2.0/devicecode",
                }
            ),
        )

    def _tokens(self, with_id: bool) -> dict[str, Any]:
        self.issued += 1
        now = int(time.time())
        out: dict[str, Any] = {
            "token_type": "Bearer",
            "scope": " ".join(SCOPES),
            "expires_in": 3600,
            "access_token": f"AT{self.issued}",
            "refresh_token": f"RT{self.issued}",
            "client_info": _b64({"uid": "user-oid", "utid": TENANT}),
        }
        if with_id:
            claims = {
                "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
                "aud": CID,
                "iat": now,
                "nbf": now,
                "exp": now + 3600,
                "nonce": self.nonce,
                "oid": "user-oid",
                "tid": TENANT,
                "preferred_username": self.email,
                "name": "Stu Dent",
            }
            out["id_token"] = f"{_b64({'alg': 'none'})}.{_b64(claims)}.sig"
        return out

    def post(self, url: str, params: Any = None, data: Any = None, **_: Any) -> Resp:
        if self.offline:
            raise requests.ConnectionError("offline")
        assert url.endswith("/oauth2/v2.0/token"), url
        self.posts.append(dict(data))
        if data["grant_type"] == "authorization_code":
            assert data["code"] == "the-code"
            assert data["redirect_uri"] == REDIRECT
            assert data["code_verifier"]  # PKCE
            assert "client_secret" not in data  # public client
            return Resp(200, json.dumps(self._tokens(True)))
        assert data["grant_type"] == "refresh_token"
        if self.refresh_error:
            body = {
                "error": self.refresh_error,
                "error_description": "AADSTS70008: The refresh token has expired.",
            }
            return Resp(400, json.dumps(body))
        return Resp(200, json.dumps(self._tokens(False)))

    def close(self) -> None:
        pass


def identity(login: FakeLogin) -> MicrosoftIdentity:
    def factory(client_id: str, *, authority: str, token_cache: Any) -> Any:
        return msal.PublicClientApplication(
            client_id, authority=authority, token_cache=token_cache, http_client=login
        )

    return MicrosoftIdentity(factory)


def sign_in(login: FakeLogin) -> str:
    client = identity(login).client(CID, AUTHORITY)
    start = client.begin(REDIRECT)
    q = parse_qs(urlsplit(start.auth_url).query)
    assert q["client_id"] == [CID]
    assert q["redirect_uri"] == [REDIRECT]
    assert q["state"] == [start.state]
    assert q["code_challenge_method"] == ["S256"]
    assert q["prompt"] == ["select_account"]
    scopes = q["scope"][0].split()
    assert set(SCOPES) <= set(scopes) and "offline_access" in scopes
    login.nonce = q["nonce"][0]
    signed = client.finish(start.flow, {"code": "the-code", "state": start.state})
    assert signed.email == signed.login == login.email
    assert signed.name == "Stu Dent"
    return signed.cache


def test_t_acc_01_ms_msal_flow_and_stored_cache() -> None:
    login = FakeLogin()
    cache = sign_in(login)
    data = json.loads(cache)
    assert set(data) <= {"RefreshToken", "Account", "AppMetadata"}
    assert "RT1" in cache and "AT1" not in cache  # no access token at rest


def test_t_acc_01_ms_msal_wrong_state_and_error() -> None:
    login = FakeLogin()
    client = identity(login).client(CID, AUTHORITY)
    start = client.begin(REDIRECT, login_hint="a@b.c")
    assert "login_hint=a%40b.c" in start.auth_url and "prompt" not in start.auth_url
    with pytest.raises(OAuthFailure):
        client.finish(start.flow, {"code": "the-code", "state": "other"})
    start = client.begin(REDIRECT)
    with pytest.raises(OAuthFailure) as err:
        client.finish(
            start.flow,
            {"state": start.state, "error": "access_denied", "error_description": "AADSTS65004"},
        )
    assert err.value.error == "access_denied"


def test_t_acc_01_ms_msal_offline() -> None:
    login = FakeLogin(offline=True)
    with pytest.raises(ProviderUnavailable):
        identity(login).client(CID, AUTHORITY).begin(REDIRECT)


def test_t_acc_01_ms_token_source_refresh_and_persist() -> None:
    login = FakeLogin()
    cache = sign_in(login)
    saved: list[str] = []
    src = identity(login).token_source(CID, AUTHORITY, login.email, cache, saved.append)
    assert src.access_token() == "AT2"  # no access token stored: refreshed with RT1
    assert login.posts[-1]["refresh_token"] == "RT1"
    assert len(saved) == 1 and "RT2" in saved[0] and "AT2" not in saved[0]
    assert src.access_token() == "AT2"  # cached in memory until near expiry
    assert len(login.posts) == 2 and len(saved) == 1
    # A new source (app restart) starts from the persisted cache.
    src2 = identity(login).token_source(CID, AUTHORITY, login.email, saved[-1], saved.append)
    assert src2.access_token() == "AT3"
    assert login.posts[-1]["refresh_token"] == "RT2"


def test_t_acc_01_ms_token_source_refresh_failure_needs_reauth() -> None:
    login = FakeLogin()
    cache = sign_in(login)
    login.refresh_error = "invalid_grant"
    src = identity(login).token_source(CID, AUTHORITY, login.email, cache)
    with pytest.raises(AuthExpired, match="expired"):
        src.access_token()
    with pytest.raises(AuthExpired):  # nothing stored at all
        identity(login).token_source(CID, AUTHORITY, login.email, "").access_token()


def test_t_acc_01_ms_token_source_offline_is_temporary() -> None:
    login = FakeLogin()
    cache = sign_in(login)
    login.offline = True
    src = identity(login).token_source(CID, AUTHORITY, login.email, cache)
    with pytest.raises(ProviderUnavailable):
        src.access_token()


def test_t_acc_01_ms_slim_cache_handles_bad_input() -> None:
    assert slim_cache("not json") == ""
    assert slim_cache("") == "{}"
