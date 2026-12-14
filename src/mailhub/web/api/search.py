"""Search JSON API under /api/v1 (Sprint 3, SRCH-1..3).

``GET /api/v1/search?q=&accounts=&from=&to=&after=&before=&folder=&tags=&unread=&flagged=
&has_attachment=&attachment_type=&cursor=&limit=&server=0|1``

Without ``accounts=`` the saved active scope is used, like the message list. ``after`` and
``before`` take a date (``2026-03-01``, UTC midnight) or a full ISO time; ``after`` is
inclusive, ``before`` exclusive. With ``server=1`` the servers of the accounts in scope are
searched too (with a timeout); their extra hits come in ``server_items`` and accounts that could
not be searched in ``server_unavailable``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from mailhub.domain.errors import ValidationError
from mailhub.domain.mail_kinds import parse_tabs
from mailhub.domain.scope import AccountScope
from mailhub.domain.search_query import ServerQuery
from mailhub.services.search import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    SearchFilters,
    SearchHit,
    SearchService,
    ServerSearcher,
)
from mailhub.web.api.messages import MessageOut, resolve_scope
from mailhub.web.deps import DbSession

router = APIRouter()

# Seconds each account's server search may take. Module-level so tests can shorten it.
SERVER_TIMEOUT = 5.0


def parse_when(raw: str | None, name: str) -> datetime | None:
    if raw is None or not raw.strip():
        return None
    value = raw.strip()
    try:
        if len(value) == 10:
            return datetime.combine(date.fromisoformat(value), datetime.min.time(), tzinfo=UTC)
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError(f"{name} must be a date like 2026-03-01") from exc
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def parse_tags(raw: str | None) -> tuple[int, ...]:
    if raw is None or not raw.strip():
        return ()
    try:
        ids = tuple(int(p) for p in raw.split(",") if p.strip())
    except ValueError as exc:
        raise ValidationError(f"invalid tag list: {raw!r}") from exc
    if any(i <= 0 for i in ids):
        raise ValidationError("tag ids must be positive integers")
    return ids


def build_filters(
    *,
    from_: str | None = None,
    to: str | None = None,
    after: str | None = None,
    before: str | None = None,
    folder: str | None = None,
    tags: str | None = None,
    unread: bool = False,
    flagged: bool = False,
    has_attachment: bool = False,
    attachment_type: str | None = None,
    tabs: str | None = None,
) -> SearchFilters:
    return SearchFilters(
        from_=(from_ or "").strip() or None,
        to=(to or "").strip() or None,
        after=parse_when(after, "after"),
        before=parse_when(before, "before"),
        folder=(folder or "").strip() or None,
        unread=unread,
        flagged=flagged,
        has_attachment=has_attachment,
        attachment_type=(attachment_type or "").strip() or None,
        tag_ids=parse_tags(tags),
        tabs=parse_tabs(tabs),
    )


def search_service(request: Request, timeout: float | None = None) -> SearchService:
    mh = request.app.state.mh

    async def searcher(
        account_id: int, query: ServerQuery, folder_ids: frozenset[int] | None
    ) -> list[int]:
        found: list[int] = await mh.sync.worker(account_id).server_search(query, folder_ids)
        return found

    typed: ServerSearcher = searcher
    return SearchService(
        mh.sessions,
        typed,
        server_timeout=SERVER_TIMEOUT if timeout is None else timeout,
        activity=mh.activity,
    )


class Segment(BaseModel):
    text: str
    match: bool


class SearchHitOut(MessageOut):
    subject_segments: list[Segment]
    snippet: list[Segment]
    rank: float | None
    source: str

    @classmethod
    def of_hit(cls, h: SearchHit) -> SearchHitOut:
        base = MessageOut.of(h.row).model_dump()
        return cls(
            **base,
            subject_segments=[Segment(text=t, match=m) for t, m in h.subject.segments],
            snippet=[Segment(text=t, match=m) for t, m in h.snippet.segments],
            rank=h.rank,
            source=h.source,
        )


class UnavailableOut(BaseModel):
    account_id: int
    email: str
    reason: str


class SearchOut(BaseModel):
    items: list[SearchHitOut]
    next_cursor: str | None
    server_items: list[SearchHitOut] | None = None
    server_unavailable: list[UnavailableOut] | None = None


@router.get("/search")
async def search(
    request: Request,
    db: DbSession,
    q: str = "",
    accounts: Annotated[str | None, Query()] = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    after: str | None = None,
    before: str | None = None,
    folder: str | None = None,
    tags: str | None = None,
    unread: bool = False,
    flagged: bool = False,
    has_attachment: bool = False,
    attachment_type: str | None = None,
    tabs: str | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    server: bool = False,
) -> SearchOut:
    scope: AccountScope = resolve_scope(db, accounts)
    filters = build_filters(
        from_=from_,
        to=to,
        after=after,
        before=before,
        folder=folder,
        tags=tags,
        unread=unread,
        flagged=flagged,
        has_attachment=has_attachment,
        attachment_type=attachment_type,
        tabs=tabs,
    )
    svc = search_service(request)
    page = svc.search(scope, q, filters, cursor=cursor, limit=limit)
    out = SearchOut(
        items=[SearchHitOut.of_hit(h) for h in page.items], next_cursor=page.next_cursor
    )
    if server and not cursor:
        res = await svc.search_server(scope, q, filters, limit=limit)
        out.server_items = [SearchHitOut.of_hit(h) for h in res.items]
        out.server_unavailable = [
            UnavailableOut(account_id=u.account_id, email=u.email, reason=u.reason)
            for u in res.unavailable
        ]
    return out
