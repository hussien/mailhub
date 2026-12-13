"""FastAPI application factory."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta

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
from mailhub.events import EventBus
from mailhub.providers.base import MailProvider
from mailhub.providers.imap_smtp.adapter import ImapSmtpProvider, check_connection
from mailhub.providers.imap_smtp.config import ImapSmtpConfig
from mailhub.security.secrets import SecretStore, open_secret_store
from mailhub.services.accounts import AccountService
from mailhub.services.mail_actions import MailActions
from mailhub.storage.db import make_engine, make_sessionmaker, migrate
from mailhub.storage.models import Account
from mailhub.sync.engine import SyncEngine
from mailhub.sync.outbox import Outbox
from mailhub.sync.worker import AccountWorker
from mailhub.web import pages
from mailhub.web.api import accounts as accounts_api
from mailhub.web.api import drafts as drafts_api
from mailhub.web.api import messages as messages_api
from mailhub.web.api import search as search_api
from mailhub.web.api import settings as settings_api
from mailhub.web.api import tags as tags_api
from mailhub.web.security import CSRF_COOKIE, SESSION_COOKIE, SecurityGuard, _eq
from mailhub.web.templating import STATIC_DIR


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


def _status_for(exc: MailhubError) -> tuple[int, str]:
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

    def make_provider(account: Account, password: str) -> MailProvider:
        return ImapSmtpProvider(ImapSmtpConfig.from_json(dict(account.config)), password)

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
    accounts = AccountService(sessions, secret_store, sync, the_clock, bus, check_connection)
    holder["accounts"] = accounts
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
        actions=MailActions(sessions, the_clock, on_queued=sync.kick),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        outbox.recover()  # in-flight rows from a crash go back to the queue
        if start_sync:
            sync.start_all()
        yield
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
    app.include_router(pages.router)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    return app
