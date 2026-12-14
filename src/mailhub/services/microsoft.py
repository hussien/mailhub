"""Sign in with Microsoft (Microsoft 365 and Outlook.com with OAuth 2.0).

Two connections: Microsoft Graph (recommended, Sprint 5: an ``AccountKind.GRAPH`` account whose
config holds client_id, authority, login and email) or IMAP/SMTP with XOAUTH2 (an IMAP account
with ``auth="xoauth2"``). New sign-ins default to Graph; signing an account in again keeps its
kind (and the scopes that kind needs).

The app is a local web app, so the authorization-code flow runs in the app itself:

1. ``start`` makes an MSAL flow (PKCE + state), keeps it here keyed by ``state`` for ten
   minutes, and returns Microsoft's sign-in URL.
2. Microsoft sends the browser back to ``http://localhost:{port}/auth/microsoft/callback``.
   ``complete`` takes the pending flow for that ``state`` (each state works once), exchanges
   the code, tests the mailbox (Graph, or IMAP and SMTP), and adds the account or signs an
   existing one in again.

The serialized token cache is the account's secret (SecretStore, keyed by ``secret_ref``);
it never goes into the database. The OAuth client is injected (``MicrosoftIdentityLike``), so
this module does not import MSAL.
"""

from __future__ import annotations

import asyncio
import secrets
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.errors import MailhubError, ProviderUnavailable, ValidationError
from mailhub.domain.microsoft import (
    APP_NAME,
    AUTHORITY_KEY,
    CLIENT_ID_KEY,
    CONNECTION_GRAPH,
    CONNECTION_IMAP,
    DEFAULT_AUTHORITY,
    NOT_CONFIGURED,
    OFFICE365,
    AuthStart,
    MicrosoftServers,
    MicrosoftSignInError,
    OAuthFailure,
    SignedIn,
    SignInProblem,
    explain_sign_in_error,
    network_problem,
    normalize_authority,
    normalize_connection,
    redirect_uri,
    scopes_for,
    validate_client_id,
    wrong_account_problem,
)
from mailhub.providers.imap_smtp.config import ImapSmtpConfig
from mailhub.services.accounts import AccountService
from mailhub.storage.models import AccountKind
from mailhub.storage.repos import SettingsRepo

FLOW_TTL = timedelta(minutes=10)
PROBLEM_TTL = timedelta(minutes=10)
MAX_PENDING = 50


class OAuthClient(Protocol):
    def begin(
        self,
        redirect_uri: str,
        *,
        login_hint: str | None = None,
        scopes: Sequence[str] = ...,
    ) -> AuthStart: ...

    def finish(self, flow: dict[str, Any], params: Mapping[str, str]) -> SignedIn: ...


class MicrosoftIdentityLike(Protocol):
    def client(self, client_id: str, authority: str) -> OAuthClient: ...


class UnknownSignInState(ValidationError):
    """The callback's ``state`` is unknown, expired or already used."""


@dataclass(frozen=True)
class AppRegistration:
    client_id: str  # "" when not set
    authority: str
    from_env: bool  # the client ID comes from MAILHUB_MS_CLIENT_ID, not a saved setting

    @property
    def configured(self) -> bool:
        return bool(self.client_id)


@dataclass(frozen=True)
class SignInOutcome:
    account_id: int
    email: str
    added: bool  # False: an existing account was signed in again
    warning: str | None = None  # e.g. "smtp_disabled"


@dataclass
class _Pending:
    flow: dict[str, Any] = field(repr=False)
    expires: datetime
    client_id: str
    authority: str
    account_id: int | None
    connection: str = CONNECTION_GRAPH


