"""Messages, threads and folders JSON API (Sprint 2, MAIL-1/2/5).

Lists take ``accounts=all|1,3``; when it is missing they use the active scope saved in
settings, so the API shows what the UI shows.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.mail_kinds import parse_tabs
from mailhub.domain.scope import AccountScope
from mailhub.domain.tags import TagChip, parse_tag_ids
from mailhub.services.mail import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    FolderSummary,
    MailService,
    MessageFilters,
    MessageRow,
)
from mailhub.services.mail_actions import MAX_BULK, BulkResult
from mailhub.services.tags import TAG_ACTIONS, TagService
from mailhub.storage.repos import SettingsRepo
from mailhub.web.deps import DbSession

router = APIRouter()

BulkAction = Literal[
    "archive", "delete", "mark_read", "mark_unread", "flag", "unflag", "tag", "untag"
]


def resolve_scope(db: DbSession, accounts: str | None) -> AccountScope:
    if accounts is None:
        scope, _ = SettingsRepo(db).active_scope()
        return scope
    return AccountScope.parse(accounts)


class TagChipOut(BaseModel):
    id: int
    name: str
    color: str

    @classmethod
    def of(cls, t: TagChip) -> TagChipOut:
        return cls(id=t.id, name=t.name, color=t.color)


class MessageOut(BaseModel):
    id: int
    account_id: int
    account_email: str
    account_name: str
    account_color: str
    folder_id: int
    folder_name: str
    folder_role: str | None
    message_id: str
    subject: str
    from_addr: str
    to_addrs: str
    cc_addrs: str
    date: datetime
    preview: str
    is_read: bool
    is_flagged: bool
    has_attachments: bool
    tags: list[TagChipOut] = []

    @classmethod
    def of(cls, r: MessageRow) -> MessageOut:
        return cls(
            id=r.id,
            account_id=r.account_id,
            account_email=r.account_email,
            account_name=r.account_name,
            account_color=r.account_color,
            folder_id=r.folder_id,
            folder_name=r.folder_name,
            folder_role=r.folder_role,
            message_id=r.message_id_header,
            subject=r.subject,
            from_addr=r.from_addr,
            to_addrs=r.to_addrs,
            cc_addrs=r.cc_addrs,
            date=r.date,
            preview=r.preview,
            is_read=r.is_read,
            is_flagged=r.is_flagged,
            has_attachments=r.has_attachments,
            tags=[TagChipOut.of(t) for t in r.tags],
        )


class MessagePageOut(BaseModel):
    items: list[MessageOut]
    next_cursor: str | None


class MessagePatch(BaseModel):
    read: bool | None = None
    flagged: bool | None = None


class BulkIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=MAX_BULK)
    action: BulkAction
    tag_id: int | None = None  # for "tag" / "untag"


class BulkAccountOut(BaseModel):
    account_id: int
    message_ids: list[int]
    operations: list[int]
    error: str | None


class BulkOut(BaseModel):
    action: str
    applied: list[int]
    missing: list[int]
    accounts: list[BulkAccountOut]

    @classmethod
    def of(cls, r: BulkResult) -> BulkOut:
        return cls(
            action=r.action,
            applied=r.applied,
            missing=r.missing,
            accounts=[
                BulkAccountOut(
                    account_id=a.account_id,
                    message_ids=a.message_ids,
                    operations=a.op_ids,
                    error=a.error,
                )
                for a in r.accounts
            ],
        )


class ThreadOut(BaseModel):
    message_id: int
    messages: list[MessageOut]


class FolderOut(BaseModel):
    id: int
    name: str
    role: str | None
    unread: int
    total: int


class AccountFoldersOut(BaseModel):
    account_id: int
    email: str
    name: str
    color: str
    folders: list[FolderOut]


class FoldersOut(BaseModel):
    roles: dict[str, int]
    accounts: list[AccountFoldersOut]

    @classmethod
    def of(cls, f: FolderSummary) -> FoldersOut:
        return cls(
            roles=f.roles,
            accounts=[
                AccountFoldersOut(
                    account_id=a.account_id,
                    email=a.email,
                    name=a.name,
                    color=a.color,
                    folders=[
                        FolderOut(id=x.id, name=x.name, role=x.role, unread=x.unread, total=x.total)
                        for x in a.folders
                    ],
                )
                for a in f.accounts
            ],
        )


@router.get("/messages")
def list_messages(
    db: DbSession,
    accounts: Annotated[str | None, Query()] = None,
    folder: Annotated[str | None, Query()] = None,
    folder_id: Annotated[int | None, Query()] = None,
    unread: bool = False,
    flagged: bool = False,
    has_attachment: bool = False,
    tags: Annotated[str | None, Query()] = None,
    tabs: Annotated[str | None, Query()] = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
) -> MessagePageOut:
    page = MailService(db).list_messages(
        resolve_scope(db, accounts),
        folder_role=folder or ("inbox" if folder_id is None else None),
        folder_id=folder_id,
        filters=MessageFilters(
            unread=unread,
            flagged=flagged,
            has_attachment=has_attachment,
            tag_ids=parse_tag_ids(tags),
            tabs=parse_tabs(tabs),
        ),
        cursor=cursor,
        limit=limit,
    )
    return MessagePageOut(
        items=[MessageOut.of(r) for r in page.items], next_cursor=page.next_cursor
    )


@router.get("/messages/{message_id}")
def get_message(
    message_id: int, db: DbSession, accounts: Annotated[str | None, Query()] = None
) -> MessageOut:
    return MessageOut.of(MailService(db).get_message(AccountScope.parse(accounts), message_id))


@router.patch("/messages/{message_id}")
def patch_message(
    message_id: int, body: MessagePatch, db: DbSession, request: Request
) -> MessageOut:
    if body.read is None and body.flagged is None:
        raise ValidationError("nothing to change: send read and/or flagged")
    mh = request.app.state.mh
    svc = MailService(db)
    current = svc.get_message(AccountScope.all(), message_id)
    if body.read is not None and body.read != current.is_read:
        mh.actions.set_state([message_id], "mark_read" if body.read else "mark_unread")
    if body.flagged is not None and body.flagged != current.is_flagged:
        mh.actions.set_state([message_id], "flag" if body.flagged else "unflag")
    mh.bus.publish("mail.changed", account_id=current.account_id)
    db.expire_all()  # the actions wrote through their own session
    return MessageOut.of(svc.get_message(AccountScope.all(), message_id))


def run_bulk(request: Request, ids: list[int], action: str) -> BulkResult:
    mh = request.app.state.mh
    result: BulkResult = mh.actions.bulk(ids, action)
    for a in result.accounts:
        if a.error is None:
            mh.bus.publish("mail.changed", account_id=a.account_id)
    return result


@router.post("/messages/bulk")
def bulk(body: BulkIn, request: Request) -> BulkOut:
    if body.action in TAG_ACTIONS:  # local only, no outbox (TAG-1)
        mh = request.app.state.mh
        result = TagService(mh.sessions, mh.clock, mh.bus, mh.activity).bulk(
            body.ids, body.action, body.tag_id
        )
    else:
        result = run_bulk(request, body.ids, body.action)
    if not result.accounts:
        raise NotFound("none of these messages exist")
    return BulkOut.of(result)


@router.get("/threads/{message_id}")
def get_thread(
    message_id: int, db: DbSession, accounts: Annotated[str | None, Query()] = None
) -> ThreadOut:
    rows = MailService(db).get_thread(AccountScope.parse(accounts), message_id)
    return ThreadOut(message_id=message_id, messages=[MessageOut.of(r) for r in rows])


@router.get("/folders")
def folders(db: DbSession, accounts: Annotated[str | None, Query()] = None) -> FoldersOut:
    return FoldersOut.of(MailService(db).folder_counts(resolve_scope(db, accounts)))
