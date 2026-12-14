"""SearchService: local full-text search with filters (SRCH-1, SRCH-2) and the server search
merge (SRCH-3).

Local search runs on ``message_fts`` (FTS5, bm25 ranking with subject weighted highest), always
inside an ``AccountScope``, newest first among equal ranks, with keyset paging. Snippets are cut
from the original subject/body/preview text (see ``domain/search_query.py``), never from the
normalized index, and are returned as (text, is_match) segments for autoescaped rendering.

Filters (each alone or combined, also with empty text):

* ``from_``/``to``: case-insensitive substring of the From / To+Cc header.
* ``after`` (inclusive) / ``before`` (exclusive): on the message date (UTC).
* ``folder``: a role (``inbox``, ``sent`` ...) across accounts, or one folder id.
* ``unread``, ``flagged``, ``has_attachment``.
* ``attachment_type`` (``pdf``, ``image``, an extension or a MIME type): matched against the
  cached attachment list (``message_body.attachments``, non-inline parts, content type or file
  extension). A message whose body is not cached yet has no attachment list: it matches when
  ``has_attachments`` is set (the header-only guess), so it is not silently missed.
* ``tag_ids``: the message must carry ALL of the given tags.
* ``tabs``: inbox tabs (To me, Ads, Meetings): the message is in ANY of them.

Server search (``search_server``) runs per account in scope, in parallel, each with a timeout.
It goes through an injected ``ServerSearcher`` (the account's sync worker in the app), which
inserts hits that are not stored yet as normal message rows. Results already in the local hit
list (same row, or same account + Message-ID) are dropped; the same Message-ID in two accounts
stays two rows. Accounts that time out, fail or are paused are reported in ``unavailable``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, exists, func, literal, literal_column, or_, select, table, true
from sqlalchemy.orm import Session, aliased, sessionmaker

from mailhub.domain.activity import describe_search
from mailhub.domain.errors import AuthExpired, MailhubError, ValidationError
from mailhub.domain.mail_kinds import TAB_LABELS, InboxTab
from mailhub.domain.mime import html_to_text
from mailhub.domain.scope import AccountScope
from mailhub.domain.search_query import (
    Highlighted,
    ParsedQuery,
    ServerQuery,
    attachment_patterns,
    highlight,
    parse_query,
    snippet,
)
from mailhub.services.activity import ActivityLog
from mailhub.services.inbox_tabs import tabs_clause
from mailhub.services.mail import ROLES, MailService, MessageRow, safe_color
from mailhub.storage.models import (
    Account,
    AccountState,
    Attachment,
    Folder,
    Message,
    MessageBody,
    MessageTag,
    Tag,
)
from mailhub.storage.repos import IS_MAIL_ACCOUNT

log = logging.getLogger(__name__)

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
SERVER_TIMEOUT = 5.0
SERVER_LIMIT = 100
BODY_SCAN = 10_000  # characters of a body searched for the snippet
# bm25 column weights: subject, sender, recipients, body, attachment_names
WEIGHTS = (10.0, 5.0, 3.0, 1.0, 4.0)

# (account_id, query, folder ids or None for all) -> local ids of the hits
ServerSearcher = Callable[[int, ServerQuery, frozenset[int] | None], Awaitable[list[int]]]


@dataclass(frozen=True)
class SearchFilters:
    from_: str | None = None
    to: str | None = None
    after: datetime | None = None
    before: datetime | None = None
    folder: str | None = None  # role or folder id
    unread: bool = False
    flagged: bool = False
    has_attachment: bool = False
    attachment_type: str | None = None
    tag_ids: tuple[int, ...] = ()
    tabs: frozenset[InboxTab] = frozenset()  # inbox tabs: in ANY of them

    def __post_init__(self) -> None:
        for d in (self.after, self.before):
            if d is not None and d.tzinfo is None:
                raise ValidationError("search dates must be timezone-aware")
        if self.folder is not None and self.folder not in ROLES and not self.folder.isdigit():
            raise ValidationError(f"unknown folder {self.folder!r}")
        if self.attachment_type and attachment_patterns(self.attachment_type) is None:
            raise ValidationError(f"unknown attachment type {self.attachment_type!r}")

    @property
    def is_empty(self) -> bool:
        return self == SearchFilters()


@dataclass(frozen=True)
class SearchHit:
    row: MessageRow
    subject: Highlighted
    snippet: Highlighted
    rank: float | None = None
    source: str = "local"  # local or server


@dataclass(frozen=True)
class SearchPage:
    items: list[SearchHit]
    next_cursor: str | None
    query: ParsedQuery


@dataclass(frozen=True)
class Unavailable:
    account_id: int
    email: str
    reason: str


@dataclass(frozen=True)
class ServerResults:
    items: list[SearchHit] = field(default_factory=list)
    unavailable: list[Unavailable] = field(default_factory=list)
    searched: list[int] = field(default_factory=list)  # account ids that answered


def _encode_cursor(rank: float | None, when: datetime, ident: int) -> str:
    raw = json.dumps([rank, when.isoformat(), ident]).encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> tuple[float | None, datetime, int]:
    try:
        raw = base64.urlsafe_b64decode((cursor + "=" * (-len(cursor) % 4)).encode("ascii"))
        rank, stamp, ident = json.loads(raw)
        when = datetime.fromisoformat(stamp)
        if when.tzinfo is None or not isinstance(ident, int):
            raise ValueError("bad cursor")
        return (None if rank is None else float(rank)), when, ident
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise ValidationError("invalid page cursor") from exc


def _like(value: str) -> str:
    esc = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


def _fts_hits(expr: str) -> Any:
    fts = table("message_fts")
    rank = func.bm25(literal_column("message_fts"), *WEIGHTS)
    return (
        select(literal_column("message_fts.rowid").label("mid"), rank.label("rank"))
        .select_from(fts)
        .where(literal_column("message_fts").op("MATCH")(expr))
        .subquery("hits")
    )


def _filter_words(f: SearchFilters) -> list[str]:
    """The filters of a search, in words (for the activity log)."""
    out = []
    if f.from_:
        out.append(f"from {f.from_}")
    if f.to:
        out.append(f"to {f.to}")
    if f.after:
        out.append(f"after {f.after:%Y-%m-%d}")
    if f.before:
        out.append(f"before {f.before:%Y-%m-%d}")
    if f.folder:
        out.append(f"folder {f.folder}")
    for flag in ("unread", "flagged", "has_attachment"):
        if getattr(f, flag):
            out.append(flag.replace("_", " "))
    if f.attachment_type:
        out.append(f"attachment type {f.attachment_type}")
    if f.tag_ids:
        out.append(f"{len(f.tag_ids)} tag{'s' if len(f.tag_ids) > 1 else ''}")
    if f.tabs:
        out.append(" or ".join(TAB_LABELS[t] for t in InboxTab if t in f.tabs))
    return out


class SearchService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        searcher: ServerSearcher | None = None,
        *,
        server_timeout: float = SERVER_TIMEOUT,
        activity: ActivityLog | None = None,
    ) -> None:
        self._sessions = sessions
        self._searcher = searcher
        self.server_timeout = server_timeout
        self._activity = activity

    @staticmethod
    def tag_options(s: Session) -> list[tuple[int, str, str]]:
        """(id, name, colour) of every tag, for the tag filter."""
        return [
            (t.id, t.name, safe_color(t.color))
            for t in s.scalars(select(Tag).order_by(Tag.name_key)).all()
        ]

    # -- filters ----------------------------------------------------------------------------

    @staticmethod
    def _filtered(q: Any, scope: AccountScope, f: SearchFilters, s: Session) -> Any:
        q = q.where(scope.apply(Message.account_id))
        if f.tabs:
            q = q.where(tabs_clause(s, f.tabs))
        if f.from_:
            q = q.where(Message.from_addr.ilike(_like(f.from_.strip()), escape="\\"))
        if f.to:
            pat = _like(f.to.strip())
            q = q.where(
                or_(
                    Message.to_addrs.ilike(pat, escape="\\"),
                    Message.cc_addrs.ilike(pat, escape="\\"),
                )
            )
        if f.after is not None:
            q = q.where(Message.date >= f.after)
        if f.before is not None:
            q = q.where(Message.date < f.before)
        if f.folder is not None:
            if f.folder.isdigit():
                q = q.where(Message.folder_id == int(f.folder))
            else:
                q = q.where(Folder.role == f.folder)
        if f.unread:
            q = q.where(Message.is_read.is_(False))
        if f.flagged:
            q = q.where(Message.is_flagged.is_(True))
        if f.has_attachment:
            q = q.where(Message.has_attachments.is_(True))
        if f.attachment_type:
            q = q.where(SearchService._attachment_clause(f.attachment_type))
        if f.tag_ids:
            q = q.where(SearchService._tags_clause(f.tag_ids))
        return q

    @staticmethod
    def _attachment_clause(kind: str) -> Any:
        patterns = attachment_patterns(kind)
        assert patterns is not None  # checked in SearchFilters
        prefixes, exts = patterns
        body = aliased(MessageBody)
        att = func.json_each(body.attachments).table_valued("value").alias("att")
        ctype = func.lower(func.coalesce(func.json_extract(att.c.value, "$.content_type"), ""))
        fname = func.lower(func.coalesce(func.json_extract(att.c.value, "$.filename"), ""))
        conds = [ctype.like(p.replace("%", "") + "%") for p in prefixes]
        conds += [fname.like(f"%.{e}") for e in exts]
        listed = exists(
            select(literal(1))
            .select_from(body)
            .join(att, true())
            .where(
                body.message_id == Message.id,
                func.coalesce(func.json_extract(att.c.value, "$.inline"), 0) == 0,
                or_(*conds),
            )
        )
        # The attachment table (Sprint 4) also lists Outlook-web copies with no cached body.
        a_type = func.lower(Attachment.content_type)
        a_name = func.lower(Attachment.filename)
        tconds = [a_type.like(p.replace("%", "") + "%") for p in prefixes]
        tconds += [a_name.like(f"%.{e}") for e in exts]
        in_table = exists(
            select(literal(1)).where(
                Attachment.message_id == Message.id, Attachment.inline.is_(False), or_(*tconds)
            )
        )
        uncached = aliased(MessageBody)
        not_cached = ~exists(select(literal(1)).where(uncached.message_id == Message.id))
        no_rows = ~exists(select(literal(1)).where(Attachment.message_id == Message.id))
        guess = and_(not_cached, no_rows, Message.has_attachments.is_(True))
        return or_(listed, in_table, guess)

    @staticmethod
    def _tags_clause(tag_ids: tuple[int, ...]) -> Any:
        wanted = sorted(set(tag_ids))
        having_all = (
            select(MessageTag.message_id)
            .where(MessageTag.tag_id.in_(wanted))
            .group_by(MessageTag.message_id)
            .having(func.count(func.distinct(MessageTag.tag_id)) == len(wanted))
        )
        return Message.id.in_(having_all)

    # -- local search -----------------------------------------------------------------------

    def search(
        self,
        scope: AccountScope,
        text: str | None,
        filters: SearchFilters | None = None,
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> SearchPage:
        """Local results, best first. Empty text with filters is a filter-only search
        (newest first); empty text without filters returns nothing."""
        if not 1 <= limit <= MAX_LIMIT:
            raise ValidationError(f"limit must be between 1 and {MAX_LIMIT}")
        f = filters or SearchFilters()
        parsed = parse_query(text)
        expr = parsed.fts_match()
        if expr is None and f.is_empty:
            return SearchPage([], None, parsed)
        with self._sessions() as s:
            mail = MailService(s)
            q = self._filtered(mail._row_query(), scope, f, s)
            if expr is not None:
                hits = _fts_hits(expr)
                rank = hits.c.rank
                q = q.join(hits, hits.c.mid == Message.id).add_columns(rank)
                order = [rank.asc(), Message.date.desc(), Message.id.desc()]
            else:
                rank = None
                q = q.add_columns(literal(None))
                order = [Message.date.desc(), Message.id.desc()]
            if cursor:
                r, when, last = _decode_cursor(cursor)
                older = or_(Message.date < when, and_(Message.date == when, Message.id < last))
                if rank is not None and r is not None:
                    q = q.where(or_(rank > r, and_(rank == r, older)))
                else:
                    q = q.where(older)
            rows = s.execute(q.order_by(*order).limit(limit + 1)).all()
            more = len(rows) > limit
            rows = rows[:limit]
            items = self._hits(s, parsed, [(mail._to_row(r), r[-1]) for r in rows], "local")
        nxt = None
        if more and items:
            last_hit = items[-1]
            nxt = _encode_cursor(last_hit.rank, last_hit.row.date, last_hit.row.id)
        if self._activity is not None and not cursor:
            self._activity.record(
                "search",
                describe_search(text or "", _filter_words(f), len(items), nxt is not None),
                account=self._activity.scope_name(scope.ids),
            )
        return SearchPage(items, nxt, parsed)

    def _hits(
        self,
        s: Session,
        parsed: ParsedQuery,
        rows: list[tuple[MessageRow, float | None]],
        source: str,
    ) -> list[SearchHit]:
        tagged = MailService(s)._with_tags([r for r, _ in rows])
        rows = [(t, rank) for t, (_, rank) in zip(tagged, rows, strict=True)]
        bodies: dict[int, tuple[str, str, list[Any]]] = {}
        if rows and not parsed.is_empty:
            for mid, txt, html, atts in s.execute(
                select(
                    MessageBody.message_id,
                    func.substr(MessageBody.text, 1, BODY_SCAN),
                    func.substr(MessageBody.html, 1, BODY_SCAN * 3),
                    MessageBody.attachments,
                ).where(MessageBody.message_id.in_([r.id for r, _ in rows]))
            ).all():
                bodies[mid] = (txt or "", html or "", atts or [])
        subject_m = parsed.matcher("subject")
        body_m = parsed.matcher("body")
        names_m = parsed.matcher("attachment_names")
        out = []
        for row, rank in rows:
            subject = highlight(row.subject, subject_m)
            snip = Highlighted()
            if row.id in bodies:
                txt, html, atts = bodies[row.id]
                snip = snippet(txt or html_to_text(html)[:BODY_SCAN], body_m)
                if not snip.matched:
                    names = ", ".join(
                        str(a.get("filename"))
                        for a in atts
                        if isinstance(a, dict) and a.get("filename") and not a.get("inline")
                    )
                    found = highlight(names, names_m)
                    if found.matched:
                        snip = Highlighted([("Attachment: ", False), *found.segments], True)
            if not snip.matched and row.preview:
                snip = snippet(row.preview, body_m)
                if not snip.matched:
                    snip = Highlighted([(row.preview, False)])
            out.append(SearchHit(row, subject, snip, rank, source))
        return out

    def _local_keys(
        self, scope: AccountScope, parsed: ParsedQuery, f: SearchFilters
    ) -> tuple[set[int], set[tuple[int, str]]]:
        """Every local hit (not one page): row ids and (account, Message-ID) pairs."""
        expr = parsed.fts_match()
        if expr is None and f.is_empty:
            return set(), set()
        with self._sessions() as s:
            q = (
                select(Message.id, Message.account_id, Message.message_id_header)
                .join(Folder, Folder.id == Message.folder_id)
                .where(Folder.gone.is_(False))
            )
            q = self._filtered(q, scope, f, s)
            if expr is not None:
                hits = _fts_hits(expr)
                q = q.join(hits, hits.c.mid == Message.id)
            rows = s.execute(q).all()
        return {r[0] for r in rows}, {(r[1], r[2]) for r in rows}

    # -- server search ----------------------------------------------------------------------

    @staticmethod
    def server_query(parsed: ParsedQuery, f: SearchFilters) -> ServerQuery:
        before = f.before
        if before is not None and (before.hour or before.minute or before.second):
            before = before + timedelta(days=1)  # IMAP BEFORE is by day: never cut hits
        return ServerQuery(
            text=parsed.words(None),
            subject=parsed.words("subject"),
            from_=parsed.words("from") + ((f.from_.strip(),) if f.from_ else ()),
            to=parsed.words("to") + ((f.to.strip(),) if f.to else ()),
            since=f.after.date() if f.after else None,
            before=before.date() if before else None,
            unread=f.unread,
            flagged=f.flagged,
            limit=SERVER_LIMIT,
        )

    def _folder_ids(self, s: Session, account_id: int, f: SearchFilters) -> frozenset[int] | None:
        if f.folder is None:
            return None
        q = select(Folder.id).where(Folder.account_id == account_id, Folder.gone.is_(False))
        if f.folder.isdigit():
            q = q.where(Folder.id == int(f.folder))
        else:
            q = q.where(Folder.role == f.folder)
        return frozenset(s.scalars(q).all())

    async def search_server(
        self,
        scope: AccountScope,
        text: str | None,
        filters: SearchFilters | None = None,
        *,
        limit: int = DEFAULT_LIMIT,
    ) -> ServerResults:
        """Hits the servers have that the local results lack. Never raises for one account."""
        f = filters or SearchFilters()
        parsed = parse_query(text)
        query = self.server_query(parsed, f)
        if self._searcher is None or query.is_empty:
            return ServerResults()
        with self._sessions() as s:
            accounts = s.scalars(
                select(Account).where(scope.apply(Account.id), IS_MAIL_ACCOUNT).order_by(Account.id)
            ).all()
            plan: list[tuple[Account, frozenset[int] | None]] = [
                (a, self._folder_ids(s, a.id, f)) for a in accounts
            ]
        # What the local results hold BEFORE the servers answer: hits inserted by the server
        # search are indexed at once and would otherwise look local.
        local_ids, local_keys = self._local_keys(scope, parsed, f)
        unavailable: list[Unavailable] = []
        jobs: list[tuple[Account, Awaitable[list[int]]]] = []
        for account, folder_ids in plan:
            if account.state is AccountState.PAUSED:
                unavailable.append(Unavailable(account.id, account.email, "sync is paused"))
            elif account.state is AccountState.NEEDS_REAUTH:
                unavailable.append(Unavailable(account.id, account.email, "sign in again"))
            elif folder_ids is None or folder_ids:
                jobs.append((account, self._one_account(account.id, query, folder_ids)))
        results = await asyncio.gather(*(j for _, j in jobs), return_exceptions=True)
        found: set[int] = set()
        searched: list[int] = []
        for (account, _), res in zip(jobs, results, strict=True):
            if isinstance(res, BaseException):
                unavailable.append(Unavailable(account.id, account.email, _reason(res)))
            else:
                searched.append(account.id)
                found.update(res)
        items = self._server_hits(scope, parsed, f, found - local_ids, local_keys, limit)
        return ServerResults(items, unavailable, searched)

    async def _one_account(
        self, account_id: int, query: ServerQuery, folder_ids: frozenset[int] | None
    ) -> list[int]:
        assert self._searcher is not None
        return await asyncio.wait_for(
            self._searcher(account_id, query, folder_ids), self.server_timeout
        )

    def _server_hits(
        self,
        scope: AccountScope,
        parsed: ParsedQuery,
        f: SearchFilters,
        ids: set[int],
        local_keys: set[tuple[int, str]],
        limit: int,
    ) -> list[SearchHit]:
        new_ids = sorted(ids)
        if not new_ids:
            return []
        with self._sessions() as s:
            mail = MailService(s)
            q = self._filtered(mail._row_query(), scope, f, s).where(Message.id.in_(new_ids))
            q = q.order_by(Message.date.desc(), Message.id.desc())
            rows: list[tuple[MessageRow, float | None]] = []
            seen = set(local_keys)
            for r in s.execute(q).all():
                row = mail._to_row(r)
                key = (row.account_id, row.message_id_header)
                if key in seen:
                    continue
                seen.add(key)
                rows.append((row, None))
                if len(rows) >= limit:
                    break
            return self._hits(s, parsed, rows, "server")


def _reason(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "the server did not answer in time"
    if isinstance(exc, AuthExpired):
        return "sign in again"
    if isinstance(exc, MailhubError):
        log.info("server search failed: %s", exc)
        return "the server cannot be reached"
    log.warning("server search failed", exc_info=exc)
    return "the search failed"
