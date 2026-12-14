"""Attachments pages (Sprint 4, ATT-1..3). Routes live under /ui/attachments.

* ``GET /ui/attachments``: every attachment in the active account scope, newest first, with
  type chips, sender and file-name search and the account's colour on each row. HTMX requests
  get only ``#att-list``.
* ``POST /ui/attachments/prefetch``: download the bodies of messages whose attachments are not
  listed yet (``AttachmentService.prefetch``), then answer with the list again.
* ``GET /ui/attachments/message/{message_id}``: the reader pane's attachment links.
* ``GET /ui/attachments/{id}``: the viewer. A full page, or the content of the overlay dialog
  when asked by HTMX (``static/js/attachments.js``). PDF pages are drawn by PDF.js onto
  canvases; raster images load from ``/api/v1/attachments/{id}/content?inline=1``; text and
  code are highlighted here by Pygments, which escapes the file's text (nothing of the file is
  ever rendered as HTML: HTML and SVG show their source). Every view has a Download button.
"""

from __future__ import annotations

from dataclasses import dataclass
from email.utils import parseaddr
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, Response
from markupsafe import Markup
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import TextLexer, get_lexer_by_name
from pygments.util import ClassNotFound

from mailhub.domain.attachments import PreviewKind, text_language
from mailhub.domain.errors import MailhubError
from mailhub.domain.scope import AccountScope
from mailhub.services.attachments import (
    INLINE_IMAGE_TYPES,
    AttachmentFilter,
    AttachmentRow,
    AttachmentService,
)
from mailhub.services.reader import human_size
from mailhub.storage.repos import SettingsRepo
from mailhub.web.deps import DbSession
from mailhub.web.pages.inbox import format_date
from mailhub.web.templating import is_htmx, render

router = APIRouter()

PAGE_SIZE = 100
TEXT_PREVIEW_BYTES = 512 * 1024  # bigger text files show their start and offer the rest
PDF_MAGIC = b"%PDF-"
PDF_MAGIC_WINDOW = 1024  # the header may follow some junk bytes (PDF 1.7, 7.5.2)
DEFAULT_COLOR = "#3b82f6"

# Type chips: (filter value, label). The values are ``domain.search_query.ATTACHMENT_TYPES``.
TYPE_CHIPS: tuple[tuple[str, str], ...] = (
    ("", "All"),
    ("pdf", "PDF"),
    ("image", "Images"),
    ("document", "Documents"),
    ("spreadsheet", "Spreadsheets"),
    ("presentation", "Presentations"),
    ("archive", "Archives"),
)
_TYPES = {k for k, _ in TYPE_CHIPS if k}

Text = Annotated[str, Query(max_length=200)]


def _svc(request: Request) -> AttachmentService:
    svc: AttachmentService = request.app.state.mh.attachments
    return svc


def _scope(db: DbSession) -> AccountScope:
    scope, _ = SettingsRepo(db).active_scope()
    return scope


def sender_name(from_addr: str) -> str:
    name, addr = parseaddr(from_addr)
    return name or addr or from_addr or "(unknown sender)"


def content_url(attachment_id: int, *, inline: bool = False) -> str:
    return f"/api/v1/attachments/{attachment_id}/content" + ("?inline=1" if inline else "")


# -- the list ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ListState:
    type: str = ""
    sender: str = ""
    name: str = ""

    @classmethod
    def of(cls, type_: str, sender: str, name: str) -> ListState:
        t = type_.strip().lower()
        return cls(t if t in _TYPES else "", sender.strip(), name.strip())

    @property
    def filter(self) -> AttachmentFilter:
        return AttachmentFilter(self.type or None, self.sender or None, self.name or None)

    def url(self, path: str = "/ui/attachments", **override: Any) -> str:
        values = {"type": self.type, "sender": self.sender, "name": self.name, **override}
        query = urlencode({k: v for k, v in values.items() if v not in ("", None, 0)})
        return path + (f"?{query}" if query else "")


def _pending(svc: AttachmentService, scope: AccountScope) -> int:
    # ``pending_count`` comes with group A's cache work; until then nothing is pending.
    count = getattr(svc, "pending_count", None)
    return int(count(scope)) if callable(count) else 0


def _list_context(
    request: Request, db: DbSession, state: ListState, offset: int = 0, notice: str = ""
) -> dict[str, Any]:
    svc = _svc(request)
    scope = _scope(db)
    rows = svc.find(scope, state.filter, limit=PAGE_SIZE + 1, offset=offset)
    more = len(rows) > PAGE_SIZE
    now = request.app.state.mh.clock.now()
    return {
        "state": state,
        "chips": TYPE_CHIPS,
        "rows": rows[:PAGE_SIZE],
        "more_url": state.url("/ui/attachments/list", offset=offset + PAGE_SIZE) if more else "",
        "pending": _pending(svc, scope),
        "notice": notice,
        "fmt_date": lambda d: format_date(d, now),
        "size": human_size,
        "sender": sender_name,
        "content_url": content_url,
    }


@router.get("/ui/attachments", response_class=HTMLResponse)
def page(
    request: Request, db: DbSession, type: Text = "", sender: Text = "", name: Text = ""
) -> HTMLResponse:
    state = ListState.of(type, sender, name)
    ctx = _list_context(request, db, state)
    return render(
        request, "attachments/_list.html" if is_htmx(request) else "attachments/page.html", ctx
    )


