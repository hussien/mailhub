"""The Chats tab: chat and meeting apps (Microsoft Teams, Zoom, Google Meet and the user's own).

* ``GET /ui/chat``: opens the app used last (or the first one; the manager when there is none).
* ``GET /ui/chat/{id}``: the slot the desktop window fills with the app's own browser view. In a
  normal browser it shows a card with a link that opens the app in a new tab.
* ``GET /ui/chat/manage``: add an app (built-in or any https address), change its name,
  address, colour, icon and notifications, order the list, remove an app.
* ``GET /ui/chat/sidebar``: the app list in the left pane (icons, names, badges).

Changes answer with ``HX-Trigger: chat-changed`` so the sidebar reloads; the service publishes
``chat.apps`` (forwarded over SSE) for other tabs and the desktop window.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from mailhub.domain.chat_apps import CHAT_PRESETS, MAX_ICON_BYTES
from mailhub.domain.errors import MailhubError
from mailhub.services.chat_apps import ChatAppService
from mailhub.web.templating import is_htmx, render

router = APIRouter()
CHANGED = "chat-changed"


def _svc(request: Request) -> ChatAppService:
    service: ChatAppService = request.app.state.mh.chat
    return service


async def _form(request: Request) -> dict[str, str]:
    form = parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)
    return {k: v[-1] for k, v in form.items()}


def _manager(
    request: Request,
    *,
    notice: str | None = None,
    error: str | None = None,
    error_for: int | None = None,
    draft: dict[str, str] | None = None,
    confirm: int | None = None,
    changed: bool = False,
) -> HTMLResponse:
    svc = _svc(request)
    ctx: dict[str, Any] = {
        "apps": svc.list(),
        "badges": svc.badges(),
        "current": None,
        "presets": CHAT_PRESETS,
        "max_icon": MAX_ICON_BYTES,
        "notice": notice,
        "error": error,
        "error_for": error_for,
        "draft": draft or {},
        "confirm": confirm,
    }
    template = "chat/_manager.html" if is_htmx(request) else "chat/manage.html"
    response = render(request, template, ctx)
    if changed:
        response.headers["HX-Trigger"] = CHANGED
    return response


@router.get("/ui/chat")
def chat_home(request: Request) -> Response:
    svc = _svc(request)
    app_id = svc.last_opened()
    if app_id is None:
        apps = svc.list()
        app_id = apps[0].id if apps else None
    target = f"/ui/chat/{app_id}" if app_id is not None else "/ui/chat/manage"
    return RedirectResponse(target, status_code=303)


@router.get("/ui/chat/manage", response_class=HTMLResponse)
def manage(request: Request, confirm: int | None = None) -> HTMLResponse:
    return _manager(request, confirm=confirm)


@router.get("/ui/chat/sidebar", response_class=HTMLResponse)
def sidebar(request: Request, current: int | None = None) -> HTMLResponse:
    svc = _svc(request)
    ctx = {"apps": svc.list(), "badges": svc.badges(), "current": current}
    return render(request, "chat/_sidebar.html", ctx)


@router.get("/ui/chat/{app_id}", response_class=HTMLResponse)
def chat_app(app_id: int, request: Request) -> HTMLResponse:
    svc = _svc(request)
    a = svc.get(app_id)
    ctx = {"a": a, "apps": svc.list(), "badges": svc.badges(), "current": a.id}
    return render(request, "chat/page.html", ctx)


@router.post("/ui/chat/{app_id}/opened")
def opened(app_id: int, request: Request) -> Response:
    """Opening an app makes it where the Chats tab opens next, and clears its "new" badge."""
    _svc(request).opened(app_id)
    return Response(status_code=204)


@router.post("/ui/chat/apps", response_class=HTMLResponse)
async def add(request: Request) -> HTMLResponse:
    form = await _form(request)
    preset = form.get("preset", "custom")
    # A built-in app comes with its own name, address, colour and icon; the form's other
    # fields are only for "Other app".
    own = preset == "custom"
    try:
        app_id = _svc(request).add(
            preset=preset,
            name=form.get("name", "") if own else "",
            url=form.get("url", "") if own else "",
            color=(form.get("color") or None) if own else None,
            icon=form.get("icon", "") if own else "",
        )
    except MailhubError as exc:
        return _manager(request, error=str(exc), draft=form)
    name = _svc(request).get(app_id).name
    return _manager(request, notice=f"Added {name}.", changed=True)


@router.post("/ui/chat/apps/{app_id}", response_class=HTMLResponse)
async def update(app_id: int, request: Request) -> HTMLResponse:
    form = await _form(request)
    try:
        a = _svc(request).update(
            app_id,
            name=form.get("name", ""),
            url=form.get("url", ""),
            color=form.get("color", ""),
            icon=form.get("icon", ""),
            clear_icon=form.get("clear_icon") == "1",
            notifications=form.get("notifications") == "1",
        )
    except MailhubError as exc:
        return _manager(request, error=str(exc), error_for=app_id)
    return _manager(request, notice=f"Saved {a.name}.", changed=True)


@router.post("/ui/chat/apps/{app_id}/move", response_class=HTMLResponse)
async def move(app_id: int, request: Request) -> HTMLResponse:
    form = await _form(request)
    _svc(request).move(app_id, -1 if form.get("step") == "up" else 1)
    return _manager(request, changed=True)


@router.post("/ui/chat/apps/{app_id}/remove", response_class=HTMLResponse)
def remove(app_id: int, request: Request) -> HTMLResponse:
    svc = _svc(request)
    name = svc.get(app_id).name
    svc.remove(app_id)
    return _manager(request, notice=f"Removed {name} and its sign-in.", changed=True)
