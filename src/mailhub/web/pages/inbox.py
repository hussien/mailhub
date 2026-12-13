"""Inbox pages (Sprint 2, agent A). Owns ``/`` and ``/ui/inbox/...``."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from mailhub.web.templating import render

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
async def home(request: Request) -> HTMLResponse:
    return render(request, "inbox/page.html", {"messages": []})
