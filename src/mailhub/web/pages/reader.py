"""Reader pages (Sprint 2, agent D). Routes live under /ui/reader.

* ``GET /ui/reader/{id}``: the reading pane (header, actions, thread, attachments, body).
* ``GET /ui/reader/{id}/frame``: the sanitized HTML body as its own document, shown only in a
  sandboxed iframe (no scripts) and served with a strict CSP of its own. The sandbox keeps
  the frame same-origin so the pane's own script (``static/js/reader.js``) can measure the
  body and size the frame to it; nothing can run inside the frame (no ``allow-scripts``,
  ``script-src`` falls back to ``'none'``). Quoted text is folded into ``<details>``.
* ``POST /ui/reader/{id}/flag|unflag|unread|archive``: actions through the outbox.
"""

from __future__ import annotations

import re
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse
from markupsafe import Markup

from mailhub.domain.errors import NotFound
from mailhub.domain.richtext import collapse_quotes
from mailhub.domain.sanitize import linkify, sanitize_html
from mailhub.services.reader import BodyState, ReaderService, ReaderView
from mailhub.web.security import reader_frame_csp
from mailhub.web.tagging import reader_tag_context
from mailhub.web.templating import is_htmx, render

router = APIRouter()
_COLOR = re.compile(r"^#[0-9a-fA-F]{3,8}$")
DEFAULT_COLOR = "#3b82f6"
Remote = Annotated[bool, Query()]


def reader_service(request: Request) -> ReaderService:
    mh = request.app.state.mh

    async def fetch_raw(account_id: int, folder: str, remote_id: str) -> bytes:
        return await mh.sync.worker(account_id).fetch_body(folder, remote_id)  # type: ignore[no-any-return]

    return ReaderService(mh.sessions, mh.clock, mh.actions, fetch_raw, mh.bus)


def _render_view(
    request: Request, view: ReaderView, *, remote: bool, extra: dict[str, Any] | None = None
) -> HTMLResponse:
    remote_blocked = 0
    if view.state is BodyState.READY and view.has_html:
        remote_blocked = sanitize_html(view.html, allow_remote=remote).remote_blocked
    ctx = {
        "v": view,
        "color": view.account_color if _COLOR.match(view.account_color) else DEFAULT_COLOR,
        "remote": remote,
        "remote_blocked": remote_blocked,
        "paragraphs": linkify(view.text) if not view.has_html else [],
        # Tag chips and the Tag control (Sprint 3, tags group: web/tagging.py).
        **reader_tag_context(request, view.message_id, [t.id for t in view.thread]),
        **(extra or {}),
    }
    template = "reader/view.html" if is_htmx(request) else "reader/page.html"
    return render(request, template, ctx)


render_view = _render_view  # used by the tags pages to answer with the reader pane


@router.get("/ui/reader/{message_id}", response_class=HTMLResponse)
async def reader(
    request: Request, message_id: int, remote: Remote = False, wait: int = 0, retry: bool = False
) -> HTMLResponse:
    """``wait``: how often the pane already asked again while a read-only Outlook copy's text
    is being fetched; ``retry``: ask Outlook again after a failure."""
    try:
        view = await reader_service(request).open(message_id, mark_read=wait == 0)
    except NotFound:
        # An Outlook conversation row is replaced by its messages once they are collected.
        newer = request.app.state.mh.web_mail.replacement(message_id)
        if newer is None:
            raise
        view = await reader_service(request).open(newer, mark_read=False)
        message_id = newer
    extra: dict[str, Any] = {}
    if view.read_only and view.state is not BodyState.READY:
        req = request.app.state.mh.web_mail.request_body(message_id, retry=retry)
        if req.state == "ready":  # arrived just now
            view = reader_service(request).view(message_id)
        else:
            extra = {"web_body": req, "wait": max(0, min(wait, WAIT_POLLS))}
    return _render_view(request, view, remote=remote, extra=extra)


WAIT_POLLS = 30  # the pane asks every 2 s while the text is fetched: about a minute


@router.get("/ui/reader/{message_id}/frame", response_class=HTMLResponse)
def reader_frame(request: Request, message_id: int, remote: Remote = False) -> HTMLResponse:
    svc = reader_service(request)
    body = svc.cached_body(message_id)  # never downloads: the pane did that
    if body is None or not body.html.strip():
        clean_html, css = "", ""
    else:
        cleaned = sanitize_html(
            body.html, allow_remote=remote, resolve_cid=lambda cid: svc.inline_image(body, cid)
        )
        clean_html, css = collapse_quotes(cleaned.html), cleaned.css
    response = render(
        request,
        "reader/frame.html",
        # Sanitizer output only (domain/sanitize.py), shown only in the sandboxed frame below.
        {"body_html": Markup(clean_html), "body_css": Markup(css)},  # noqa: S704
    )
    response.headers["Content-Security-Policy"] = reader_frame_csp(allow_remote=remote)
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/ui/reader/{message_id}/flag", response_class=HTMLResponse)
def flag(request: Request, message_id: int) -> HTMLResponse:
    svc = reader_service(request)
    svc.set_flag(message_id, True)
    return _render_view(request, svc.view(message_id), remote=False)


@router.post("/ui/reader/{message_id}/unflag", response_class=HTMLResponse)
def unflag(request: Request, message_id: int) -> HTMLResponse:
    svc = reader_service(request)
    svc.set_flag(message_id, False)
    return _render_view(request, svc.view(message_id), remote=False)


@router.post("/ui/reader/{message_id}/unread", response_class=HTMLResponse)
def mark_unread(request: Request, message_id: int) -> HTMLResponse:
    reader_service(request).mark_unread(message_id)
    return render(request, "reader/notice.html", {"notice": "Marked as unread."})


@router.post("/ui/reader/{message_id}/archive", response_class=HTMLResponse)
def archive(request: Request, message_id: int) -> HTMLResponse:
    reader_service(request).archive(message_id)
    return render(request, "reader/notice.html", {"notice": "Archived."})
