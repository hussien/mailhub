"""Sign in with Google (Gmail through the Gmail API, plus Google Calendar, Sprint 5).

The installed-app flow runs in the app itself:

1. ``start`` makes a PKCE verifier and a state, keeps them here keyed by ``state`` for ten
   minutes, and returns Google's consent URL.
2. Google sends the browser back to ``http://127.0.0.1:{port}/auth/google/callback``.
   ``complete`` takes the pending sign-in for that ``state`` (each state works once),
   exchanges the code, checks that Gmail access was granted, and adds the Gmail account or
   signs an existing one in again (refusing a different Google account).

The app's registration is the user's own Google Cloud "Desktop app" client: the Client ID is
a setting, the Client secret lives in the SecretStore (never the database, never logged).
An account's ``config`` holds ``client_id`` and ``email`` only; its token store is its secret.
The OAuth client is injected (``GoogleOAuthLike``): services never import providers.
"""

from __future__ import annotations

import asyncio
import secrets
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.errors import MailhubError, ProviderUnavailable, ValidationError
from mailhub.domain.google import (
    CLIENT_ID_KEY,
    CLIENT_SECRET_REF,
    MISSING_SCOPE,
    NOT_CONFIGURED,
    GoogleAuthStart,
    GoogleOAuthError,
    GoogleProblem,
    GoogleSignedIn,
    GoogleSignInError,
    explain_google_error,
    has_gmail_scope,
    network_problem,
    redirect_uri,
    validate_client_id,
    validate_client_secret,
    wrong_account_problem,
)
from mailhub.security.secrets import SecretStore
from mailhub.services.accounts import AccountService
from mailhub.storage.models import AccountKind
from mailhub.storage.repos import SettingsRepo

FLOW_TTL = timedelta(minutes=10)
PROBLEM_TTL = timedelta(minutes=10)
MAX_PENDING = 50


class GoogleOAuthLike(Protocol):
    def begin(
        self, client_id: str, redirect_uri: str, *, login_hint: str | None = None
    ) -> GoogleAuthStart: ...

    def finish(
        self, client_id: str, client_secret: str, redirect_uri: str, code: str, verifier: str
    ) -> GoogleSignedIn: ...


class UnknownGoogleState(ValidationError):
    """The callback's ``state`` is unknown, expired or already used."""


@dataclass(frozen=True)
class GoogleRegistration:
    client_id: str  # "" when not set
    has_secret: bool
    from_env: bool  # the client ID comes from MAILHUB_GOOGLE_CLIENT_ID

    @property
    def configured(self) -> bool:
        return bool(self.client_id) and self.has_secret


@dataclass(frozen=True)
class GoogleOutcome:
    account_id: int
    email: str
    added: bool  # False: an existing account was signed in again


@dataclass
class _Pending:
    verifier: str = field(repr=False)
    expires: datetime
    client_id: str
    account_id: int | None


