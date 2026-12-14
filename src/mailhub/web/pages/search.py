"""Search pages (Sprint 3, SRCH-1..3). Owned by the search feature group.

* ``GET /ui/search?q=...&filters``: the full page. Local results are rendered in it at once;
  a placeholder then loads the server results with its own request (``hx-trigger="load"``),
  so local results never wait for a mail server.
* ``GET /ui/search/results``: the ``#search-results`` fragment (filter changes, scope changes);
  with ``cursor=`` only the next rows ("Load more").
* ``GET /ui/search/server``: extra hits from the servers plus a "Server search unavailable for
  <account>" banner per account that timed out or failed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from mailhub.domain.errors import ValidationError
from mailhub.domain.mail_kinds import TAB_HINTS, TAB_LABELS, InboxTab
from mailhub.domain.search_query import ATTACHMENT_TYPES
from mailhub.services.mail import ROLE_LABELS, ROLES
from mailhub.services.search import SearchFilters, SearchPage, SearchService
from mailhub.storage.repos import SettingsRepo
from mailhub.web.api.search import build_filters, search_service
from mailhub.web.deps import DbSession
from mailhub.web.pages.inbox import format_date
from mailhub.web.templating import is_htmx, render

router = APIRouter()

_TRUE = {"1", "true", "on", "yes"}
TEXT_FIELDS = ("q", "from", "to", "after", "before", "folder", "attachment_type")
FLAG_FIELDS = (
    ("unread", "Unread"),
    ("flagged", "Flagged"),
    ("has_attachment", "Has attachment"),
)
ATTACHMENT_LABELS = {
    "pdf": "PDF",
    "image": "Image",
    "document": "Document",
    "spreadsheet": "Spreadsheet",
    "presentation": "Presentation",
    "archive": "Archive (zip)",
    "calendar": "Calendar invite",
}


@dataclass(frozen=True)
class SearchState:
    """What the user asked for, as raw query-string values (re-rendered into the form)."""

    values: dict[str, str] = field(default_factory=dict)
    tags: tuple[str, ...] = ()
    tabs: tuple[str, ...] = ()  # inbox tabs: to_me, ads, meetings (any of them)

    @classmethod
    def from_request(cls, request: Request) -> SearchState:
        qp = request.query_params
        values = {k: (qp.get(k) or "").strip() for k in TEXT_FIELDS}
        for key, _ in FLAG_FIELDS:
            values[key] = "1" if (qp.get(key) or "").lower() in _TRUE else ""
        tags = tuple(t for raw in qp.getlist("tags") for t in raw.split(",") if t.strip().isdigit())
        known = {t.value for t in InboxTab}
        asked = {t.strip() for raw in qp.getlist("tabs") for t in raw.split(",")}
        tabs = tuple(t.value for t in InboxTab if t.value in asked & known)
        return cls(values, tags, tabs)

    def get(self, key: str) -> str:
        return self.values.get(key, "")

    @property
    def q(self) -> str:
        return self.get("q")

    def filters(self) -> SearchFilters:
        v = self.values
        return build_filters(
            from_=v.get("from"),
            to=v.get("to"),
            after=v.get("after"),
            before=v.get("before"),
            folder=v.get("folder"),
            tags=",".join(self.tags),
            unread=bool(v.get("unread")),
            flagged=bool(v.get("flagged")),
            has_attachment=bool(v.get("has_attachment")),
            attachment_type=v.get("attachment_type"),
            tabs=",".join(self.tabs),
        )

    def params(self, **extra: str) -> dict[str, str]:
        out = {k: v for k, v in self.values.items() if v}
        if self.tags:
            out["tags"] = ",".join(self.tags)
        if self.tabs:
            out["tabs"] = ",".join(self.tabs)
        out.update({k: v for k, v in extra.items() if v})
        return out

    def url(self, path: str = "/ui/search/results", **extra: str) -> str:
        return f"{path}?{urlencode(self.params(**extra))}"


def _context(
    request: Request,
    db: DbSession,
    state: SearchState,
    page: SearchPage | None,
    error: str | None,
    filters: SearchFilters | None,
) -> dict[str, Any]:
    now: datetime = request.app.state.mh.clock.now()
    asked = bool(page and (not page.query.is_empty or (filters and not filters.is_empty)))
    return {
        "state": state,
        "page": page,
        "hits": page.items if page else [],
        "asked": asked,
        "error": error,
        "search_q": state.q,
        "self_url": state.url(),
        "more_url": state.url(cursor=page.next_cursor) if page and page.next_cursor else None,
        "server_url": state.url("/ui/search/server") if asked and state.q else None,
        "fmt_date": lambda d: format_date(d, now),
        "roles": [(r, ROLE_LABELS[r]) for r in ROLES],
        "attachment_types": [(k, ATTACHMENT_LABELS.get(k, k)) for k in ATTACHMENT_TYPES],
        "flag_fields": FLAG_FIELDS,
        "tab_fields": [(t.value, TAB_LABELS[t], TAB_HINTS[t]) for t in InboxTab],
        "tag_options": SearchService.tag_options(db),
    }


def _run(
    request: Request, db: DbSession, state: SearchState, cursor: str | None = None
) -> tuple[SearchPage | None, str | None, SearchFilters | None]:
    scope, _ = SettingsRepo(db).active_scope()
    try:
        filters = state.filters()
        return search_service(request).search(scope, state.q, filters, cursor=cursor), None, filters
    except ValidationError as exc:
        return None, str(exc), None


@router.get("/ui/search", response_class=HTMLResponse)
def search_page(request: Request, db: DbSession) -> HTMLResponse:
    state = SearchState.from_request(request)
    page, error, filters = _run(request, db, state)
    ctx = _context(request, db, state, page, error, filters)
    return render(request, "search/_results.html" if is_htmx(request) else "search/page.html", ctx)


@router.get("/ui/search/results", response_class=HTMLResponse)
def search_results(request: Request, db: DbSession) -> HTMLResponse:
    state = SearchState.from_request(request)
    cursor = request.query_params.get("cursor") or None
    page, error, filters = _run(request, db, state, cursor)
    ctx = _context(request, db, state, page, error, filters)
    if cursor and page is not None:
        return render(request, "search/_rows.html", ctx)
    response = render(request, "search/_results.html", ctx)
    response.headers["HX-Push-Url"] = state.url("/ui/search")
    return response


@router.get("/ui/search/server", response_class=HTMLResponse)
async def search_server(request: Request, db: DbSession) -> HTMLResponse:
    state = SearchState.from_request(request)
    scope, _ = SettingsRepo(db).active_scope()
    now: datetime = request.app.state.mh.clock.now()
    try:
        filters = state.filters()
    except ValidationError:
        return render(request, "search/_server.html", {"hits": [], "unavailable": []})
    result = await search_service(request).search_server(scope, state.q, filters)
    return render(
        request,
        "search/_server.html",
        {
            "hits": result.items,
            "unavailable": result.unavailable,
            "more_url": None,
            "fmt_date": lambda d: format_date(d, now),
        },
    )
