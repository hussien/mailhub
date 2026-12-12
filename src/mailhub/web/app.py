"""FastAPI application factory."""

from __future__ import annotations

import secrets
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock, SystemClock
from mailhub.config import Settings
from mailhub.domain.errors import (
    Conflict,
    EmptyScopeError,
    MailhubError,
    NotFound,
    RateLimited,
    ValidationError,
)
from mailhub.security.secrets import SecretStore, open_secret_store
from mailhub.storage.db import make_engine, make_sessionmaker, migrate
from mailhub.web.api import accounts as accounts_api
from mailhub.web.security import CSRF_COOKIE, SESSION_COOKIE, SecurityGuard, _eq


@dataclass
class AppState:
    settings: Settings
    clock: Clock
    engine: Engine
    sessions: sessionmaker[Session]
    secrets: SecretStore
    secret_warning: str | None
    session_token: str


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
    return 500, "error"


def create_app(
    settings: Settings | None = None,
    *,
    clock: Clock | None = None,
    secret_store: SecretStore | None = None,
    session_token: str | None = None,
) -> FastAPI:
    settings = settings or Settings()
    settings.ensure_dirs()
    engine = make_engine(settings.db_url)
    migrate(engine)
    warning: str | None = None
    if secret_store is None:
        secret_store, warning = open_secret_store(settings.data_dir)
    state = AppState(
        settings=settings,
        clock=clock or SystemClock(),
        engine=engine,
        sessions=make_sessionmaker(engine),
        secrets=secret_store,
        secret_warning=warning,
        session_token=session_token or secrets.token_urlsafe(32),
    )

    app = FastAPI(title="mailhub", docs_url=None, redoc_url=None, openapi_url=None)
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

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        notice = f"<p role='status'>{state.secret_warning}</p>" if state.secret_warning else ""
        return (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<title>mailhub</title></head><body><h1>mailhub</h1>"
            f"{notice}<p>Sprint 0 skeleton is running.</p></body></html>"
        )

    app.include_router(accounts_api.router, prefix="/api/v1")
    return app
