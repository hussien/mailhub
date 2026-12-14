"""Chat app endpoints (the Chats tab: Teams, Zoom, Google Meet and other web apps).

The desktop window reads an app's address here and reports the site's notifications and title
unread count, with the session token as a bearer token (like web accounts).
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from mailhub.services.chat_apps import ChatAppService

router = APIRouter()


class ChatAppOut(BaseModel):
    id: int
    preset: str
    name: str
    url: str
    color: str
    notifications: bool
    unread: int


class ChatAppIn(BaseModel):
    preset: str = "custom"
    name: str = Field(default="", max_length=200)
    url: str = Field(default="", max_length=2000)
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")


class AddedOut(BaseModel):
    id: int


class NotificationIn(BaseModel):
    title: str = Field(default="", max_length=10_000)
    body: str = Field(default="", max_length=10_000)


class NotificationOut(BaseModel):
    shown: bool
    unread: int


class TitleUnreadIn(BaseModel):
    count: int | None = Field(default=None, ge=0, lt=1_000_000)


def _svc(request: Request) -> ChatAppService:
    service: ChatAppService = request.app.state.mh.chat
    return service


def _out(svc: ChatAppService, app_id: int) -> ChatAppOut:
    a = svc.get(app_id)
    return ChatAppOut(
        id=a.id,
        preset=a.preset,
        name=a.name,
        url=a.url,
        color=a.color,
        notifications=a.notifications,
        unread=svc.badge(a.id),
    )


@router.get("/chat-apps")
def list_chat_apps(request: Request) -> list[ChatAppOut]:
    svc = _svc(request)
    return [_out(svc, a.id) for a in svc.list()]


@router.get("/chat-apps/{app_id}")
def get_chat_app(app_id: int, request: Request) -> ChatAppOut:
    return _out(_svc(request), app_id)


@router.post("/chat-apps", status_code=201)
def add_chat_app(body: ChatAppIn, request: Request) -> AddedOut:
    app_id = _svc(request).add(preset=body.preset, name=body.name, url=body.url, color=body.color)
    return AddedOut(id=app_id)


@router.delete("/chat-apps/{app_id}", status_code=204)
def remove_chat_app(app_id: int, request: Request) -> None:
    _svc(request).remove(app_id)


@router.post("/chat-apps/{app_id}/notification")
def notification(app_id: int, body: NotificationIn, request: Request) -> NotificationOut:
    svc = _svc(request)
    shown = svc.notification(app_id, body.title, body.body)
    return NotificationOut(shown=shown, unread=svc.badge(app_id))


@router.put("/chat-apps/{app_id}/title-unread", status_code=204)
def title_unread(app_id: int, body: TitleUnreadIn, request: Request) -> None:
    _svc(request).set_title_unread(app_id, body.count)