@router.get("/ui/attachments/list", response_class=HTMLResponse)
def att_list(
    request: Request,
    db: DbSession,
    type: Text = "",
    sender: Text = "",
    name: Text = "",
    offset: Annotated[int, Query(ge=0)] = 0,
) -> HTMLResponse:
    """``#att-list`` (filters, scope changes), or with ``offset`` the next rows only."""
    state = ListState.of(type, sender, name)
    ctx = _list_context(request, db, state, offset)
    return render(request, "attachments/_rows.html" if offset else "attachments/_list.html", ctx)


@router.post("/ui/attachments/prefetch", response_class=HTMLResponse)
async def prefetch(
    request: Request, db: DbSession, type: Text = "", sender: Text = "", name: Text = ""
) -> HTMLResponse:
    svc = _svc(request)
    run = getattr(svc, "prefetch", None)
    if run is None:
        notice = "Downloading attachments is not available yet."
    else:
        try:
            done = int(await run(_scope(db)))
        except MailhubError as exc:
            notice = f"Could not download messages: {exc}"
        else:
            notice = f"Downloaded {done} message{'s' if done != 1 else ''}."
    ctx = _list_context(request, db, ListState.of(type, sender, name), notice=notice)
    return render(request, "attachments/_list.html", ctx)


# -- reader pane links ------------------------------------------------------------------------


def _listed(row: AttachmentRow) -> bool:
    """Inline images shown in the body are not listed (same rule as the reader)."""
    return not (row.inline and row.content_type in INLINE_IMAGE_TYPES)


@router.get("/ui/attachments/message/{message_id}", response_class=HTMLResponse)
def for_message(request: Request, db: DbSession, message_id: int) -> Response:
    """The reader's attachment links. No rows yet (body not cached through Sprint 4 code):
    204, so HTMX keeps the plain list the reader already shows."""
    rows = [r for r in _svc(request).for_message(message_id, _scope(db)) if _listed(r)]
    if not rows:
        return Response(status_code=204)
    return render(
        request,
        "attachments/_reader_list.html",
        {"rows": rows, "size": human_size, "content_url": content_url},
    )


# -- the viewer -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Preview:
    """What the viewer shows. ``mode``: pdf, image, text, none, outlook, corrupt or error."""

    mode: str
    code: Markup | None = None
    language: str = ""
    truncated: bool = False
    detail: str = ""
    open_url: str | None = None


def highlight_text(data: bytes, language: str) -> Markup:
    """Pygments HTML for ``data``. Pygments escapes every character of the text it is given
    (``&``, ``<``, ``>``, quotes) and adds only its own ``<span class>`` markup."""
    text = data.decode("utf-8", errors="replace")
    try:
        lexer = get_lexer_by_name(language, stripnl=False, ensurenl=True)
    except ClassNotFound:
        lexer = TextLexer(stripnl=False, ensurenl=True)
    html = highlight(text, lexer, HtmlFormatter(nowrap=True))
    # Pygments' escaped output, never the file's raw text (see the docstring).
    return Markup(html)  # noqa: S704


async def _preview(request: Request, row: AttachmentRow, scope: AccountScope) -> Preview:
    mh = request.app.state.mh
    if row.read_only:
        try:
            url = mh.web_mail.open_url(row.account_id, row.message_id)
        except MailhubError:
            url = None
        return Preview("outlook", open_url=url)
    kind = row.kind
    if kind is PreviewKind.NONE:
        return Preview("none")
    if kind is PreviewKind.IMAGE:
        return Preview("image")  # the <img> asks the content route itself
    try:
        content = await mh.attachments.content(row.id, scope)
    except MailhubError as exc:
        return Preview("error", detail=str(exc))
    with content.path.open("rb") as fh:
        head = fh.read(TEXT_PREVIEW_BYTES + 1 if kind is PreviewKind.TEXT else PDF_MAGIC_WINDOW)
    if kind is PreviewKind.PDF:
        return Preview("pdf") if PDF_MAGIC in head else Preview("corrupt")
    if b"\x00" in head[:8192]:
        return Preview("none", detail="This file does not look like text.")
    language = text_language(row.filename, row.content_type) or "text"
    truncated = len(head) > TEXT_PREVIEW_BYTES
    code = highlight_text(head[:TEXT_PREVIEW_BYTES], language)
    return Preview("text", code=code, language=language, truncated=truncated)


@router.get("/ui/attachments/{attachment_id}", response_class=HTMLResponse)
async def viewer(request: Request, db: DbSession, attachment_id: int) -> HTMLResponse:
    scope = _scope(db)
    row = _svc(request).get(attachment_id, scope)  # NotFound outside the scope
    preview = await _preview(request, row, scope)
    now = request.app.state.mh.clock.now()
    ctx = {
        "a": row,
        "p": preview,
        "color": row.account_color if row.account_color.startswith("#") else DEFAULT_COLOR,
        "size": human_size(row.size),
        "sender": sender_name(row.from_addr),
        "when": format_date(row.date, now),
        "download_url": content_url(row.id),
        "inline_url": content_url(row.id, inline=True),
        "text_limit": human_size(TEXT_PREVIEW_BYTES),
    }
    template = "attachments/_viewer.html" if is_htmx(request) else "attachments/viewer.html"
    return render(request, template, ctx)
