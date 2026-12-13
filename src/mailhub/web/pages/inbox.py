"""Inbox pages (Sprint 2, agent A). Owns ``/`` and ``/ui/inbox/...``.

``#message-list`` is swapped whole (``outerHTML``) so its ``hx-get`` always carries the folder
and filters being shown; ``scope-changed`` and ``sse:mail.changed`` reload exactly that view.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from mailhub.domain.errors import MailhubError, NotFound, ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.services.mail import ROLE_LABELS, ROLES, MailService, MessageFilters, MessagePage
from mailhub.storage.models import Folder
from mailhub.storage.repos import AccountRepo, SettingsRepo
from mailhub.web.api.messages import run_bulk
from mailhub.web.deps import DbSession
from mailhub.web.templating import render

router = APIRouter()

BULK_BUTTONS: tuple[tuple[str, str], ...] = (
    ("archive", "Archive"),
    ("delete", "Delete"),
    ("mark_read", "Mark read"),
    ("mark_unread", "Mark unread"),
    ("flag", "Flag"),
)
_TRUE = {"1", "true", "on", "yes"}


@dataclass(frozen=True)
class ListState:
    """Which list is shown: a unified folder role or one account's folder, plus filters."""

    folder: str = "inbox"
    folder_id: int | None = None
    unread: bool = False
    flagged: bool = False
    has_attachment: bool = False

    @classmethod
    def from_params(cls, params: dict[str, str]) -> ListState:
        folder = params.get("folder") or "inbox"
        if folder not in ROLES:
            raise ValidationError(f"unknown folder {folder!r}")
        raw_id = params.get("folder_id") or ""
        try:
            folder_id = int(raw_id) if raw_id else None
        except ValueError as exc:
            raise ValidationError("invalid folder id") from exc
        return cls(
            folder=folder,
            folder_id=folder_id,
            unread=params.get("unread", "").lower() in _TRUE,
            flagged=params.get("flagged", "").lower() in _TRUE,
            has_attachment=params.get("has_attachment", "").lower() in _TRUE,
        )

    @property
    def filters(self) -> MessageFilters:
        return MessageFilters(self.unread, self.flagged, self.has_attachment)

    def params(self, **override: Any) -> dict[str, str]:
        values: dict[str, Any] = {
            "folder": self.folder,
            "folder_id": self.folder_id,
            "unread": self.unread,
            "flagged": self.flagged,
            "has_attachment": self.has_attachment,
        }
        values.update(override)
        out: dict[str, str] = {}
        for k, v in values.items():
            if v is None or v is False or v == "":
                continue
            out[k] = "1" if v is True else str(v)
        return out

    def url(self, **override: Any) -> str:
        return "/ui/inbox/list?" + urlencode(self.params(**override))

    @property
    def key(self) -> str:
        return f"folder-{self.folder_id}" if self.folder_id else f"role-{self.folder}"


def format_date(when: datetime, now: datetime) -> str:
    """Compact list date: time today, day and month this year, else the full date (UTC)."""
    if when.date() == now.date():
        return when.strftime("%H:%M")
    if when.year == now.year:
        return f"{when.strftime('%b')} {when.day}"
    return when.strftime("%Y-%m-%d")


def _scope(db: DbSession) -> AccountScope:
    scope, _ = SettingsRepo(db).active_scope()
    return scope


def _title(db: DbSession, state: ListState) -> str:
    if state.folder_id is not None:
        f = db.get(Folder, state.folder_id)
        if f is not None:
            return f.name
    return ROLE_LABELS.get(state.folder, state.folder.title())


def _load(db: DbSession, state: ListState, cursor: str | None) -> MessagePage:
    return MailService(db).list_messages(
        _scope(db),
        folder_role=None if state.folder_id is not None else state.folder,
        folder_id=state.folder_id,
        filters=state.filters,
        cursor=cursor,
    )


def _list_context(
    request: Request, db: DbSession, state: ListState, page: MessagePage, **extra: Any
) -> dict[str, Any]:
    now: datetime = request.app.state.mh.clock.now()
    return {
        "state": state,
        "page": page,
        "title": _title(db, state),
        "self_url": state.url(),
        "more_url": state.url(cursor=page.next_cursor) if page.next_cursor else None,
        "fmt_date": lambda d: format_date(d, now),
        "bulk_buttons": BULK_BUTTONS,
        "filter_links": [
            ("unread", "Unread", state.unread),
            ("flagged", "Flagged", state.flagged),
            ("has_attachment", "Attachments", state.has_attachment),
        ],
        "notice": None,
        "errors": [],
        "first_run": not page.items and not AccountRepo(db).ids(),
        **extra,
    }


@router.get("/", response_class=HTMLResponse)
def home(request: Request) -> HTMLResponse:
    state = ListState()
    return render(request, "inbox/page.html", {"state": state, "list_url": state.url()})


@router.get("/ui/inbox/folders", response_class=HTMLResponse)
def folders(request: Request, db: DbSession) -> HTMLResponse:
    summary = MailService(db).folder_counts(_scope(db))
    roles = [(r, ROLE_LABELS[r], summary.roles.get(r, 0)) for r in ROLES]
    return render(
        request,
        "inbox/_folders.html",
        {"summary": summary, "roles": roles, "role_url": lambda r: ListState(folder=r).url()},
    )


@router.get("/ui/inbox/list", response_class=HTMLResponse)
def message_list(request: Request, db: DbSession) -> HTMLResponse:
    params = dict(request.query_params)
    state = ListState.from_params(params)
    cursor = params.get("cursor") or None
    try:
        page = _load(db, state, cursor)
    except NotFound:  # folder vanished: fall back to the unified inbox
        state = ListState()
        page = _load(db, state, None)
        cursor = None
    ctx = _list_context(request, db, state, page)
    if cursor:  # "Load more": only the next rows (and the next button)
        return render(request, "inbox/_rows.html", ctx)
    return render(request, "inbox/_list.html", ctx)


@router.post("/ui/inbox/bulk", response_class=HTMLResponse)
async def bulk(request: Request, db: DbSession) -> HTMLResponse:
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    flat = {k: v[-1] for k, v in form.items()}
    state = ListState.from_params(flat)
    action = flat.get("action", "")
    notice: str | None = None
    errors: list[str] = []
    try:
        ids = [int(x) for x in form.get("ids", [])]
    except ValueError:
        ids = []
    if not ids:
        errors.append("Select at least one message first.")
    else:
        try:
            result = run_bulk(request, ids, action)
        except MailhubError as exc:
            errors.append(str(exc))
        else:
            emails = {a.id: a.email for a in AccountRepo(db).list(AccountScope.all())}
            for a in result.errors:
                who = emails.get(a.account_id, f"account {a.account_id}")
                errors.append(f"{who}: {a.error}")
            label = dict(BULK_BUTTONS).get(action, action.replace("_", " ").capitalize())
            if result.applied:
                n = len(result.applied)
                notice = f"{label}: {n} message{'s' if n != 1 else ''}."
            if result.missing:
                errors.append(f"{len(result.missing)} selected messages no longer exist.")
    db.expire_all()
    page = _load(db, state, None)
    return render(
        request,
        "inbox/_list.html",
        _list_context(request, db, state, page, notice=notice, errors=errors),
    )
