"""Attachments JSON API and file content (Sprint 4, ATT-1..3).

* ``GET /api/v1/attachments?accounts=&type=&sender=&name=&limit=&offset=``: the list, newest
  message first, in the given scope (else the active scope), plus ``pending`` (messages with
  attachments whose body is not downloaded yet, so their files are not listed).
* ``GET /api/v1/attachments/{id}``: one row (with ``kind`` and ``read_only``).
* ``GET /api/v1/attachments/{id}/content``: the file, streamed from the on-disk cache, always
  as a download (``application/octet-stream``). With ``inline=1`` the same bytes for the
  viewer, only for PDFs (``application/pdf``) and raster images (never SVG); anything else is
  415. Every answer carries nosniff, a sandboxing CSP and ``private, no-store``.
* ``POST /api/v1/attachments/prefetch?accounts=&limit=``: downloads pending bodies.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from mailhub.domain.attachments import PreviewKind, content_disposition, image_type
from mailhub.services.attachments import AttachmentFilter, AttachmentRow, AttachmentService
from mailhub.web.api.messages import resolve_scope
from mailhub.web.deps import DbSession

router = APIRouter()

Accounts = Annotated[str | None, Query()]
CONTENT_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cache-Control": "private, no-store",
}


class AttachmentOut(BaseModel):
    id: int
    message_id: int
    account_id: int
    account_name: str
    account_color: str
    filename: str
    extension: str
    content_type: str
    size: int
    inline: bool
    kind: str
    read_only: bool
    from_addr: str
    subject: str
    date: datetime

    @classmethod
    def of(cls, r: AttachmentRow) -> AttachmentOut:
        return cls(
            id=r.id,
            message_id=r.message_id,
            account_id=r.account_id,
            account_name=r.account_name,
            account_color=r.account_color,
            filename=r.filename,
            extension=r.extension,
            content_type=r.content_type,
            size=r.size,
            inline=r.inline,
            kind=r.kind.value,
            read_only=r.read_only,
            from_addr=r.from_addr,
            subject=r.subject,
            date=r.date,
        )


class AttachmentPageOut(BaseModel):
    items: list[AttachmentOut]
    pending: int


class PrefetchOut(BaseModel):
    downloaded: int
    pending: int


def _service(request: Request) -> AttachmentService:
    svc: AttachmentService = request.app.state.mh.attachments
    return svc


@router.get("/attachments")
def list_attachments(
    request: Request,
    db: DbSession,
    accounts: Accounts = None,
    type: Annotated[str | None, Query()] = None,
    sender: Annotated[str | None, Query(max_length=200)] = None,
    name: Annotated[str | None, Query(max_length=200)] = None,
    include_inline: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AttachmentPageOut:
    scope = resolve_scope(db, accounts)
    svc = _service(request)
    f = AttachmentFilter(
        type=type or None, sender=sender or None, name=name or None, include_inline=include_inline
    )
    rows = svc.find(scope, f, limit=limit, offset=offset)
    return AttachmentPageOut(
        items=[AttachmentOut.of(r) for r in rows], pending=svc.pending_count(scope)
    )


@router.post("/attachments/prefetch")
async def prefetch(
    request: Request,
    db: DbSession,
    accounts: Accounts = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> PrefetchOut:
    scope = resolve_scope(db, accounts)
    svc = _service(request)
    downloaded = await svc.prefetch(scope, limit)
    return PrefetchOut(downloaded=downloaded, pending=svc.pending_count(scope))


@router.get("/attachments/{attachment_id}")
def one(
    request: Request, db: DbSession, attachment_id: int, accounts: Accounts = None
) -> AttachmentOut:
    return AttachmentOut.of(_service(request).get(attachment_id, resolve_scope(db, accounts)))


@router.get("/attachments/{attachment_id}/content", response_model=None)
async def content(
    request: Request,
    db: DbSession,
    attachment_id: int,
    accounts: Accounts = None,
    inline: bool = False,
) -> FileResponse | JSONResponse:
    scope = resolve_scope(db, accounts)
    svc = _service(request)
    media_type = "application/octet-stream"
    if inline:
        row = svc.get(attachment_id, scope)
        if row.kind is PreviewKind.PDF:
            media_type = "application/pdf"
        elif row.kind is PreviewKind.IMAGE:
            media_type = image_type(row.filename, row.content_type)
        if media_type == "application/octet-stream":
            return JSONResponse(
                {"code": "unsupported_media_type", "message": "No in-app preview for this file."},
                status_code=415,
                headers=CONTENT_HEADERS,
            )
    c = await svc.content(attachment_id, scope)
    return FileResponse(
        c.path,
        media_type=media_type,
        headers={
            **CONTENT_HEADERS,
            "Content-Disposition": content_disposition(c.filename, inline=inline),
        },
        background=BackgroundTask(c.discard) if c.temporary else None,
    )