class GoogleSignIn:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        accounts: AccountService,
        oauth: GoogleOAuthLike,
        secrets_store: SecretStore,
        clock: Clock,
        *,
        port: int,
        env_client_id: str = "",
        env_client_secret: str = "",
    ) -> None:
        self._sessions = sessions
        self._accounts = accounts
        self._oauth = oauth
        self._secrets = secrets_store
        self._clock = clock
        self.port = port
        self._env_client_id = env_client_id.strip()
        self._env_client_secret = env_client_secret.strip()
        self._pending: dict[str, _Pending] = {}
        self._problems: dict[str, tuple[GoogleProblem, datetime]] = {}
        self._lock = threading.Lock()

    # -- settings ------------------------------------------------------------------------

    @property
    def redirect_uri(self) -> str:
        return redirect_uri(self.port)

    def _saved_secret(self) -> str:
        return self._secrets.get(CLIENT_SECRET_REF) or ""

    def client_secret(self) -> str:
        return self._saved_secret() or self._env_client_secret

    def registration(self) -> GoogleRegistration:
        with self._sessions() as s:
            saved = str(SettingsRepo(s).get(CLIENT_ID_KEY) or "")
        has_secret = bool(self.client_secret())
        if saved:
            return GoogleRegistration(saved, has_secret, False)
        env = ""
        if self._env_client_id:
            try:
                env = validate_client_id(self._env_client_id)
            except ValidationError:
                env = ""
        return GoogleRegistration(env, has_secret, bool(env))

    def save_registration(self, client_id: str, client_secret: str) -> GoogleRegistration:
        """Save the Client ID (a setting) and Client secret (SecretStore). An empty secret
        keeps the saved one; an empty Client ID clears both (environment defaults apply)."""
        if not client_id.strip():
            if client_secret.strip():
                raise ValidationError("Enter the Client ID that goes with this secret.")
            with self._sessions() as s, s.begin():
                SettingsRepo(s).put(CLIENT_ID_KEY, None)
            self._secrets.delete(CLIENT_SECRET_REF)
            return self.registration()
        cid = validate_client_id(client_id)
        secret = client_secret.strip()
        if secret:
            secret = validate_client_secret(secret)
        elif not self._saved_secret():
            raise ValidationError("Enter the Client secret too.")
        if secret:
            self._secrets.set(CLIENT_SECRET_REF, secret)
        with self._sessions() as s, s.begin():
            SettingsRepo(s).put(CLIENT_ID_KEY, cid)
        return self.registration()

    # -- step 1 --------------------------------------------------------------------------

    async def start(self, account_id: int | None = None) -> str:
        """Begin a sign-in (a new account, or ``account_id`` again). Returns Google's URL."""
        reg = self.registration()
        if not reg.configured:
            raise GoogleSignInError(NOT_CONFIGURED)
        hint = None
        if account_id is not None:
            if self._accounts.kind_of(account_id) is not AccountKind.GMAIL:
                raise ValidationError("This account does not sign in with Google.")
            hint, _ = self._accounts.auth_of(account_id)
        begun = await asyncio.to_thread(
            self._oauth.begin, reg.client_id, self.redirect_uri, login_hint=hint
        )
        now = self._clock.now()
        with self._lock:
            self._expire(now)
            if len(self._pending) >= MAX_PENDING:
                oldest = min(self._pending, key=lambda k: self._pending[k].expires)
                del self._pending[oldest]
            self._pending[begun.state] = _Pending(
                begun.verifier, now + FLOW_TTL, reg.client_id, account_id
            )
        return begun.auth_url

    def _expire(self, now: datetime) -> None:
        for k in [k for k, p in self._pending.items() if p.expires <= now]:
            del self._pending[k]
        for k in [k for k, (_, exp) in self._problems.items() if exp <= now]:
            del self._problems[k]

    def _take(self, state: str) -> _Pending:
        now = self._clock.now()
        with self._lock:
            self._expire(now)
            pending = self._pending.pop(state, None) if state else None
        if pending is None:
            raise UnknownGoogleState(
                "This sign-in link is unknown, expired or was already used. Start again from "
                "the Accounts page."
            )
        return pending

    def is_pending(self, state: str) -> bool:
        with self._lock:
            p = self._pending.get(state)
            return p is not None and p.expires > self._clock.now()

    # -- step 2 --------------------------------------------------------------------------

    async def complete(self, params: Mapping[str, str]) -> GoogleOutcome:
        """Handle Google's redirect. Raises UnknownGoogleState for a bad ``state`` and
        GoogleSignInError with guidance for anything else; on failure nothing is stored."""
        pending = self._take(params.get("state", ""))
        if params.get("error"):
            raise GoogleSignInError(
                explain_google_error(params["error"], params.get("error_description", ""))
            )
        code = params.get("code", "")
        if not code:
            raise GoogleSignInError(explain_google_error("invalid_request", "no code"))
        secret = self.client_secret()
        if not secret:
            raise GoogleSignInError(NOT_CONFIGURED)
        try:
            signed = await asyncio.to_thread(
                self._oauth.finish,
                pending.client_id,
                secret,
                self.redirect_uri,
                code,
                pending.verifier,
            )
        except GoogleOAuthError as exc:
            raise GoogleSignInError(explain_google_error(exc.error, exc.description)) from exc
        except ProviderUnavailable as exc:
            raise GoogleSignInError(network_problem(str(exc))) from exc
        if not has_gmail_scope(signed.scopes):
            raise GoogleSignInError(MISSING_SCOPE)

        target = pending.account_id
        if target is not None:
            expected, _ = self._accounts.auth_of(target)
            if expected.lower() != signed.email.lower():
                raise GoogleSignInError(wrong_account_problem(expected, signed.email))
        else:
            target = self._accounts.find_account(AccountKind.GMAIL, signed.email)
        try:
            if target is not None:
                config = {
                    **self._accounts.api_config_of(target),
                    "client_id": pending.client_id,
                }
                await self._accounts.replace_api_credentials(target, signed.store, config)
                return GoogleOutcome(target, str(config.get("email") or signed.email), False)
            config = {"client_id": pending.client_id, "email": signed.email}
            result = await self._accounts.add_api_account(
                AccountKind.GMAIL,
                signed.email,
                config,
                signed.store,
                display_name=signed.name or signed.email,
            )
        except MailhubError as exc:
            raise GoogleSignInError(
                GoogleProblem(
                    "unknown", "Signed in with Google, but Gmail could not be opened.", str(exc)
                )
            ) from exc
        return GoogleOutcome(result.id, signed.email, True)

    # -- showing a problem on the app's own page -----------------------------------------

    def stash_problem(self, problem: GoogleProblem) -> str:
        key = secrets.token_urlsafe(12)
        now = self._clock.now()
        with self._lock:
            self._expire(now)
            if len(self._problems) >= MAX_PENDING:
                self._problems.clear()
            self._problems[key] = (problem, now + PROBLEM_TTL)
        return key

    def take_problem(self, key: str) -> GoogleProblem | None:
        with self._lock:
            self._expire(self._clock.now())
            item = self._problems.pop(key, None)
        return None if item is None else item[0]
