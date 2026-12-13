"""Jinja2 setup shared by all HTML pages. Pages render full documents on normal requests and
only the named partial on HTMX requests (``HX-Request`` header)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from mailhub.domain.theme import color_scheme, inline_style
from mailhub.services.appearance import AppearanceService
from mailhub.web.security import CSRF_COOKIE

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))  # autoescape on for .html


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def render(
    request: Request, template: str, context: dict[str, Any] | None = None, status_code: int = 200
) -> HTMLResponse:
    ctx: dict[str, Any] = {
        "request": request,
        "csrf_token": request.cookies.get(CSRF_COOKIE, ""),
        "is_htmx": is_htmx(request),
        "secret_warning": request.app.state.mh.secret_warning,
    }
    if not ctx["is_htmx"]:
        theme = AppearanceService(request.app.state.mh.sessions).get()
        ctx["theme"] = {
            "preset": theme.preset,
            "style": inline_style(theme),
            "scheme": color_scheme(theme),
        }
    ctx.update(context or {})
    return templates.TemplateResponse(request, template, ctx, status_code=status_code)
