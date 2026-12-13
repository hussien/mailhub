"""Drafts JSON API: create, read, save with optimistic locking, send (idempotent), delete."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from mailhub.services.compose import (
    ComposeService,
    DraftChanges,
    DraftConflict,
    DraftFields,
    DraftView,
)
from mailhub.web.deps import Scope
from mailhub.web.send_intent import user_send_intent

router = APIRouter()


def compose_service(request: Request) -> ComposeService:
    """ComposeService wired to the app. Originals are fetched through the account's own sync
    worker (to read Reply-To and the full body for quoting)."""
    state = request.app.state.mh

    async def fetch_raw(account_id: int, folder: str, remote_id: str) -> bytes:
        provider = state.sync.worker(account_id)._provider()
        data: bytes = await provider.fetch_body(folder, remote_id)
        return data

    return ComposeService(state.sessions, state.clock, state.actions, fetch_raw)


def conflict_response(exc: DraftConflict) -> JSONResponse:
    """HTTP 409 with the server copy, so the client can offer "keep mine / take theirs"."""
    return JSONResponse(
        {"code": "conflict", "message": str(exc), "current": exc.current.to_json()},
        status_code=409,
    )


class DraftIn(BaseModel):
    mode: str = Field(default="new", pattern="^(new|reply|reply_all|forward)$")
    reply_to_message_id: int | None = None
    account_id: int | None = None
    to: list[str] | None = None
    cc: list[str] | None = None
    bcc: list[str] | None = None
    subject: str | None = Field(default=None, max_length=998)
    body_text: str | None = Field(default=None, max_length=5_000_000)
    body_html: str | None = Field(default=None, max_length=5_000_000)


class DraftPatch(BaseModel):
    version: int = Field(ge=1)
    account_id: int | None = None
    to: list[str] | None = None
    cc: list[str] | None = None
    bcc: list[str] | None = None
    subject: str | None = Field(default=None, max_length=998)
    body_text: str | None = Field(default=None, max_length=5_000_000)
    body_html: str | None = Field(default=None, max_length=5_000_000)


def _out(d: DraftView) -> dict[str, Any]:
    return d.to_json()


@router.get("/drafts")
def list_drafts(request: Request, scope: Scope) -> list[dict[str, Any]]:
    return [_out(d) for d in compose_service(request).list_drafts(scope)]


@router.post("/drafts", status_code=201)
async def create_draft(body: DraftIn, request: Request) -> dict[str, Any]:
    fields = DraftFields(
        account_id=body.account_id,
        to=body.to,
        cc=body.cc,
        bcc=body.bcc,
        subject=body.subject,
        body_text=body.body_text,
        body_html=body.body_html,
        mode=body.mode,
        reply_to_message_id=body.reply_to_message_id,
    )
    return _out(await compose_service(request).create(fields))


@router.get("/drafts/{draft_id}")
def get_draft(draft_id: int, request: Request) -> dict[str, Any]:
    return _out(compose_service(request).get(draft_id))


@router.patch("/drafts/{draft_id}", response_model=None)
def patch_draft(draft_id: int, body: DraftPatch, request: Request) -> dict[str, Any] | Response:
    changes = DraftChanges(
        account_id=body.account_id,
        to=body.to,
        cc=body.cc,
        bcc=body.bcc,
        subject=body.subject,
        body_text=body.body_text,
        body_html=body.body_html,
    )
    try:
        return _out(compose_service(request).update(draft_id, body.version, changes))
    except DraftConflict as exc:
        return conflict_response(exc)


class SendIn(BaseModel):
    # The "Send anyway" token from a 428 answer, after the user saw its warnings.
    confirm: str | None = Field(default=None, max_length=100)


@router.post("/drafts/{draft_id}/send")
def send_draft(draft_id: int, request: Request, body: SendIn | None = None) -> dict[str, Any]:
    """Queue the draft (the user's Send action). Answers 428 with ``warnings`` and a
    ``confirm`` token when the user must confirm first; 409 ``sending_disabled`` when sending
    is turned off. The message waits for the undo delay (``undo_seconds``) before it leaves."""
    intent = user_send_intent(request, "api", body.confirm if body else None)
    return compose_service(request).send(draft_id, intent).to_json()


@router.get("/drafts/{draft_id}/send-state")
def send_state(draft_id: int, request: Request) -> dict[str, Any]:
    state = compose_service(request).send_state(draft_id)
    return state.to_json() if state else {"draft_id": draft_id, "status": "draft"}


@router.post("/drafts/{draft_id}/undo")
def undo_send(draft_id: int, request: Request) -> dict[str, Any]:
    """Undo send: the draft comes back unchanged. 409 once it is too late."""
    return _out(compose_service(request).undo_send(draft_id))


@router.get("/drafts/{draft_id}/warnings")
def draft_warnings(draft_id: int, request: Request) -> list[dict[str, str]]:
    return [w.to_json() for w in compose_service(request).warnings(draft_id)]


@router.delete("/drafts/{draft_id}", status_code=204)
def delete_draft(draft_id: int, request: Request) -> Response:
    compose_service(request).delete(draft_id)
    return Response(status_code=204)
