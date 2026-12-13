"""Attachments JSON API and file content (Sprint 4, ATT-1..3). Base version: group A adds
the list endpoint, the inline rules and the hardened headers."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse

from mailhub.domain.attachments import content_disposition
from mailhub.storage.repos import SettingsRepo

router = APIRouter()


@router.get("/attachments/{attachment_id}/content")
async def content(request: Request, attachment_id: int) -> FileResponse:
    mh = request.app.state.mh
    with mh.sessions() as s:
        scope, _ = SettingsRepo(s).active_scope()
    c = await mh.attachments.content(attachment_id, scope)
    return FileResponse(
        c.path,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": content_disposition(c.filename),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, no-store",
        },
    )
