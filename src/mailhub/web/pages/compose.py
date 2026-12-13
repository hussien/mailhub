"""Compose pages (Sprint 2, agent B). Routes live under /ui/compose.

The compose form renders into ``#reader``. ``compose.js`` autosaves it (every few seconds and
on blur) through ``POST /ui/compose/{draft_id}/save``, which answers JSON: the saved draft, or
HTTP 409 with the server copy on a stale version. Send posts the whole form (save + send in one
request); it is idempotent per draft, so a double click or a retry queues one message.

The body is edited as HTML (``editor.js``, Squire): the form carries ``body_html`` and the
server derives the text part. In "Plain text" mode the form carries ``body_text`` only. Inline
images are uploaded on their own (``POST /ui/compose/{id}/images``) and referenced as ``cid:``.
"""

from __future__ import annotations

import json
from typing import Annotated, Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from mailhub.domain.errors import ValidationError
from mailhub.domain.recipients import split_address_field
from mailhub.domain.richtext import text_to_html
from mailhub.domain.send_safety import ConfirmationRequired, SendingDisabled
from mailhub.services.compose import ComposeService, DraftChanges, DraftConflict, DraftView
from mailhub.services.mail_actions import TooLateToUndo
from mailhub.web.api.drafts import compose_service, conflict_response
from mailhub.web.send_intent import user_send_intent
from mailhub.web.templating import render

router = APIRouter(prefix="/ui/compose")

MAX_FORM_BYTES = 6_000_000
MAX_IMAGE_UPLOAD = 5 * 1024 * 1024
# Inline images are served to the editor only: never scripts, never sniffed.
IMAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cache-Control": "private, max-age=3600",
    "X-Content-Type-Options": "nosniff",
}


async def _form(request: Request) -> dict[str, str]:
    raw = await request.body()
    if len(raw) > MAX_FORM_BYTES:
        raise ValidationError("the message is too large")
    parsed = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
    return {k: v[-1] for k, v in parsed.items() if v}


def _changes(form: dict[str, str]) -> tuple[int, DraftChanges]:
    try:
        version = int(form.get("version", ""))
        account_id = int(form["account_id"]) if form.get("account_id") else None
    except ValueError as exc:
        raise ValidationError("invalid form data") from exc

    def field(name: str) -> list[str] | None:
        return split_address_field(form[name]) if name in form else None

    return version, DraftChanges(
        account_id=account_id,
        to=field("to"),
        cc=field("cc"),
        bcc=field("bcc"),
        subject=form.get("subject"),
        body_text=form["body_text"].replace("\r\n", "\n") if "body_text" in form else None,
        body_html=form.get("body_html"),
    )


def _context(request: Request, svc: ComposeService, draft: DraftView) -> dict[str, Any]:
    accounts = svc.accounts()
    current = next((a for a in accounts if a.id == draft.account_id), None)
    sending = request.app.state.mh.send_safety.settings()
    blocked = {a.id: sending.blocked(a.id) or "" for a in accounts}
    return {
        "send_blocked": blocked,
        "blocked_reason": blocked.get(draft.account_id, ""),
        "result": svc.send_state(draft.id) if draft.sent else None,
        "draft": draft,
        "accounts": accounts,
        "account": current,
        "to_text": ", ".join(draft.to),
        "cc_text": ", ".join(draft.cc),
        "bcc_text": ", ".join(draft.bcc),
        "show_cc": bool(draft.cc or draft.bcc),
        # The editor loads this (sanitized on save) HTML; plain drafts open in plain mode.
        "editor_html": draft.body_html
        if draft.body_html is not None
        else text_to_html(draft.body_text),
        "plain": draft.body_html is None,
    }


def _page(request: Request, svc: ComposeService, draft: DraftView) -> HTMLResponse:
    template = "compose/sent.html" if draft.sent else "compose/form.html"
    ctx = _context(request, svc, draft)
    if not request.headers.get("hx-request"):
        ctx["inner"] = template
        template = "compose/page.html"
    return render(request, template, ctx)


@router.get("/new", response_class=HTMLResponse)
def compose_new(
    request: Request, account_id: Annotated[int | None, Query()] = None
) -> HTMLResponse:
    svc = compose_service(request)
    return _page(request, svc, svc.new_draft(account_id))


@router.get("/draft/{draft_id}", response_class=HTMLResponse)
def compose_open(draft_id: int, request: Request) -> HTMLResponse:
    svc = compose_service(request)
    return _page(request, svc, svc.get(draft_id))


