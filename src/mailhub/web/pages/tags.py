"""Tags pages (Sprint 3, TAG-1..3). Owned by the tags feature group.

* ``GET /ui/tags``: manage tags (create, rename, recolour, delete with a usage warning).
* ``GET /ui/tags/sidebar``: the sidebar filter list, with counts for the account scope.
* ``POST /ui/tags/message/{id}/add|remove/{tag_id}`` and ``/new``: the reader's Tag control;
  answers with the reader pane again.

Changes answer with ``HX-Trigger: tags-changed`` so the list and sidebar reload, and the service
publishes ``tags.changed`` (forwarded over SSE) for other tabs.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from mailhub.domain.errors import MailhubError, NotFound, ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.domain.tags import PALETTE, PALETTE_COLORS, default_color
from mailhub.storage.repos import SettingsRepo
from mailhub.web.deps import DbSession
from mailhub.web.pages.reader import reader_service, render_view
from mailhub.web.tagging import TAGS_CHANGED, tag_service
from mailhub.web.templating import is_htmx, render

router = APIRouter()


async def _form(request: Request) -> dict[str, str]:
    form = parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)
    return {k: v[-1] for k, v in form.items()}


def _manager(
    request: Request,
    *,
    notice: str | None = None,
    errors: list[str] | None = None,
    confirm: dict[str, int] | None = None,
    draft_name: str = "",
    changed: bool = False,
) -> HTMLResponse:
    tags = tag_service(request).list_tags(AccountScope.all())
    ctx: dict[str, Any] = {
        "tags": tags,
        "palette": PALETTE,
        "palette_colors": PALETTE_COLORS,
        "default_color": default_color(t.css_color for t in tags),
        "notice": notice,
        "errors": errors or [],
        "confirm": confirm,
        "draft_name": draft_name,
    }
    template = "tags/_manager.html" if is_htmx(request) else "tags/page.html"
    response = render(request, template, ctx)
    if changed:
        response.headers["HX-Trigger"] = TAGS_CHANGED
    return response


@router.get("/ui/tags", response_class=HTMLResponse)
def tags_page(request: Request) -> HTMLResponse:
    return _manager(request)


@router.get("/ui/tags/manager", response_class=HTMLResponse)
def manager(request: Request) -> HTMLResponse:
    return _manager(request)


@router.post("/ui/tags", response_class=HTMLResponse)
async def create(request: Request) -> HTMLResponse:
    form = await _form(request)
    try:
        t = tag_service(request).create(form.get("name", ""), form.get("color") or None)
    except MailhubError as exc:
        return _manager(request, errors=[str(exc)], draft_name=form.get("name", ""))
    return _manager(request, notice=f"Created tag “{t.name}”.", changed=True)


@router.post("/ui/tags/{tag_id}", response_class=HTMLResponse)
async def update(request: Request, tag_id: int) -> HTMLResponse:
    form = await _form(request)
    try:
        t = tag_service(request).update(
            tag_id, name=form.get("name"), color=form.get("color") or None
        )
    except MailhubError as exc:
        return _manager(request, errors=[str(exc)])
    return _manager(request, notice=f"Saved tag “{t.name}”.", changed=True)


@router.get("/ui/tags/{tag_id}/delete", response_class=HTMLResponse)
def confirm_delete(request: Request, tag_id: int) -> HTMLResponse:
    svc = tag_service(request)
    try:
        svc.get(tag_id)
    except NotFound:
        return _manager(request, errors=["That tag no longer exists."])
    return _manager(request, confirm={"id": tag_id, "count": svc.usage(tag_id)})


@router.post("/ui/tags/{tag_id}/delete", response_class=HTMLResponse)
async def delete(request: Request, tag_id: int) -> HTMLResponse:
    form = await _form(request)
    svc = tag_service(request)
    try:
        name = svc.get(tag_id).name
        raw = form.get("confirm", "")
        n = svc.delete(tag_id, confirm_usage=int(raw) if raw.isdigit() else None)
    except NotFound:
        return _manager(request, errors=["That tag no longer exists."], changed=True)
    except MailhubError as exc:  # usage changed since the warning: warn again
        return _manager(
            request, errors=[str(exc)], confirm={"id": tag_id, "count": svc.usage(tag_id)}
        )
    removed = f" It was removed from {n} message{'s' if n != 1 else ''}." if n else ""
    return _manager(request, notice=f"Deleted tag “{name}”.{removed}", changed=True)


@router.get("/ui/tags/sidebar", response_class=HTMLResponse)
def sidebar(request: Request, db: DbSession) -> HTMLResponse:
    scope, _ = SettingsRepo(db).active_scope()
    return render(request, "tags/_sidebar.html", {"tags": tag_service(request).list_tags(scope)})


# -- reader Tag control ------------------------------------------------------------------------


def _reader(request: Request, message_id: int, **extra: Any) -> HTMLResponse:
    view = reader_service(request).view(message_id)
    response = render_view(request, view, remote=False, extra={"tag_menu_open": True, **extra})
    if not extra.get("tag_error"):
        response.headers["HX-Trigger"] = TAGS_CHANGED
    return response


def _scope(db: DbSession) -> AccountScope:
    return SettingsRepo(db).active_scope()[0]


@router.post("/ui/tags/message/{message_id}/add/{tag_id}", response_class=HTMLResponse)
def add_to_message(request: Request, db: DbSession, message_id: int, tag_id: int) -> HTMLResponse:
    tag_service(request).tag_messages([message_id], tag_id, _scope(db), strict=True)
    return _reader(request, message_id)


@router.post("/ui/tags/message/{message_id}/remove/{tag_id}", response_class=HTMLResponse)
def remove_from_message(
    request: Request, db: DbSession, message_id: int, tag_id: int
) -> HTMLResponse:
    tag_service(request).untag([message_id], tag_id, _scope(db), strict=True)
    return _reader(request, message_id)


@router.post("/ui/tags/message/{message_id}/new", response_class=HTMLResponse)
async def new_on_message(request: Request, db: DbSession, message_id: int) -> HTMLResponse:
    form = await _form(request)
    svc = tag_service(request)
    scope = _scope(db)
    try:
        tag = svc.create_or_get(form.get("name", ""))
    except ValidationError as exc:
        return _reader(request, message_id, tag_error=str(exc))
    svc.tag_messages([message_id], tag.id, scope, strict=True)
    return _reader(request, message_id)
