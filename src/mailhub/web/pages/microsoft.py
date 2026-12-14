"""Sign in with Microsoft: start, callback, and the app-registration settings.

``/auth/microsoft/start`` is a normal (session) route. ``/auth/microsoft/callback`` is public and
reached on ``localhost:{port}`` (see ``web/security.py``); it only acts on a state that
``start`` created, and always sends the browser back to the app on 127.0.0.1.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from mailhub.config import LOOPBACK_HOST
from mailhub.domain.errors import MailhubError, ValidationError
from mailhub.domain.microsoft import (
    CALLBACK_PATH,
    CONNECTION_GRAPH,
    GRAPH_PERMISSIONS,
    PERMISSIONS,
    REGISTERED_REDIRECT_URI,
    SMTP_DISABLED,
    MicrosoftSignInError,
    SignInProblem,
)
from mailhub.services.microsoft import MicrosoftSignIn, UnknownSignInState
from mailhub.web.templating import render, templates

router = APIRouter()


def _ms(request: Request) -> MicrosoftSignIn:
    service: MicrosoftSignIn = request.app.state.mh.microsoft
    return service


def _app_url(request: Request, query: dict[str, str] | None = None) -> str:
    """The accounts page on the app's own origin (where the session cookie lives)."""
    port = _ms(request).port
    q = f"?{urlencode(query)}" if query else ""
    return f"http://{LOOPBACK_HOST}:{port}/ui/accounts{q}#microsoft"


def section_context(
    request: Request,
    *,
    problem: SignInProblem | None = None,
    message: str | None = None,
    error: str | None = None,
    form: dict[str, str] | None = None,
) -> dict[str, Any]:
    reg = _ms(request).registration()
    return {
        "ms": reg,
        "ms_problem": problem,
        "ms_message": message,
        "ms_error": error,
        "ms_form": form or {},
        "ms_registered_uri": REGISTERED_REDIRECT_URI,
        "ms_permissions": PERMISSIONS,
        "ms_graph_permissions": GRAPH_PERMISSIONS,
        "ms_default_connection": CONNECTION_GRAPH,
    }


@router.get("/auth/microsoft/start")
async def start(
    request: Request, account_id: int | None = None, connection: str | None = None
) -> Response:
    """``connection``: "graph" (default) or "imap" for a new account; an existing account
    (``account_id``) keeps its own kind."""
    ms = _ms(request)
    try:
        url = await ms.start(account_id, connection)
    except MicrosoftSignInError as exc:
        return RedirectResponse(_app_url(request, {"ms_problem": ms.stash_problem(exc.problem)}))
    return RedirectResponse(url, status_code=303)


@router.get(CALLBACK_PATH)
async def callback(request: Request) -> Response:
    ms = _ms(request)
    params = {k: v for k, v in request.query_params.items()}
    try:
        outcome = await ms.complete(params)
    except UnknownSignInState as exc:
        return _error_page(request, str(exc))
    except MicrosoftSignInError as exc:
        key = ms.stash_problem(exc.problem)
        return RedirectResponse(_app_url(request, {"ms_problem": key}), status_code=303)
    except MailhubError as exc:
        problem = SignInProblem("unknown", "Microsoft sign-in failed.", str(exc))
        key = ms.stash_problem(problem)
        return RedirectResponse(_app_url(request, {"ms_problem": key}), status_code=303)
    query = {("ms_added" if outcome.added else "ms_reauth"): str(outcome.account_id)}
    if outcome.warning == "smtp_disabled":
        query["smtp"] = "off"
    return RedirectResponse(_app_url(request, query), status_code=303)


def _error_page(request: Request, message: str) -> HTMLResponse:
    """A self-contained page: on localhost the app's scripts and styles are not served."""
    ctx = {"message": message, "back_url": _app_url(request)}
    return templates.TemplateResponse(
        request, "accounts/microsoft_error.html", ctx, status_code=400
    )


@router.post("/ui/accounts/microsoft", response_class=HTMLResponse)
async def save_registration(request: Request) -> Response:
    form = parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)
    client_id = (form.get("client_id") or [""])[0]
    authority = (form.get("authority") or [""])[0]
    try:
        _ms(request).save_registration(client_id, authority)
    except ValidationError as exc:
        ctx = section_context(
            request, error=str(exc), form={"client_id": client_id, "authority": authority}
        )
        return render(request, "accounts/microsoft.html", ctx)
    return render(request, "accounts/microsoft.html", section_context(request, message="Saved."))


def landing_context(
    request: Request,
    *,
    ms_added: int | None,
    ms_reauth: int | None,
    smtp: str | None,
    ms_problem: str | None,
    emails: dict[int, str],
) -> dict[str, Any]:
    """Banners after a Microsoft sign-in redirected back to the accounts page."""
    problem = _ms(request).take_problem(ms_problem) if ms_problem else None
    message = None
    if ms_added is not None and ms_added in emails:
        message = (
            f"Signed in with Microsoft and added {emails[ms_added]}. The first sync is running."
        )
    elif ms_reauth is not None and ms_reauth in emails:
        message = f"Signed in with Microsoft again as {emails[ms_reauth]}. Syncing resumes."
    if message and smtp == "off":
        problem = SMTP_DISABLED
    return section_context(request, problem=problem, message=message)
