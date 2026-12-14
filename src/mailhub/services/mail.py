"""MailService: read side of the unified inbox (MAIL-1, MAIL-2, FLT-*).

Every query is filtered by an ``AccountScope``. Folders marked ``gone`` are hidden. Changes to
mail go through ``MailActions`` (optimistic local change + outbox).
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.mail_kinds import InboxTab
from mailhub.domain.scope import AccountScope
from mailhub.domain.tags import TagChip
from mailhub.domain.threading import ThreadItem, normalize_subject, parse_ids, thread_of
from mailhub.services.inbox_tabs import tabs_clause, unread_counts
from mailhub.services.tags import tags_for
from mailhub.storage.models import Account, AccountKind, Folder, Message, MessageBody, MessageTag
from mailhub.storage.repos import IS_MAIL_ACCOUNT

ROLES: tuple[str, ...] = ("inbox", "sent", "drafts", "archive", "trash", "junk")
ROLE_LABELS = {
    "inbox": "Inbox",
    "sent": "Sent",
    "drafts": "Drafts",
    "archive": "Archive",
    "trash": "Trash",
    "junk": "Junk",
}
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
_COLOR = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_WS = re.compile(r"\s+")
_THREAD_ROUNDS = 20


def safe_color(value: str | None) -> str:
    """Account colors go into a style attribute: only plain hex colors are allowed."""
    return value if value and _COLOR.match(value) else "#64748b"


@dataclass(frozen=True)
class MessageFilters:
    unread: bool = False
    flagged: bool = False
    has_attachment: bool = False
    # TAG-3: the message must carry ALL of these tags (an empty set means no tag filter).
    tag_ids: frozenset[int] = frozenset()
    # Inbox tabs: messages in ANY of these (an empty set means All).
    tabs: frozenset[InboxTab] = frozenset()


@dataclass(frozen=True)
class MessageRow:
    id: int
    account_id: int
    account_email: str
    account_name: str
    account_color: str
    folder_id: int
    folder_name: str
    folder_role: str | None
    message_id_header: str
    thread_key: str | None
    in_reply_to: str | None
    references: str | None
    subject: str
    from_addr: str
    to_addrs: str
    cc_addrs: str
    date: datetime
    preview: str
    is_read: bool
    is_flagged: bool
    has_attachments: bool
    tags: tuple[TagChip, ...] = ()  # tags on this exact message row (TAG-2)
    read_only: bool = False  # a copy of a web account's mail (Outlook on the web)

    @property
    def sender_name(self) -> str:
        """Display part of ``Name <addr>``, else the address."""
        raw = self.from_addr.strip()
        if "<" in raw:
            name = raw.split("<", 1)[0].strip().strip('"')
            if name:
                return name
            return raw.split("<", 1)[1].rstrip(">").strip()
        return raw


@dataclass(frozen=True)
class MessagePage:
    items: list[MessageRow]
    next_cursor: str | None


@dataclass(frozen=True)
class FolderInfo:
    id: int
    account_id: int
    name: str
    role: str | None
    unread: int
    total: int

    @property
    def depth(self) -> int:
        return self.name.count("/") + self.name.count(".") if self.role is None else 0

    @property
    def label(self) -> str:
        if self.role in ROLE_LABELS and self.role:
            return ROLE_LABELS[self.role]
        return re.split(r"[/.]", self.name)[-1] or self.name


@dataclass(frozen=True)
class AccountFolders:
    account_id: int
    email: str
    name: str
    color: str
    folders: list[FolderInfo]

    @property
    def unread(self) -> int:
        return sum(f.unread for f in self.folders)


@dataclass(frozen=True)
class FolderSummary:
    """Unified role counts across the scope, plus each account's folder tree."""

    roles: dict[str, int]
    accounts: list[AccountFolders] = field(default_factory=list)


