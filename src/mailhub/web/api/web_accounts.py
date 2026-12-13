"""Web account endpoints (Outlook on the web in the desktop window).

The desktop window reports the site's notifications and title unread count here, with the
session token as a bearer token (it runs in the same process but calls the server like any
client, so the events reach the page through the normal path).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Request
from pydantic import BaseModel, Field

from mailhub.domain.calendar import parse_web_events
from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.web_mail import parse_batch
from mailhub.services.calendar import CalendarService
from mailhub.services.web_accounts import WebAccountService
from mailhub.services.web_mail import WebMailService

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


# -- read-only copies of the site's mail (collected by the desktop window) --------------------


class CollectTargetOut(BaseModel):
    id: int
    base: str
    interval: int


class NeedItemOut(BaseModel):
    remote_id: str
    open_id: str


class CollectedOut(BaseModel):
    inserted: int
    updated: int
    deleted: int
    need_items: list[NeedItemOut]


class CollectStatusIn(BaseModel):
    ok: bool
    detail: str = Field(default="", max_length=2000)


class RefreshIn(BaseModel):
    account_id: int | None = None


class RefreshOut(BaseModel):
    window_open: bool


def _mail(request: Request) -> WebMailService:
    service: WebMailService = request.app.state.mh.web_mail
    return service


@router.get("/web-accounts/collect-targets")
def collect_targets(request: Request) -> list[CollectTargetOut]:
    return [CollectTargetOut(**t.__dict__) for t in _mail(request).targets()]


@router.post("/web-accounts/{account_id}/collected")
def collected(
    account_id: int, request: Request, body: Annotated[dict[str, Any], Body()]
) -> CollectedOut:
    result = _mail(request).ingest(account_id, parse_batch(body))
    return CollectedOut(
        inserted=result.inserted,
        updated=result.updated,
        deleted=result.deleted,
        need_items=[NeedItemOut(remote_id=r, open_id=o) for r, o in result.need_items],
    )


@router.post("/web-accounts/{account_id}/collect-status", status_code=204)
def collect_status(account_id: int, body: CollectStatusIn, request: Request) -> None:
    _mail(request).status(account_id, body.ok, body.detail)


@router.post("/web-accounts/refresh")
def refresh(body: RefreshIn, request: Request) -> RefreshOut:
    return RefreshOut(window_open=_mail(request).request_refresh(body.account_id))


class ItemFailedIn(BaseModel):
    remote_id: str = Field(min_length=1, max_length=500)
    detail: str = Field(default="", max_length=2000)


@router.post("/web-accounts/{account_id}/item-failed", status_code=204)
def item_failed(account_id: int, body: ItemFailedIn, request: Request) -> None:
    _mail(request).item_failed(account_id, body.remote_id, body.detail)


def _outlook(request: Request, account_id: int) -> None:
    """Only an Outlook on the web account has a calendar posted here."""
    if _mail(request).base(account_id) is None:
        raise NotFound(f"web account {account_id} not found")


class CalendarIn(BaseModel):
    """What Outlook on the web's calendar page showed between ``start`` and ``end``."""

    start: datetime
    end: datetime
    events: list[dict[str, Any]] = Field(default_factory=list, max_length=5000)
    # False: these events are added and updated, and none is removed (the page's answer was
    # not known to hold the whole range).
    complete: bool = True


class CalendarOut(BaseModel):
    events: int


class CalendarStatusIn(BaseModel):
    detail: str = Field(default="", max_length=4000)


@router.post("/web-accounts/{account_id}/calendar")
def calendar_collected(account_id: int, body: CalendarIn, request: Request) -> CalendarOut:
    if body.start.tzinfo is None or body.end.tzinfo is None:
        raise ValidationError("start and end need a time zone")
    svc: CalendarService = request.app.state.mh.calendar
    _outlook(request, account_id)
    events, open_ids = parse_web_events(body.events, svc.tz)
    count = svc.ingest_web(
        account_id, events, body.start, body.end, open_ids, complete=body.complete
    )
    return CalendarOut(events=count)


@router.post("/web-accounts/{account_id}/calendar-status", status_code=204)
def calendar_status(account_id: int, body: CalendarStatusIn, request: Request) -> None:
    _outlook(request, account_id)
    svc: CalendarService = request.app.state.mh.calendar
    svc.web_status(
        account_id, " ".join(body.detail.split())[:1500] or "Outlook's calendar did not load."
    )
