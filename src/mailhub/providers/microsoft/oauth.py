"""Microsoft identity platform through MSAL: the authorization-code flow (PKCE + state) for
signing in, and a token source that refreshes access tokens, either for IMAP/SMTP XOAUTH2
(the Outlook scopes) or for Microsoft Graph (the Graph scopes, Sprint 5).

Everything MSAL-specific stays in this module, behind two small objects:

* ``MsalClient`` (``begin`` / ``finish``) runs the in-app sign-in;
* ``MsalTokenSource`` (``access_token``) gives a valid token for each new connection and
  writes the updated token cache back through ``persist``. It is scope-aware (an account keeps
  the scopes it signed in with) and ``access_token(force_refresh=True)`` skips the cached access
  token after the server refused it (``BearerTokens``, T-SYNC-04).

``MicrosoftIdentity`` makes both. Tests pass a fake with the same two methods.

Tokens are secrets: they are never logged, and the cache that is persisted holds only the
account and refresh-token entries (access and ID tokens are dropped; they are short-lived and
re-obtained on start), which also keeps the value small for OS keychains.
"""

from __future__ import annotations

import json
import logging
import threading
import warnings
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

import msal  # type: ignore[import-untyped]
import requests

from mailhub.domain.errors import AuthExpired, ProviderUnavailable
from mailhub.domain.microsoft import (
    SCOPES,
    AuthStart,
    OAuthFailure,
    SignedIn,
    email_from_claims,
    explain_sign_in_error,
)

log = logging.getLogger(__name__)
Persist = Callable[[str], None]
# Errors after which only a new interactive sign-in helps.
_REAUTH_ERRORS = frozenset(
    {"invalid_grant", "interaction_required", "login_required", "consent_required"}
)
_KEEP_SECTIONS = ("RefreshToken", "Account", "AppMetadata")


class AppFactory(Protocol):
    def __call__(self, client_id: str, *, authority: str, token_cache: Any) -> Any: ...


def _msal_app(client_id: str, *, authority: str, token_cache: Any) -> Any:
    return msal.PublicClientApplication(client_id, authority=authority, token_cache=token_cache)


def slim_cache(serialized: str) -> str:
    """The cache without access and ID tokens: what is stored at rest."""
    try:
        data = json.loads(serialized) if serialized else {}
    except ValueError:
        return ""
    return json.dumps({k: data[k] for k in _KEEP_SECTIONS if k in data}, sort_keys=True)


class MsalClient:
    """The authorization-code flow for one client ID and authority."""

    def __init__(self, client_id: str, authority: str, *, app_factory: AppFactory = _msal_app):
        self.client_id = client_id
        self.authority = authority
        self._factory = app_factory

    def _app(self, cache: Any = None) -> Any:
        try:
            return self._factory(self.client_id, authority=self.authority, token_cache=cache)
        except (requests.RequestException, OSError) as exc:
            raise ProviderUnavailable(f"cannot reach Microsoft: {type(exc).__name__}") from exc
        except ValueError as exc:  # MSAL: authority/tenant discovery failed
            raise OAuthFailure("invalid_authority", str(exc)) from exc

    def begin(
        self,
        redirect_uri: str,
        *,
        login_hint: str | None = None,
        scopes: Sequence[str] = SCOPES,
    ) -> AuthStart:
        app = self._app()
        with warnings.catch_warnings():
            # MSAL suggests response_mode=form_post. The code comes back in the query instead
            # (the usual choice for native apps): a cross-site POST to plain-http localhost
            # trips browser form warnings, and PKCE already binds the code to this app.
            warnings.simplefilter("ignore", UserWarning)
            flow = app.initiate_auth_code_flow(
                list(scopes),
                redirect_uri=redirect_uri,
                login_hint=login_hint,
                prompt=None if login_hint else "select_account",
                response_mode="query",
            )
        if "error" in flow:
            raise OAuthFailure(str(flow["error"]), str(flow.get("error_description", "")))
        return AuthStart(str(flow["auth_uri"]), str(flow["state"]), dict(flow))

    def finish(self, flow: dict[str, Any], params: Mapping[str, str]) -> SignedIn:
        cache = msal.SerializableTokenCache()
        app = self._app(cache)
        try:
            result = app.acquire_token_by_auth_code_flow(flow, dict(params))
        except ValueError as exc:  # state mismatch or a reused flow
            raise OAuthFailure("invalid_request", "the sign-in response did not match") from exc
        except (requests.RequestException, OSError) as exc:
            raise ProviderUnavailable(f"cannot reach Microsoft: {type(exc).__name__}") from exc
        if "error" in result:
            raise OAuthFailure(str(result["error"]), str(result.get("error_description", "")))
        email, login = email_from_claims(result.get("id_token_claims") or {})
        name = str((result.get("id_token_claims") or {}).get("name") or "")
        return SignedIn(email=email, login=login, name=name, cache=slim_cache(cache.serialize()))


