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


@router.post("/drafts/{draft_id}/send")
def send_draft(draft_id: int, request: Request) -> dict[str, Any]:
    return compose_service(request).send(draft_id).to_json()


@router.delete("/drafts/{draft_id}", status_code=204)
def delete_draft(draft_id: int, request: Request) -> Response:
    compose_service(request).delete(draft_id)
    return Response(status_code=204)
