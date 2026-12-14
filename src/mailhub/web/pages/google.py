"""Sign in with Google: start, callback, and the Google Cloud client settings.

``/auth/google/start`` is a normal (session) route. ``/auth/google/callback`` is public (see
``web/security.py``): Google's redirect is a cross-site navigation, so the SameSite=Strict
session cookie is not sent with it. The route acts only on a state that ``start`` created, and
answers with a small page that moves on to the accounts page by itself (a same-site
navigation, so the session cookie is sent again).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from mailhub.config import LOOPBACK_HOST
from mailhub.domain.errors import MailhubError, ValidationError
from mailhub.domain.google import CALLBACK_PATH, GoogleProblem, GoogleSignInError
from mailhub.services.google import GoogleSignIn, UnknownGoogleState
from mailhub.web.templating import render, templates

router = APIRouter()


def _google(request: Request) -> GoogleSignIn:
    service: GoogleSignIn = request.app.state.mh.google
    return service


def _app_url(request: Request, query: dict[str, str] | None = None) -> str:
    port = _google(request).port
    q = f"?{urlencode(query)}" if query else ""
    return f"http://{LOOPBACK_HOST}:{port}/ui/accounts{q}#google"


def section_context(
    request: Request,
    *,
    problem: GoogleProblem | None = None,
    message: str | None = None,
    error: str | None = None,
    form: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "google": _google(request).registration(),
        "google_problem": problem,
        "google_message": message,
        "google_error": error,
        "google_form": form or {},
    }


@router.get("/auth/google/start")
async def start(request: Request, account_id: int | None = None) -> Response:
    g = _google(request)
    try:
        url = await g.start(account_id)
    except GoogleSignInError as exc:
        key = g.stash_problem(exc.problem)
        return RedirectResponse(_app_url(request, {"g_problem": key}), status_code=303)
    except ValidationError as exc:
        key = g.stash_problem(GoogleProblem("unknown", "Google sign-in failed.", str(exc)))
        return RedirectResponse(_app_url(request, {"g_problem": key}), status_code=303)
    return RedirectResponse(url, status_code=303)


@router.get(CALLBACK_PATH)
async def callback(request: Request) -> Response:
    g = _google(request)
    params = {k: v for k, v in request.query_params.items()}
    try:
        outcome = await g.complete(params)
    except UnknownGoogleState as exc:
        return _page(request, "Google sign-in could not be finished", str(exc), _app_url(request))
    except GoogleSignInError as exc:
        return _continue(request, {"g_problem": g.stash_problem(exc.problem)})
    except MailhubError as exc:
        problem = GoogleProblem("unknown", "Google sign-in failed.", str(exc))
        return _continue(request, {"g_problem": g.stash_problem(problem)})
    key = "g_added" if outcome.added else "g_reauth"
    return _continue(request, {key: str(outcome.account_id)})


def _continue(request: Request, query: dict[str, str]) -> HTMLResponse:
    url = _app_url(request, query)
    return _page(request, "Finishing Google sign-in…", "", url, refresh=True)


def _page(
    request: Request, title: str, message: str, back_url: str, *, refresh: bool = False
) -> HTMLResponse:
    """A self-contained page (the app's own scripts and styles are not needed)."""
    ctx = {"title": title, "message": message, "back_url": back_url, "refresh": refresh}
    return templates.TemplateResponse(
        request, "accounts/google_landing.html", ctx, status_code=200 if refresh else 400
    )


@router.post("/ui/accounts/google", response_class=HTMLResponse)
async def save_registration(request: Request) -> Response:
    form = parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)
    client_id = (form.get("client_id") or [""])[0]
    client_secret = (form.get("client_secret") or [""])[0]
    try:
        _google(request).save_registration(client_id, client_secret)
    except ValidationError as exc:
        # The secret is never echoed back into the form.
        ctx = section_context(request, error=str(exc), form={"client_id": client_id})
        return render(request, "accounts/google.html", ctx)
    ctx = section_context(request, message="Saved.")
    return render(request, "accounts/google.html", ctx)


def landing_context(
    request: Request,
    *,
    g_added: int | None,
    g_reauth: int | None,
    g_problem: str | None,
    emails: dict[int, str],
) -> dict[str, Any]:
    """Banners after a Google sign-in came back to the accounts page."""
    problem = _google(request).take_problem(g_problem) if g_problem else None
    message = None
    if g_added is not None and g_added in emails:
        message = f"Signed in with Google and added {emails[g_added]}. The first sync is running."
    elif g_reauth is not None and g_reauth in emails:
        message = f"Signed in with Google again as {emails[g_reauth]}. Syncing resumes."
    return section_context(request, problem=problem, message=message)