class MsalTokenSource:
    """Access tokens for one account, refreshed silently from its stored refresh token."""

    def __init__(
        self,
        client_id: str,
        authority: str,
        username: str,
        cache: str,
        persist: Persist | None = None,
        *,
        app_factory: AppFactory = _msal_app,
        scopes: Sequence[str] = SCOPES,
    ) -> None:
        self._client_id = client_id
        self._scopes = list(scopes)
        self._authority = authority
        self._username = username
        self._cache = msal.SerializableTokenCache()
        if cache:
            self._cache.deserialize(cache)
        self._stored = slim_cache(cache)
        self._persist = persist
        self._factory = app_factory
        self._app: Any = None
        self._lock = threading.Lock()

    def access_token(self, *, force_refresh: bool = False) -> str:
        """A valid access token. ``force_refresh``: the last one was refused (HTTP 401) before
        it expired, so get a new one with the refresh token instead of the cached one."""
        with self._lock:
            try:
                if self._app is None:
                    self._app = self._factory(
                        self._client_id, authority=self._authority, token_cache=self._cache
                    )
                app = self._app
                accounts = app.get_accounts(username=self._username) or app.get_accounts()
                if not accounts:
                    raise AuthExpired("no Microsoft sign-in is stored; sign in again")
                result = app.acquire_token_silent_with_error(
                    self._scopes, account=accounts[0], force_refresh=force_refresh
                )
            except (requests.RequestException, OSError) as exc:
                raise ProviderUnavailable(f"cannot reach Microsoft: {type(exc).__name__}") from exc
            except ValueError as exc:
                raise ProviderUnavailable(f"Microsoft sign-in service: {exc}") from exc
            if not result:
                raise AuthExpired("Microsoft sign-in expired; sign in again")
            if "access_token" not in result:
                error = str(result.get("error", ""))
                problem = explain_sign_in_error(error, str(result.get("error_description", "")))
                if error in _REAUTH_ERRORS or problem.kind in ("expired", "admin_consent"):
                    raise AuthExpired(f"{problem.title} {problem.message}")
                raise ProviderUnavailable(f"Microsoft token refresh failed: {error}")
            self._save()
            return str(result["access_token"])

    def _save(self) -> None:
        """Write the cache back when the refresh token (or account) changed."""
        if self._persist is None or not self._cache.has_state_changed:
            return
        slim = slim_cache(self._cache.serialize())
        self._cache.has_state_changed = False
        if slim != self._stored:
            self._persist(slim)
            self._stored = slim


class MicrosoftIdentity:
    """Makes the MSAL-backed sign-in client and token sources (the production wiring)."""

    def __init__(self, app_factory: AppFactory = _msal_app) -> None:
        self._factory = app_factory

    def client(self, client_id: str, authority: str) -> MsalClient:
        return MsalClient(client_id, authority, app_factory=self._factory)

    def token_source(
        self,
        client_id: str,
        authority: str,
        username: str,
        cache: str,
        persist: Persist | None = None,
        *,
        scopes: Sequence[str] = SCOPES,
    ) -> MsalTokenSource:
        return MsalTokenSource(
            client_id,
            authority,
            username,
            cache,
            persist,
            app_factory=self._factory,
            scopes=scopes,
        )