class MicrosoftSignIn:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        accounts: AccountService,
        identity: MicrosoftIdentityLike,
        clock: Clock,
        *,
        port: int,
        env_client_id: str = "",
        servers: MicrosoftServers = OFFICE365,
    ) -> None:
        self._sessions = sessions
        self._accounts = accounts
        self._identity = identity
        self._clock = clock
        self.port = port
        self._env_client_id = env_client_id.strip()  # from MAILHUB_MS_CLIENT_ID
        self._servers = servers
        self._pending: dict[str, _Pending] = {}
        self._problems: dict[str, tuple[SignInProblem, datetime]] = {}
        self._lock = threading.Lock()

    # -- settings ------------------------------------------------------------------------

    @property
    def redirect_uri(self) -> str:
        return redirect_uri(self.port)

    def registration(self) -> AppRegistration:
        with self._sessions() as s:
            repo = SettingsRepo(s)
            saved = str(repo.get(CLIENT_ID_KEY) or "")
            authority = str(repo.get(AUTHORITY_KEY) or "") or DEFAULT_AUTHORITY
        if saved:
            return AppRegistration(saved, authority, False)
        env = ""
        if self._env_client_id:
            try:
                env = validate_client_id(self._env_client_id)
            except ValidationError:
                env = ""
        return AppRegistration(env, authority, bool(env))

    def save_registration(self, client_id: str, authority: str = "") -> AppRegistration:
        """Save the Application (client) ID and sign-in authority. An empty client ID clears
        the saved one (the MAILHUB_MS_CLIENT_ID default then applies again)."""
        cid = validate_client_id(client_id) if client_id.strip() else ""
        auth = normalize_authority(authority)
        with self._sessions() as s, s.begin():
            repo = SettingsRepo(s)
            repo.put(CLIENT_ID_KEY, cid or None)
            repo.put(AUTHORITY_KEY, None if auth == DEFAULT_AUTHORITY else auth)
        return self.registration()

    # -- step 1 --------------------------------------------------------------------------

    async def start(self, account_id: int | None = None, connection: str | None = None) -> str:
        """Begin a sign-in: a new account over ``connection`` ("graph", the default, or
        "imap"), or ``account_id`` again (its own kind; ``connection`` is ignored). Returns the
        URL to send the browser to. Raises MicrosoftSignInError when that is not possible."""
        reg = self.registration()
        if not reg.configured:
            raise MicrosoftSignInError(NOT_CONFIGURED)
        hint = None
        client_id, authority = reg.client_id, reg.authority
        conn = normalize_connection(connection)
        if account_id is not None:
            conn = self._connection_of(account_id)
            if conn == CONNECTION_GRAPH:
                cfg = self._accounts.api_config_of(account_id)
                hint = str(cfg.get("email") or "") or None
                # Keep the registration the account was signed in with.
                client_id = str(cfg.get("client_id") or "") or client_id
                authority = str(cfg.get("authority") or "") or authority
            else:
                email, auth = self._accounts.auth_of(account_id)
                hint = email
                config = self._account_config(account_id)
                if auth == "xoauth2" and config.oauth_client_id:
                    client_id = config.oauth_client_id
                    authority = config.oauth_authority or authority
        client = self._identity.client(client_id, authority)
        try:
            begun = await asyncio.to_thread(
                lambda: client.begin(self.redirect_uri, login_hint=hint, scopes=scopes_for(conn))
            )
        except OAuthFailure as exc:
            raise self._error(exc, client_id, conn) from exc
        except ProviderUnavailable as exc:
            raise MicrosoftSignInError(network_problem(str(exc))) from exc
        now = self._clock.now()
        with self._lock:
            self._expire(now)
            if len(self._pending) >= MAX_PENDING:  # never grows without bound
                oldest = min(self._pending, key=lambda k: self._pending[k].expires)
                del self._pending[oldest]
            self._pending[begun.state] = _Pending(
                begun.flow, now + FLOW_TTL, client_id, authority, account_id, conn
            )
        return begun.auth_url

    def _connection_of(self, account_id: int) -> str:
        kind = self._accounts.kind_of(account_id)
        return CONNECTION_GRAPH if kind is AccountKind.GRAPH else CONNECTION_IMAP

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
            raise UnknownSignInState(
                "This sign-in link is unknown, expired or was already used. Start again from "
                "the Accounts page."
            )
        return pending

    def is_pending(self, state: str) -> bool:
        with self._lock:
            p = self._pending.get(state)
            return p is not None and p.expires > self._clock.now()

    # -- step 2 --------------------------------------------------------------------------

    async def complete(self, params: Mapping[str, str]) -> SignInOutcome:
        """Handle Microsoft's redirect. Raises UnknownSignInState for a bad ``state`` (nothing
        is stored) and MicrosoftSignInError with guidance for anything Microsoft refused."""
        pending = self._take(params.get("state", ""))
        if params.get("error"):
            raise self._error(
                OAuthFailure(params["error"], params.get("error_description", "")),
                pending.client_id,
                pending.connection,
            )
        if not params.get("code"):
            raise self._error(
                OAuthFailure("invalid_request", "no code"), pending.client_id, pending.connection
            )
        client = self._identity.client(pending.client_id, pending.authority)
        try:
            signed = await asyncio.to_thread(client.finish, pending.flow, dict(params))
        except OAuthFailure as exc:
            raise self._error(exc, pending.client_id, pending.connection) from exc
        except ProviderUnavailable as exc:
            raise MicrosoftSignInError(network_problem(str(exc))) from exc

        target = pending.account_id
        if target is not None:
            expected = self._expected_email(target)
            if expected.lower() not in (signed.email.lower(), signed.login.lower()):
                raise MicrosoftSignInError(wrong_account_problem(expected, signed.email))
        try:
            if pending.connection == CONNECTION_GRAPH:
                return await self._complete_graph(signed, pending, target)
            return await self._complete_imap(signed, pending, target)
        except MicrosoftSignInError:
            raise
        except MailhubError as exc:
            raise MicrosoftSignInError(
                SignInProblem(
                    "unknown",
                    "Signed in, but the mailbox could not be opened.",
                    str(exc),
                )
            ) from exc

    def _expected_email(self, account_id: int) -> str:
        if self._connection_of(account_id) == CONNECTION_GRAPH:
            return str(self._accounts.api_config_of(account_id).get("email") or "")
        email, _ = self._accounts.auth_of(account_id)
        return email

    async def _complete_graph(
        self, signed: SignedIn, pending: _Pending, target: int | None
    ) -> SignInOutcome:
        config: dict[str, Any] = {
            "client_id": pending.client_id,
            "authority": pending.authority,
            "login": signed.login,
            "email": signed.email,
        }
        if target is None:
            target = self._accounts.find_account(AccountKind.GRAPH, signed.email)
        if target is not None:
            keep = str(self._accounts.api_config_of(target).get("email") or signed.email)
            config["email"] = keep
            warning = await self._accounts.replace_api_credentials(target, signed.cache, config)
            return SignInOutcome(target, keep, False, warning)
        result = await self._accounts.add_api_account(
            AccountKind.GRAPH, signed.email, config, signed.cache, display_name=signed.name
        )
        return SignInOutcome(result.id, signed.email, True, result.warning)

    async def _complete_imap(
        self, signed: SignedIn, pending: _Pending, target: int | None
    ) -> SignInOutcome:
        config = self._config(signed, pending.client_id, pending.authority)
        if target is None:
            target = self._accounts.find_imap_account(signed.email)
        if target is not None:
            keep = self._account_config(target)
            config = ImapSmtpConfig.from_json({**config.to_json(), "email": keep.email})
            warning = await self._accounts.replace_credentials(target, config, signed.cache)
            return SignInOutcome(target, config.email, False, warning)
        result = await self._accounts.add_account(config, signed.cache, display_name=signed.name)
        return SignInOutcome(result.id, config.email, True, result.warning)

    def _config(self, signed: SignedIn, client_id: str, authority: str) -> ImapSmtpConfig:
        srv = self._servers
        return ImapSmtpConfig(
            email=signed.email,
            username=signed.login,
            imap_host=srv.imap_host,
            imap_port=srv.imap_port,
            imap_security=srv.imap_security,
            smtp_host=srv.smtp_host,
            smtp_port=srv.smtp_port,
            smtp_security=srv.smtp_security,
            append_sent=False,  # Exchange saves sent mail itself
            auth="xoauth2",
            oauth_client_id=client_id,
            oauth_authority=authority,
        )

    def _account_config(self, account_id: int) -> ImapSmtpConfig:
        return self._accounts.config_of(account_id)

    @staticmethod
    def _error(
        exc: OAuthFailure, client_id: str, connection: str = CONNECTION_IMAP
    ) -> MicrosoftSignInError:
        problem = explain_sign_in_error(
            exc.error,
            exc.description,
            client_id=client_id,
            app_name=APP_NAME,
            connection=connection,
        )
        return MicrosoftSignInError(problem)

    # -- showing a problem on the app's own page -----------------------------------------

    def stash_problem(self, problem: SignInProblem) -> str:
        """Keep a problem for the accounts page (shown once). Returns its key."""
        key = secrets.token_urlsafe(12)
        now = self._clock.now()
        with self._lock:
            self._expire(now)
            if len(self._problems) >= MAX_PENDING:
                self._problems.clear()
            self._problems[key] = (problem, now + PROBLEM_TTL)
        return key

    def take_problem(self, key: str) -> SignInProblem | None:
        with self._lock:
            self._expire(self._clock.now())
            item = self._problems.pop(key, None)
        return None if item is None else item[0]
