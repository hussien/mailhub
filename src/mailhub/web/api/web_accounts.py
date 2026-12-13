"""Web account endpoints (Outlook on the web in the desktop window).

The desktop window reports the site's notifications and title unread count here, with the
session token as a bearer token (it runs in the same process but calls the server like any
client, so the events reach the page through the normal path).
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from mailhub.services.web_accounts import WebAccountService

router = APIRouter()


class WebAccountOut(BaseModel):
    id: int
    name: str
    email: str
    color: str
    url: str
    provider: str
    notifications: bool
    unread: int


class WebAccountIn(BaseModel):
    name: str = Field(default="", max_length=200)
    email: str = Field(min_length=3, max_length=320)
    preset: str = "m365"
    url: str = Field(default="", max_length=2000)
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")


class WebAddedOut(BaseModel):
    id: int
    warning: str | None = None


class NotificationIn(BaseModel):
    title: str = Field(default="", max_length=10_000)
    body: str = Field(default="", max_length=10_000)


class NotificationOut(BaseModel):
    shown: bool
    unread: int


class TitleUnreadIn(BaseModel):
    count: int | None = Field(default=None, ge=0, lt=1_000_000)


def _svc(request: Request) -> WebAccountService:
    service: WebAccountService = request.app.state.mh.web
    return service


@router.get("/web-accounts")
def list_web_accounts(request: Request) -> list[WebAccountOut]:
    svc = _svc(request)
    return [
        WebAccountOut(**w.__dict__, unread=svc.badge(w.id))  # dataclass fields + badge
        for w in svc.list()
    ]


@router.post("/web-accounts", status_code=201)
def add_web_account(body: WebAccountIn, request: Request) -> WebAddedOut:
    added = _svc(request).add(
        name=body.name, email=body.email, preset=body.preset, url=body.url, color=body.color
    )
    return WebAddedOut(id=added.id, warning=added.warning)


@router.post("/web-accounts/{account_id}/notification")
def notification(account_id: int, body: NotificationIn, request: Request) -> NotificationOut:
    svc = _svc(request)
    shown = svc.notification(account_id, body.title, body.body)
    return NotificationOut(shown=shown, unread=svc.badge(account_id))


@router.put("/web-accounts/{account_id}/title-unread", status_code=204)
def title_unread(account_id: int, body: TitleUnreadIn, request: Request) -> None:
    _svc(request).set_title_unread(account_id, body.count)


@router.post("/web-accounts/{account_id}/seen", status_code=204)
def seen(account_id: int, request: Request) -> None:
    _svc(request).seen(account_id)
