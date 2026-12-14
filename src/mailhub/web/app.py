"""FastAPI application factory."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Protocol

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock, SystemClock
from mailhub.config import Settings
from mailhub.domain.errors import (
    AuthExpired,
    Conflict,
    EmptyScopeError,
    MailhubError,
    NotFound,
    ProviderUnavailable,
    RateLimited,
    ValidationError,
)
from mailhub.domain.microsoft import OFFICE365, MicrosoftServers
from mailhub.domain.oauth import BearerTokens
from mailhub.domain.send_safety import ConfirmationRequired, SendingDisabled, SendNotAuthorized
from mailhub.events import EventBus
from mailhub.providers.base import MailProvider
from mailhub.providers.google.oauth import GoogleOAuth
from mailhub.providers.google.wiring import sync_transport
from mailhub.providers.imap_smtp.adapter import (
    Credential,
    ImapSmtpProvider,
    check_connection,
)
from mailhub.providers.imap_smtp.config import ImapSmtpConfig
from mailhub.providers.microsoft.oauth import MicrosoftIdentity
from mailhub.security.secrets import SecretStore, open_secret_store
from mailhub.services.accounts import AccountService
from mailhub.services.activity import ActivityLog
from mailhub.services.attachments import AttachmentService, AutoPrefetch
from mailhub.services.calendar import CalendarService, Fetch, fetch_feed
from mailhub.services.chat_apps import ChatAppService
from mailhub.services.google import GoogleOAuthLike, GoogleSignIn
from mailhub.services.inbox_tabs import KindsBackfill
from mailhub.services.mail_actions import MailActions
from mailhub.services.microsoft import MicrosoftSignIn, OAuthClient
from mailhub.services.reader import ReaderService
from mailhub.services.send_safety import SendSafetyService
from mailhub.services.web_accounts import WebAccountService
from mailhub.services.web_mail import WebMailService
from mailhub.storage.db import make_engine, make_sessionmaker, migrate
from mailhub.storage.models import Account, AccountKind
from mailhub.sync.engine import SyncEngine
from mailhub.sync.outbox import Outbox
from mailhub.sync.worker import AccountWorker
from mailhub.web import pages
from mailhub.web.api import accounts as accounts_api
from mailhub.web.api import attachments as attachments_api
from mailhub.web.api import chat_apps as chat_api
from mailhub.web.api import drafts as drafts_api
from mailhub.web.api import messages as messages_api
from mailhub.web.api import search as search_api
from mailhub.web.api import settings as settings_api
from mailhub.web.api import tags as tags_api
from mailhub.web.api import web_accounts as web_api
from mailhub.web.providers import ApiProviders
from mailhub.web.security import CSRF_COOKIE, SESSION_COOKIE, SecurityGuard, _eq
from mailhub.web.templating import STATIC_DIR


class Identity(Protocol):
    """Microsoft sign-in client and token sources (MSAL in production, a fake in tests)."""

    def client(self, client_id: str, authority: str) -> OAuthClient: ...

    def token_source(
        self,
        client_id: str,
        authority: str,
        username: str,
        cache: str,
        persist: Callable[[str], None] | None = None,
        *,
        scopes: Sequence[str] = ...,
    ) -> BearerTokens: ...


@dataclass
class AppState:
    settings: Settings
    clock: Clock
    engine: Engine
    sessions: sessionmaker[Session]
    secrets: SecretStore
    secret_warning: str | None
    session_token: str
    bus: EventBus
    outbox: Outbox
    sync: SyncEngine
    accounts: AccountService
    actions: MailActions
    microsoft: MicrosoftSignIn
    web: WebAccountService
    web_mail: WebMailService
    activity: ActivityLog
    send_safety: SendSafetyService
    calendar: CalendarService
    chat: ChatAppService
    attachments: AttachmentService
    api: ApiProviders
    google: GoogleSignIn = field(init=False)  # Sprint 5: Sign in with Google (Gmail API)


def _status_for(exc: MailhubError) -> tuple[int, str]:
    if isinstance(exc, ConfirmationRequired):
        return 428, "confirm_required"
    if isinstance(exc, SendingDisabled):
        return 409, "sending_disabled"
    if isinstance(exc, SendNotAuthorized):
        return 403, "not_authorized"
    if isinstance(exc, EmptyScopeError):
        return 400, "empty_scope"
    if isinstance(exc, ValidationError):
        return 400, "validation"
    if isinstance(exc, NotFound):
        return 404, "not_found"
    if isinstance(exc, Conflict):
        return 409, "conflict"
    if isinstance(exc, RateLimited):
        return 429, "rate_limited"
    if isinstance(exc, AuthExpired):
        return 401, "needs_reauth"
    if isinstance(exc, ProviderUnavailable):
        return 503, "provider_unavailable"
    return 500, "error"


def create_app(
    settings: Settings | None = None,
    *,
    clock: Clock | None = None,
    secret_store: SecretStore | None = None,
    session_token: str | None = None,
    start_sync: bool = True,
    microsoft: Identity | None = None,
    microsoft_servers: MicrosoftServers = OFFICE365,
    calendar_fetch: Fetch | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    google_oauth: GoogleOAuthLike | None = None,
) -> FastAPI:
    settings = settings or Settings()
    settings.ensure_dirs()
    engine = make_engine(settings.db_url)
    migrate(engine)
    warning: str | None = None
    if secret_store is None:
        secret_store, warning = open_secret_store(settings.data_dir)
    the_clock = clock or SystemClock()
    sessions = make_sessionmaker(engine)
    bus = EventBus()
    outbox = Outbox(sessions, the_clock, bus)
    holder: dict[str, AccountService] = {}
    identity: Identity = microsoft or MicrosoftIdentity()
    store = secret_store

    def credential(config: ImapSmtpConfig, secret: str, ref: str | None = None) -> Credential:
        """The stored secret is a password, or (xoauth2) a token cache that becomes a token
        source; refreshed caches are written back under the account's secret ref."""
        if config.auth != "xoauth2":
            return secret

        def persist(value: str) -> None:
            if ref is not None:
                store.set(ref, value)

        return identity.token_source(
            config.oauth_client_id,
            config.oauth_authority,
            config.username,
            secret,
            persist if ref is not None else None,
        )

    # Gmail API and Microsoft Graph accounts (Sprint 5); ``http_transport`` routes their HTTP
    # calls to a fake in tests.
    api = ApiProviders(store, http_transport, microsoft=identity)

    def make_provider(account: Account, secret: str) -> MailProvider:
        if account.kind in (AccountKind.GMAIL, AccountKind.GRAPH):
            return api.provider(account, secret)
        config = ImapSmtpConfig.from_json(dict(account.config))
        return ImapSmtpProvider(config, credential(config, secret, account.secret_ref))

    async def test_connection(config: ImapSmtpConfig, secret: str) -> str | None:
        return await check_connection(config, credential(config, secret))

    def make_worker(account_id: int) -> AccountWorker:
        return AccountWorker(
            account_id,
            sessions=sessions,
            password_for=holder["accounts"].password_for,
            provider_factory=make_provider,
            outbox=outbox,
            bus=bus,
            clock=the_clock,
            sync_window=timedelta(days=settings.sync_window_days),
        )

    sync = SyncEngine(sessions, make_worker)
    activity = ActivityLog(sessions, the_clock, settings.activity_dir, bus=bus)
    accounts = AccountService(sessions, secret_store, sync, the_clock, bus, test_connection)
    holder["accounts"] = accounts
    accounts.api_tester = api.check
    accounts.web_profiles = settings.web_profiles_dir
    accounts.web_loopback_http = settings.web_allow_loopback_http
    accounts.activity = activity

    async def fetch_raw(account_id: int, folder: str, remote_id: str) -> bytes:
        return await sync.worker(account_id).fetch_body(folder, remote_id)

    async def fetch_headers(
        account_id: int, folder: str, remote_ids: list[str]
    ) -> list[tuple[str, bytes]]:
        return await sync.worker(account_id).fetch_headers(folder, remote_ids)

    actions = MailActions(sessions, the_clock, on_queued=sync.kick, activity=activity)
    # Bodies downloaded for the attachments list are stored exactly like the reader does.
    body_store = ReaderService(sessions, the_clock, actions, fetch_raw, bus)

    state = AppState(
        settings=settings,
        clock=the_clock,
        engine=engine,
        sessions=sessions,
        secrets=secret_store,
        secret_warning=warning,
        session_token=session_token or secrets.token_urlsafe(32),
        bus=bus,
        outbox=outbox,
        sync=sync,
        accounts=accounts,
        actions=actions,
        microsoft=MicrosoftSignIn(
            sessions,
            accounts,
            identity,
            the_clock,
            port=settings.port,
            env_client_id=settings.ms_client_id,
            servers=microsoft_servers,
        ),
        web=WebAccountService(
            sessions,
            accounts,
            the_clock,
            bus,
            allow_loopback_http=settings.web_allow_loopback_http,
        ),
        web_mail=WebMailService(
            sessions,
            the_clock,
            bus,
            allow_loopback_http=settings.web_allow_loopback_http,
            attached=lambda: accounts.desktop_attached,
        ),
        activity=activity,
        send_safety=SendSafetyService(
            sessions, the_clock, bus=bus, activity=activity, kick=sync.kick
        ),
        calendar=CalendarService(
            sessions,
            secret_store,
            the_clock,
            bus,
            tz=settings.tz,
            fetch=calendar_fetch or fetch_feed,
            allow_loopback_http=settings.web_allow_loopback_http,
            remote=api.calendars,  # Google Calendar and Graph calendars (Sprint 5)
        ),
        chat=ChatAppService(
            sessions, the_clock, bus, allow_loopback_http=settings.web_allow_loopback_http
        ),
        attachments=AttachmentService(
            sessions,
            the_clock,
            fetch_raw,
            cache_dir=settings.attachment_cache_dir,
            cache_bytes=max(1, settings.attachment_cache_mb) * 1024 * 1024,
            store_body=body_store.store_body,
        ),
        api=api,
    )
    # Sign in with Google (Gmail API + Google Calendar). Token exchanges use the same injected
    # transport as the API calls, so tests reach the fake Google; ``google_oauth`` replaces the
    # client (the E2E test points its consent page at a local fake).
    api.google_env_secret = settings.google_client_secret
    api.clock = the_clock
    state.google = GoogleSignIn(
        sessions,
        accounts,
        google_oauth or GoogleOAuth(sync_transport(http_transport), clock=the_clock),
        secret_store,
        the_clock,
        port=settings.port,
        env_client_id=settings.google_client_id,
        env_client_secret=settings.google_client_secret,
    )

    # A new Gmail or Graph account's calendars are listed when it is added (Sprint 5).
    bus.subscribe(state.calendar.on_event)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        outbox.recover()  # in-flight rows from a crash go back to the queue
        prefetcher: AutoPrefetch | None = None
        backfill: KindsBackfill | None = None
        unsubscribe: list[Callable[[], None]] = []
        if start_sync:
            # Light automatic prefetch after sync passes, so the attachments list fills itself.
            prefetcher = AutoPrefetch(state.attachments, the_clock)
            unsubscribe.append(bus.subscribe(prefetcher.on_event))
            # Inbox tabs for mail stored before them: headers read again after a sync pass.
            backfill = KindsBackfill(sessions, fetch_headers, bus)
            unsubscribe.append(bus.subscribe(backfill.on_event))
            sync.start_all()
        yield
        for undo in unsubscribe:
            undo()
        if prefetcher is not None:
            await prefetcher.stop()
        if backfill is not None:
            await backfill.stop()
        await sync.stop_all()

    app = FastAPI(
        title="mailhub", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.state.mh = state
    app.middleware("http")(SecurityGuard(state.session_token, settings.port))

    @app.exception_handler(MailhubError)
    async def _handle(_: Request, exc: MailhubError) -> JSONResponse:
        status, code = _status_for(exc)
        body: dict[str, object] = {"code": code, "message": str(exc)}
        if isinstance(exc, RateLimited) and exc.retry_after is not None:
            body["retry_after"] = exc.retry_after
        if isinstance(exc, ConfirmationRequired):
            body["warnings"] = [w.to_json() for w in exc.warnings]
            body["confirm"] = exc.token
        return JSONResponse(body, status_code=status)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/auth/launch")
    async def launch(token: str) -> RedirectResponse:
        if not _eq(token, state.session_token):
            return RedirectResponse("/healthz", status_code=303)
        resp = RedirectResponse("/", status_code=303)
        cookie_args = {"samesite": "strict", "secure": False, "path": "/"}
        resp.set_cookie(SESSION_COOKIE, state.session_token, httponly=True, **cookie_args)  # type: ignore[arg-type]
        resp.set_cookie(CSRF_COOKIE, secrets.token_urlsafe(24), httponly=False, **cookie_args)  # type: ignore[arg-type]
        return resp

    app.include_router(accounts_api.router, prefix="/api/v1")
    app.include_router(messages_api.router, prefix="/api/v1")
    app.include_router(search_api.router, prefix="/api/v1")
    app.include_router(settings_api.router, prefix="/api/v1")
    app.include_router(tags_api.router, prefix="/api/v1")
    app.include_router(drafts_api.router, prefix="/api/v1")
    app.include_router(web_api.router, prefix="/api/v1")
    app.include_router(chat_api.router, prefix="/api/v1")
    app.include_router(attachments_api.router, prefix="/api/v1")
    app.include_router(pages.router)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    return app
