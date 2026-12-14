"""Server-sent events: forwards the in-process event bus to the browser (``/ui/events``)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

router = APIRouter()
FORWARDED = {
    "mail.changed",
    "calendar.changed",
    "chat.apps",
    "chat.notification",
    "chat.unread",
    "sync.status",
    "send.failed",
    "send.sent",
    "send.held",
    "send.alert",
    "op.failed",
    "account.needs_reauth",
    "account.removed",
    "tags.changed",
    "web.accounts",
    "web.collect",
    "web.notification",
    "web.unread",
}


@router.get("/ui/events")
async def events(request: Request) -> StreamingResponse:
    queue, unsubscribe = request.app.state.mh.bus.queue()

    async def stream() -> AsyncIterator[str]:
        try:
            yield ": connected\n\n"
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(queue.get(), 15)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if event.kind in FORWARDED:
                    yield f"event: {event.kind}\ndata: {json.dumps(event.data, default=str)}\n\n"
        finally:
            unsubscribe()

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"}
    )
