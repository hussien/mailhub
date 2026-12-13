"""Compose pages (Sprint 2, agent B). Routes live under /ui/compose.

The compose form renders into ``#reader``. ``compose.js`` autosaves it (every few seconds and
on blur) through ``POST /ui/compose/{draft_id}/save``, which answers JSON: the saved draft, or
HTTP 409 with the server copy on a stale version. Send posts the whole form (save + send in one
request); it is idempotent per draft, so a double click or a retry queues one message.
"""

from __future__ import annotations

import json
from typing import Annotated, Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from mailhub.domain.errors import ValidationError
from mailhub.domain.recipients import split_address_field
from mailhub.services.compose import ComposeService, DraftChanges, DraftConflict, DraftView
from mailhub.web.api.drafts import compose_service, conflict_response
from mailhub.web.templating import render

router = APIRouter(prefix="/ui/compose")

MAX_FORM_BYTES = 6_000_000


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
    )


def _context(svc: ComposeService, draft: DraftView) -> dict[str, Any]:
    accounts = svc.accounts()
    current = next((a for a in accounts if a.id == draft.account_id), None)
    return {
        "draft": draft,
        "accounts": accounts,
        "account": current,
        "to_text": ", ".join(draft.to),
        "cc_text": ", ".join(draft.cc),
        "bcc_text": ", ".join(draft.bcc),
        "show_cc": bool(draft.cc or draft.bcc),
    }


def _page(request: Request, svc: ComposeService, draft: DraftView) -> HTMLResponse:
    template = "compose/sent.html" if draft.sent else "compose/form.html"
    ctx = _context(svc, draft)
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


@router.post("/{draft_id}/send", response_class=HTMLResponse)
async def compose_send(draft_id: int, request: Request) -> HTMLResponse:
    svc = compose_service(request)
    draft = svc.get(draft_id)
    if not draft.sent:  # a repeated send of a sent draft just shows the same result
        form = await _form(request)
        if "version" in form:
            version, changes = _changes(form)
            try:
                svc.update(draft_id, version, changes)
            except DraftConflict as exc:
                resp = render(
                    request,
                    "compose/conflict.html",
                    {"message": str(exc), "current_json": json.dumps(exc.current.to_json())},
                )
                resp.headers["HX-Retarget"] = "#compose-conflict"
                resp.headers["HX-Reswap"] = "outerHTML"
                return resp
    result = svc.send(draft_id)
    resp = render(
        request, "compose/sent.html", {**_context(svc, svc.get(draft_id)), "result": result}
    )
    resp.headers["HX-Trigger"] = "draft-sent"
    return resp


@router.post("/{draft_id}/discard", response_class=HTMLResponse)
def compose_discard(draft_id: int, request: Request) -> Response:
    compose_service(request).delete(draft_id)
    return HTMLResponse('<p class="empty">Draft discarded.</p>')