@router.get("/{message_id}", response_class=HTMLResponse)
async def compose_reply(
    message_id: int,
    request: Request,
    mode: Annotated[str, Query(pattern="^(reply|reply_all|forward)$")] = "reply",
) -> HTMLResponse:
    svc = compose_service(request)
    return _page(request, svc, await svc.reply_draft(message_id, mode))


@router.post("/{draft_id}/save", response_model=None)
async def compose_save(draft_id: int, request: Request) -> JSONResponse:
    version, changes = _changes(await _form(request))
    try:
        draft = compose_service(request).update(draft_id, version, changes)
    except DraftConflict as exc:
        return conflict_response(exc)
    return JSONResponse(draft.to_json())


def _retarget(resp: HTMLResponse, target: str) -> HTMLResponse:
    resp.headers["HX-Retarget"] = target
    resp.headers["HX-Reswap"] = "outerHTML"
    return resp


@router.post("/{draft_id}/send", response_class=HTMLResponse)
async def compose_send(draft_id: int, request: Request) -> HTMLResponse:
    """The user's Send. Saves the form first, then queues it (or asks to confirm warnings,
    or says why sending is off). The answer shows "Sending in N s… Undo"."""
    svc = compose_service(request)
    draft = svc.get(draft_id)
    form = await _form(request)
    # A repeated send of a sent draft just shows the same result.
    if not draft.sent and "version" in form:
        version, changes = _changes(form)
        try:
            svc.update(draft_id, version, changes)
        except DraftConflict as exc:
            resp = render(
                request,
                "compose/conflict.html",
                {"message": str(exc), "current_json": json.dumps(exc.current.to_json())},
            )
            return _retarget(resp, "#compose-conflict")
    intent = user_send_intent(request, "compose", form.get("confirm"))
    try:
        result = svc.send(draft_id, intent)
    except ConfirmationRequired as exc:
        resp = render(
            request,
            "compose/confirm.html",
            {"warnings": exc.warnings, "token": exc.token, "draft": svc.get(draft_id)},
        )
        return _retarget(resp, "#send-confirm")
    except SendingDisabled as exc:
        resp = render(request, "compose/blocked.html", {"blocked_reason": str(exc)})
        return _retarget(resp, "#compose-send-blocked")
    resp = render(
        request,
        "compose/sent.html",
        {**_context(request, svc, svc.get(draft_id)), "result": result},
    )
    resp.headers["HX-Trigger"] = "draft-sent"
    return resp


@router.post("/{draft_id}/undo", response_class=HTMLResponse)
def compose_undo(draft_id: int, request: Request) -> HTMLResponse:
    """Undo send: the draft opens again exactly as it was sent. Too late: says so."""
    svc = compose_service(request)
    try:
        draft = svc.undo_send(draft_id)
    except TooLateToUndo as exc:
        ctx = {**_context(request, svc, svc.get(draft_id)), "too_late": str(exc)}
        return render(request, "compose/sent.html", ctx)
    ctx = {
        **_context(request, svc, draft),
        "notice": "Sending cancelled. Your message is a draft again.",
    }
    resp = render(request, "compose/form.html", ctx)
    resp.headers["HX-Trigger"] = "send-undone"
    return resp


@router.post("/{draft_id}/images", response_model=None)
async def compose_image_upload(draft_id: int, request: Request) -> JSONResponse:
    """An image pasted, dropped or picked in the editor: the raw bytes, typed by the
    Content-Type header. Answers its Content-ID and the URL the editor shows it from."""
    data = await request.body()
    if len(data) > MAX_IMAGE_UPLOAD:
        raise ValidationError("images can be at most 5 MB each")
    ctype = request.headers.get("content-type", "").split(";")[0]
    name = request.headers.get("x-filename", "")
    cid = compose_service(request).add_image(draft_id, ctype, data, name)
    return JSONResponse(
        {"cid": cid, "url": f"/ui/compose/{draft_id}/images/{cid}"}, status_code=201
    )


@router.get("/{draft_id}/images/{cid}")
def compose_image(draft_id: int, cid: str, request: Request) -> Response:
    ctype, data = compose_service(request).image(draft_id, cid)
    return Response(data, media_type=ctype, headers=IMAGE_HEADERS)


@router.post("/{draft_id}/discard", response_class=HTMLResponse)
def compose_discard(draft_id: int, request: Request) -> Response:
    compose_service(request).delete(draft_id)
    return HTMLResponse('<p class="empty">Draft discarded.</p>')