def encode_cursor(date: datetime, message_id: int) -> str:
    raw = f"{date.isoformat()}|{message_id}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        text = base64.urlsafe_b64decode(padded.encode("ascii")).decode()
        stamp, _, ident = text.partition("|")
        when = datetime.fromisoformat(stamp)
        if when.tzinfo is None:
            raise ValueError("naive cursor time")
        return when, int(ident)
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise ValidationError("invalid page cursor") from exc


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class MailService:
    def __init__(self, session: Session) -> None:
        self.s = session

    # -- rows -------------------------------------------------------------------------------

    def _row_query(self) -> Any:
        return (
            select(
                Message,
                Account.email,
                Account.display_name,
                Account.color,
                Folder.name,
                Folder.role,
                func.substr(MessageBody.text, 1, 600),
                Account.kind,
            )
            .join(Folder, Folder.id == Message.folder_id)
            .join(Account, Account.id == Message.account_id)
            .outerjoin(MessageBody, MessageBody.message_id == Message.id)
            .where(Folder.gone.is_(False))
        )

    @staticmethod
    def _to_row(r: Any) -> MessageRow:
        m: Message = r[0]
        preview = m.preview or _WS.sub(" ", r[6] or "").strip()[:200]
        return MessageRow(
            id=m.id,
            account_id=m.account_id,
            account_email=r[1],
            account_name=r[2] or r[1],
            account_color=safe_color(r[3]),
            folder_id=m.folder_id,
            folder_name=r[4],
            folder_role=r[5],
            message_id_header=m.message_id_header,
            thread_key=m.thread_key,
            in_reply_to=m.in_reply_to,
            references=m.references,
            subject=m.subject,
            from_addr=m.from_addr,
            to_addrs=m.to_addrs,
            cc_addrs=m.cc_addrs,
            date=m.date,
            preview=preview,
            is_read=m.is_read,
            is_flagged=m.is_flagged,
            has_attachments=m.has_attachments,
            read_only=r[7] is AccountKind.WEB,
        )

    def _with_tags(self, rows: list[MessageRow]) -> list[MessageRow]:
        found = tags_for(self.s, (r.id for r in rows))
        return [replace(r, tags=tuple(found.get(r.id, ()))) for r in rows]

    def _conditions(
        self,
        scope: AccountScope,
        folder_role: str | None,
        folder_id: int | None,
        f: MessageFilters,
        *,
        tabs: bool = True,
    ) -> list[Any]:
        conds: list[Any] = [scope.apply(Message.account_id)]
        if folder_id is not None:
            folder = self.s.get(Folder, folder_id)
            if folder is None or folder.gone or not scope.contains(folder.account_id):
                raise NotFound("folder not found")
            conds.append(Message.folder_id == folder_id)
        elif folder_role is not None:
            if folder_role not in ROLES:
                raise ValidationError(f"unknown folder {folder_role!r}")
            conds.append(Folder.role == folder_role)
        if f.unread:
            conds.append(Message.is_read.is_(False))
        if f.flagged:
            conds.append(Message.is_flagged.is_(True))
        if f.has_attachment:
            conds.append(Message.has_attachments.is_(True))
        if f.tag_ids:
            tagged = (
                select(MessageTag.message_id)
                .where(MessageTag.tag_id.in_(sorted(f.tag_ids)))
                .group_by(MessageTag.message_id)
                .having(func.count(MessageTag.tag_id) == len(f.tag_ids))
            )
            conds.append(Message.id.in_(tagged))
        if tabs:
            clause = tabs_clause(self.s, f.tabs)
            if clause is not None:
                conds.append(clause)
        return conds

    def list_messages(
        self,
        scope: AccountScope,
        *,
        folder_role: str | None = "inbox",
        folder_id: int | None = None,
        filters: MessageFilters | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> MessagePage:
        """Newest first. ``folder_id`` wins over ``folder_role``; it must lie in the scope."""
        if not 1 <= limit <= MAX_LIMIT:
            raise ValidationError(f"limit must be between 1 and {MAX_LIMIT}")
        f = filters or MessageFilters()
        q = self._row_query().where(*self._conditions(scope, folder_role, folder_id, f))
        if cursor:
            when, last_id = decode_cursor(cursor)
            q = q.where(or_(Message.date < when, and_(Message.date == when, Message.id < last_id)))
        q = q.order_by(Message.date.desc(), Message.id.desc()).limit(limit + 1)
        rows = [self._to_row(r) for r in self.s.execute(q).all()]
        more = len(rows) > limit
        rows = self._with_tags(rows[:limit])
        nxt = encode_cursor(rows[-1].date, rows[-1].id) if more and rows else None
        return MessagePage(rows, nxt)

    def tab_counts(
        self,
        scope: AccountScope,
        *,
        folder_role: str | None = "inbox",
        folder_id: int | None = None,
        filters: MessageFilters | None = None,
    ) -> dict[InboxTab, int]:
        """Unread messages in each inbox tab of the list being shown (its other filters
        apply, its chosen tabs do not)."""
        f = filters or MessageFilters()
        base = (
            select(Message.id)
            .join(Folder, Folder.id == Message.folder_id)
            .where(Folder.gone.is_(False))
            .where(*self._conditions(scope, folder_role, folder_id, f, tabs=False))
        )
        return unread_counts(self.s, base)

    def get_message(self, scope: AccountScope, message_id: int) -> MessageRow:
        r = self.s.execute(
            self._row_query().where(Message.id == message_id, scope.apply(Message.account_id))
        ).first()
        if r is None:
            raise NotFound("message not found")
        return self._with_tags([self._to_row(r)])[0]

    # -- folders ----------------------------------------------------------------------------

    def folder_counts(self, scope: AccountScope) -> FolderSummary:
        unread = func.sum(case((Message.is_read.is_(False), 1), else_=0))
        q = (
            select(Folder, func.count(Message.id), func.coalesce(unread, 0))
            .outerjoin(Message, Message.folder_id == Folder.id)
            .where(scope.apply(Folder.account_id), Folder.gone.is_(False))
            .group_by(Folder.id)
        )
        by_account: dict[int, list[FolderInfo]] = {}
        roles = dict.fromkeys(ROLES, 0)
        for folder, total, n_unread in self.s.execute(q).all():
            info = FolderInfo(
                folder.id, folder.account_id, folder.name, folder.role, int(n_unread), int(total)
            )
            by_account.setdefault(folder.account_id, []).append(info)
            if folder.role in roles:
                roles[folder.role] += info.unread
        accounts = self.s.scalars(
            select(Account)
            .where(
                scope.apply(Account.id),
                # web accounts show once their read-only copies have a folder
                or_(IS_MAIL_ACCOUNT, Account.id.in_(sorted(by_account))),
            )
            .order_by(Account.id)
        ).all()
        order = {r: i for i, r in enumerate(ROLES)}

        def sort_key(fi: FolderInfo) -> tuple[int, str]:
            return (order.get(fi.role or "", len(ROLES)), fi.name.casefold())

        return FolderSummary(
            roles=roles,
            accounts=[
                AccountFolders(
                    a.id,
                    a.email,
                    a.display_name or a.email,
                    safe_color(a.color),
                    sorted(by_account.get(a.id, []), key=sort_key),
                )
                for a in accounts
            ],
        )

    # -- threads ----------------------------------------------------------------------------

    def _candidates(self, seed: Message) -> list[Message]:
        """Messages of the seed's account that may belong to its conversation (a closure over
        message ids, plus same-subject mail for the subject fallback)."""
        found: dict[int, Message] = {seed.id: seed}
        ids: set[str] = set()
        subjects: set[str] = set()
        frontier = [seed]
        base = (
            select(Message)
            .join(Folder, Folder.id == Message.folder_id)
            .where(Message.account_id == seed.account_id, Folder.gone.is_(False))
        )
        for _ in range(_THREAD_ROUNDS):
            new_ids: set[str] = set()
            new_subjects: set[str] = set()
            for m in frontier:
                for mid in (
                    m.message_id_header,
                    *parse_ids(m.references),
                    *parse_ids(m.in_reply_to),
                    *parse_ids(m.thread_key),
                ):
                    if mid not in ids:
                        new_ids.add(mid)
                core = normalize_subject(m.subject)
                if core and core not in subjects:
                    new_subjects.add(core)
            if not new_ids and not new_subjects:
                break
            ids |= new_ids
            subjects |= new_subjects
            conds: list[Any] = []
            if new_ids:
                id_list = sorted(new_ids)
                conds += [
                    Message.message_id_header.in_(id_list),
                    Message.in_reply_to.in_(id_list),
                    Message.thread_key.in_(id_list),
                ]
                conds += [
                    Message.references.like(f"%{_like_escape(i)}%", escape="\\") for i in id_list
                ]
            for core in new_subjects:
                conds.append(Message.subject.like(f"%{_like_escape(core)}%", escape="\\"))
            frontier = []
            for m in self.s.scalars(base.where(or_(*conds))).all():
                if m.id in found:
                    continue
                if not ({m.message_id_header, *parse_ids(m.references)} & ids) and (
                    m.in_reply_to not in ids
                    and m.thread_key not in ids
                    and normalize_subject(m.subject) not in subjects
                ):
                    continue  # a LIKE false positive
                found[m.id] = m
                frontier.append(m)
            if not frontier:
                break
        return list(found.values())

    def get_thread(self, scope: AccountScope, message_id: int) -> list[MessageRow]:
        """The conversation of a message, oldest first, across the folders of its account."""
        seed = self.s.get(Message, message_id)
        if seed is None or not scope.contains(seed.account_id):
            raise NotFound("message not found")
        pool = self._candidates(seed)
        items = [
            ThreadItem(
                id=m.id,
                account_id=m.account_id,
                message_id=m.message_id_header,
                in_reply_to=m.in_reply_to,
                references=parse_ids(m.references),
                subject=m.subject,
                date=m.date,
            )
            for m in pool
        ]
        member_ids = [i.id for i in thread_of(items, seed.id)]
        rows = {
            r.id: r
            for r in (
                self._to_row(x)
                for x in self.s.execute(self._row_query().where(Message.id.in_(member_ids))).all()
            )
        }
        return self._with_tags([rows[i] for i in member_ids if i in rows])
