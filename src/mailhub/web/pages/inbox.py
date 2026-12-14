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
from mailhub.domain.mail_kinds import TAB_HINTS, TAB_LABELS, InboxTab, parse_tabs, tabs_param
from mailhub.domain.scope import AccountScope
from mailhub.domain.tags import parse_tag_ids
from mailhub.services.mail import ROLE_LABELS, ROLES, MailService, MessageFilters, MessagePage
from mailhub.services.tags import TAG_ACTIONS
from mailhub.storage.models import Folder
from mailhub.storage.repos import AccountRepo, SettingsRepo
from mailhub.web.api.messages import run_bulk
from mailhub.web.deps import DbSession
from mailhub.web.tagging import TAG_COUNTS_CHANGED, bulk_tag, tag_service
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
    tags: tuple[int, ...] = ()  # TAG-3: messages with ALL of these tags
    tabs: frozenset[InboxTab] = frozenset()  # inbox tabs: messages in ANY of them; none = All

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
            tags=tuple(sorted(parse_tag_ids(params.get("tags")))),
            tabs=parse_tabs(params.get("tabs")),
        )

    @property
    def filters(self) -> MessageFilters:
        return MessageFilters(
            self.unread,
            self.flagged,
            self.has_attachment,
            tag_ids=frozenset(self.tags),
            tabs=self.tabs,
        )

    @property
    def tabs_param(self) -> str:
        return tabs_param(self.tabs)

    def tab_toggled(self, tab: InboxTab) -> str:
        """The tabs after a click on ``tab``: on if it was off, off if it was on."""
        return tabs_param(self.tabs ^ {tab})

    @property
    def tags_param(self) -> str:
        return ",".join(str(i) for i in self.tags)

    def tags_without(self, tag_id: int) -> str:
        return ",".join(str(i) for i in self.tags if i != tag_id)

    def params(self, **override: Any) -> dict[str, str]:
        values: dict[str, Any] = {
            "folder": self.folder,
            "folder_id": self.folder_id,
            "unread": self.unread,
            "flagged": self.flagged,
            "has_attachment": self.has_attachment,
            "tags": self.tags_param,
            "tabs": self.tabs_param,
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


@dataclass(frozen=True)
class TabLink:
    key: str
    label: str
    hint: str
    on: bool
    url: str
    unread: int = 0


def _tabs(db: DbSession, state: ListState) -> list[TabLink]:
    """All, To me, Ads, Meetings above the list. A click on a tab turns it on or off (several
    can be on: their messages together); All turns them all off."""
    counts = MailService(db).tab_counts(
        _scope(db),
        folder_role=None if state.folder_id is not None else state.folder,
        folder_id=state.folder_id,
        filters=state.filters,
    )
    links = [TabLink("all", "All", "Every message", not state.tabs, state.url(tabs=""))]
    for tab in InboxTab:
        links.append(
            TabLink(
                tab.value,
                TAB_LABELS[tab],
                TAB_HINTS[tab],
                tab in state.tabs,
                state.url(tabs=state.tab_toggled(tab)),
                counts.get(tab, 0),
            )
        )
    return links


def _list_context(
    request: Request,
    db: DbSession,
    state: ListState,
    page: MessagePage,
    *,
    with_tabs: bool = True,
    **extra: Any,
) -> dict[str, Any]:
    now: datetime = request.app.state.mh.clock.now()
    tag_options = tag_service(request).list_tags(_scope(db))  # Sprint 3 tags: toolbar, filter
    return {
        "inbox_tabs": _tabs(db, state) if with_tabs else [],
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
        "tag_options": tag_options,
        "active_tags": [t.chip for t in tag_options if t.id in state.tags],
        **extra,
    }


@router.get("/", response_class=HTMLResponse)
def home(request: Request) -> HTMLResponse:
    try:  # deep links such as /?tags=3 open that list
        state = ListState.from_params(dict(request.query_params))
    except ValidationError:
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
    ctx = _list_context(request, db, state, page, with_tabs=not cursor)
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
    elif action in TAG_ACTIONS:  # Sprint 3 tags: local only, no outbox
        notice, errors = bulk_tag(request, ids, action, flat)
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
    response = render(
        request,
        "inbox/_list.html",
        _list_context(request, db, state, page, notice=notice, errors=errors),
    )
    if action in TAG_ACTIONS:
        response.headers["HX-Trigger"] = TAG_COUNTS_CHANGED  # sidebar counts only
    return response


@router.post("/ui/inbox/refresh", response_class=HTMLResponse)
def refresh(request: Request, db: DbSession) -> HTMLResponse:
    """Check for new mail now in the selected accounts: mail accounts sync, and web accounts'
    Outlook pages are collected again by the desktop window (only while it is open)."""
    mh = request.app.state.mh
    scope = _scope(db)
    repo = AccountRepo(db)
    mail_ids = [a.id for a in repo.list(scope)]
    web_ids = [i for i in sorted(repo.ids()) if scope.contains(i) and i not in mail_ids]
    for account_id in mail_ids:
        mh.sync.kick(account_id)
    window = True
    for account_id in web_ids:
        window = mh.web_mail.request_refresh(account_id) and window
    if web_ids and not window:
        text = (
            "Checking for new mail. Outlook on the web accounts are collected only while "
            "mailhub's desktop window is open (uv run mailhub --window)."
        )
    else:
        text = "Checking for new mail…"
    return render(request, "inbox/_refresh_status.html", {"text": text})


# -- the delete icon on a row: only that row changes, the list is not reloaded --------------


def _one_row(request: Request, db: DbSession, message_id: int, **extra: Any) -> HTMLResponse:
    row = MailService(db).get_message(_scope(db), message_id)
    now = request.app.state.mh.clock.now()
    ctx = {"page": MessagePage([row], None), "fmt_date": lambda d: format_date(d, now), **extra}
    return render(request, "inbox/_rows.html", ctx)


@router.post("/ui/inbox/messages/{message_id}/delete", response_class=HTMLResponse)
def delete_row(message_id: int, request: Request, db: DbSession) -> HTMLResponse:
    """Delete one message from its row (to Trash; in Trash, for good). The answer replaces
    just that row: a short "Deleted" line with Undo, or the row again with the error."""
    row = MailService(db).get_message(_scope(db), message_id)  # NotFound outside the scope
    result = request.app.state.mh.actions.bulk([message_id], "delete")
    failed = [a.error for a in result.errors]
    if failed or message_id not in result.applied:
        db.expire_all()
        return _one_row(request, db, message_id, row_error=failed[0] if failed else "Not deleted.")
    forever = row.folder_role == "trash"
    ctx = {"row": row, "forever": forever}
    return render(request, "inbox/_deleted_row.html", ctx)


@router.post("/ui/inbox/messages/{message_id}/undo-delete", response_class=HTMLResponse)
async def undo_delete_row(message_id: int, request: Request, db: DbSession) -> HTMLResponse:
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    try:
        folder_id = int(form.get("folder_id", [""])[-1])
    except ValueError as exc:
        raise ValidationError("folder_id is required") from exc
    try:
        request.app.state.mh.actions.undo_delete(message_id, folder_id)
    except MailhubError as exc:
        return render(
            request,
            "inbox/_deleted_row.html",
            {"row": None, "message_id": message_id, "folder_id": folder_id, "error": str(exc)},
        )
    db.expire_all()
    return _one_row(request, db, message_id)


@router.get("/ui/inbox/gone", response_class=HTMLResponse)
def gone() -> HTMLResponse:
    """An empty answer: the "Deleted / Undo" line asks for it when its time is up, and
    removes itself (hx-swap="delete")."""
    return HTMLResponse("")
