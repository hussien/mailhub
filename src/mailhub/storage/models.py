"""SQLAlchemy models. Sprint 0 holds the core tables; later sprints add theirs via migrations."""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from mailhub.storage.types import UTCDateTime


class Base(DeclarativeBase):
    pass


class AccountKind(enum.StrEnum):
    IMAP = "imap"
    GMAIL = "gmail"
    GRAPH = "graph"
    # Outlook on the web (or another webmail) shown in the desktop window. No secret, folders
    # or messages: never synced, never part of a mail scope (``AccountRepo`` leaves it out).
    WEB = "web"


class AccountState(enum.StrEnum):
    SYNCING = "syncing"
    IDLE = "idle"
    PAUSED = "paused"
    NEEDS_REAUTH = "needs_reauth"
    ERROR = "error"


class OperationStatus(enum.StrEnum):
    QUEUED = "queued"
    IN_FLIGHT = "in_flight"
    DONE = "done"
    FAILED = "failed"
    CONFLICT = "conflict"


class Account(Base):
    __tablename__ = "account"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[AccountKind] = mapped_column(Enum(AccountKind, native_enum=False))
    email: Mapped[str] = mapped_column(String(320))
    display_name: Mapped[str] = mapped_column(String(200), default="")
    color: Mapped[str] = mapped_column(String(9), default="#3b82f6")
    signature_html: Mapped[str] = mapped_column(Text, default="")
    # Connection settings only; secrets live in SecretStore, keyed by ``secret_ref``.
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    secret_ref: Mapped[str] = mapped_column(String(100))
    state: Mapped[AccountState] = mapped_column(
        Enum(AccountState, native_enum=False), default=AccountState.IDLE
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    notifications: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())

    folders: Mapped[list[Folder]] = relationship(
        back_populates="account", cascade="all, delete-orphan", passive_deletes=True
    )

    __table_args__ = (UniqueConstraint("kind", "email", name="uq_account_kind_email"),)

    @property
    def is_web(self) -> bool:
        return self.kind is AccountKind.WEB


class AccountGroup(Base):
    """A saved account selection, such as Work."""

    __tablename__ = "account_group"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)


class AccountGroupMember(Base):
    __tablename__ = "account_group_member"

    group_id: Mapped[int] = mapped_column(
        ForeignKey("account_group.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="CASCADE"), primary_key=True
    )


class Folder(Base):
    __tablename__ = "folder"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id", ondelete="CASCADE"))
    remote_id: Mapped[str] = mapped_column(String(500))
    name: Mapped[str] = mapped_column(String(500))
    role: Mapped[str | None] = mapped_column(String(20), nullable=True)  # inbox, sent, trash...
    cursor: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    gone: Mapped[bool] = mapped_column(Boolean, default=False)

    account: Mapped[Account] = relationship(back_populates="folders")

    __table_args__ = (UniqueConstraint("account_id", "remote_id", name="uq_folder_remote"),)


class Message(Base):
    __tablename__ = "message"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id", ondelete="CASCADE"))
    folder_id: Mapped[int] = mapped_column(ForeignKey("folder.id", ondelete="CASCADE"))
    remote_id: Mapped[str] = mapped_column(String(500))
    message_id_header: Mapped[str] = mapped_column(String(998))
    thread_key: Mapped[str | None] = mapped_column(String(998), nullable=True)
    in_reply_to: Mapped[str | None] = mapped_column(String(998), nullable=True)
    references: Mapped[str | None] = mapped_column(Text, nullable=True)
    subject: Mapped[str] = mapped_column(Text, default="")
    from_addr: Mapped[str] = mapped_column(String(998), default="")
    to_addrs: Mapped[str] = mapped_column(Text, default="")
    cc_addrs: Mapped[str] = mapped_column(Text, default="")
    date: Mapped[datetime] = mapped_column(UTCDateTime())
    preview: Mapped[str] = mapped_column(String(300), default="")
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    is_flagged: Mapped[bool] = mapped_column(Boolean, default=False)
    has_attachments: Mapped[bool] = mapped_column(Boolean, default=False)
    body_fetched: Mapped[bool] = mapped_column(Boolean, default=False)
    # Web accounts only: the Outlook on the web item id that opens this copy in the site.
    web_open_id: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Inbox tabs (``domain/mail_kinds.py``): marketing mail and meeting invitations. Set when
    # the row is stored and again when its body is cached. ``kinds_checked`` is False for rows
    # stored before the tabs existed, until their headers are read again (``KindsBackfill``).
    is_ad: Mapped[bool] = mapped_column(Boolean, default=False)
    is_meeting: Mapped[bool] = mapped_column(Boolean, default=False)
    kinds_checked: Mapped[bool] = mapped_column(Boolean, default=True)

    __table_args__ = (
        UniqueConstraint("account_id", "folder_id", "remote_id", name="uq_message_remote"),
        Index("ix_message_account_date", "account_id", "date"),
        Index("ix_message_msgid", "message_id_header"),
        Index("ix_message_thread", "thread_key"),
    )


class PendingOperation(Base):
    """Outbox row: a user action that changes remote state, replayed by the sync engine."""

    __tablename__ = "pending_operation"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(30))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[OperationStatus] = mapped_column(
        Enum(OperationStatus, native_enum=False), default=OperationStatus.QUEUED
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(200), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    # Sends only: not sent before this time (the undo window), and the user action that
    # queued it (``send_audit.intent_token``). A send row without a valid one is refused.
    not_before: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    intent_token: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (Index("ix_pending_account_status", "account_id", "status"),)


class Setting(Base):
    """Key-value user preferences (active scope, week start, and so on). Never secrets."""

    __tablename__ = "setting"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[object] = mapped_column(JSON)


class Notification(Base):
    """User-visible notices: failed operations, rolled-back changes, re-auth needed."""

    __tablename__ = "notification"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("account.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    read: Mapped[bool] = mapped_column(Boolean, default=False)


class MessageBody(Base):
    """Body and attachment list of a message, fetched on demand and cached (Sprint 2)."""

    __tablename__ = "message_body"

    message_id: Mapped[int] = mapped_column(
        ForeignKey("message.id", ondelete="CASCADE"), primary_key=True
    )
    text: Mapped[str] = mapped_column(Text, default="")
    html: Mapped[str] = mapped_column(Text, default="")
    # [{"filename", "content_type", "size", "content_id", "inline"}]
    attachments: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime())


class Attachment(Base):
    """One attachment (or inline part) of a message, listed across accounts (Sprint 4).

    Rows are written when a body is cached (``ReaderService.store_body``) and, for Outlook on
    the web copies, from what the collector saw (``remote_ref``). ``part_index`` is the
    attachment's position in ``parse_message(raw).attachments``, so the bytes can be cut out
    of the raw message again (``domain.attachments.extract_part``). The bytes themselves live
    only in the on-disk cache (``storage/blobs.py``), never in the database.
    """

    __tablename__ = "attachment"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("message.id", ondelete="CASCADE"))
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id", ondelete="CASCADE"))
    part_index: Mapped[int] = mapped_column(Integer)
    filename: Mapped[str] = mapped_column(String(500), default="")
    content_type: Mapped[str] = mapped_column(String(200), default="application/octet-stream")
    size: Mapped[int] = mapped_column(Integer, default=0)
    content_id: Mapped[str | None] = mapped_column(String(500), nullable=True)
    inline: Mapped[bool] = mapped_column(Boolean, default=False)
    # Outlook on the web copies: the site's own attachment id (no bytes are downloaded here).
    remote_ref: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    __table_args__ = (
        UniqueConstraint("message_id", "part_index", name="uq_attachment_part"),
        Index("ix_attachment_account", "account_id"),
    )


class Draft(Base):
    """A message being written. ``version`` increases on every save (optimistic locking)."""

    __tablename__ = "draft"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id", ondelete="CASCADE"))
    reply_to_message_id: Mapped[int | None] = mapped_column(
        ForeignKey("message.id", ondelete="SET NULL"), nullable=True
    )
    mode: Mapped[str] = mapped_column(String(20), default="new")  # new, reply, reply_all, forward
    to_addrs: Mapped[list[str]] = mapped_column(JSON, default=list)
    cc_addrs: Mapped[list[str]] = mapped_column(JSON, default=list)
    bcc_addrs: Mapped[list[str]] = mapped_column(JSON, default=list)
    subject: Mapped[str] = mapped_column(Text, default="")
    body_text: Mapped[str] = mapped_column(Text, default="")
    body_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    sent_message_id: Mapped[str | None] = mapped_column(String(998), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class DraftImage(Base):
    """An inline image of a draft, sent as a ``cid:`` part (multipart/related). The draft's
    HTML refers to it as ``cid:<cid>``; the editor shows it from the draft's image URL."""

    __tablename__ = "draft_image"
    __table_args__ = (UniqueConstraint("draft_id", "cid"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    draft_id: Mapped[int] = mapped_column(ForeignKey("draft.id", ondelete="CASCADE"), index=True)
    cid: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str] = mapped_column(String(100))
    filename: Mapped[str] = mapped_column(String(255), default="")
    size: Mapped[int] = mapped_column(Integer)
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


class Tag(Base):
    """A user tag with a colour (TAG-1). Tags are global, not per account."""

    __tablename__ = "tag"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    name_key: Mapped[str] = mapped_column(String(100), unique=True)
    color: Mapped[str] = mapped_column(String(7))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


class MessageTag(Base):
    """A tag on one message row (one reply, never a whole thread: TAG-2)."""

    __tablename__ = "message_tag"

    message_id: Mapped[int] = mapped_column(
        ForeignKey("message.id", ondelete="CASCADE"), primary_key=True
    )
    tag_id: Mapped[int] = mapped_column(ForeignKey("tag.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())

    __table_args__ = (Index("ix_message_tag_tag", "tag_id", "message_id"),)


class TagRetained(Base):
    """Tags of a message row that sync or a delete removed, kept by Message-ID so they are put
    back when the same message shows up again in that account (TAG-4: folder recreated on the
    server, message moved by another client, deleted locally then seen again)."""

    __tablename__ = "tag_retained"

    account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="CASCADE"), primary_key=True
    )
    message_id_header: Mapped[str] = mapped_column(String(998), primary_key=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("tag.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


class SendStatus(enum.StrEnum):
    QUEUED = "queued"  # waiting in the outbox (undo window, or offline)
    HELD = "held"  # sending is turned off; waits until it is on again
    UNDONE = "undone"  # the user pressed Undo
    SENT = "sent"
    FAILED = "failed"
    REFUSED = "refused"  # not queued (sending off) or not sent (no valid user action)


class SendAudit(Base):
    """One send attempt and its outcome (Sent audit page). Kept when the account is removed.

    It is also the stored user action of a send: the outbox only sends a row whose
    ``intent_token`` matches an audit row with a valid trigger, account and Message-ID."""

    __tablename__ = "send_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("account.id", ondelete="SET NULL"), nullable=True, index=True
    )
    account_label: Mapped[str] = mapped_column(String(320), default="")
    draft_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    op_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    from_addr: Mapped[str] = mapped_column(String(998), default="")
    to_addrs: Mapped[list[str]] = mapped_column(JSON, default=list)
    cc_addrs: Mapped[list[str]] = mapped_column(JSON, default=list)
    bcc_addrs: Mapped[list[str]] = mapped_column(JSON, default=list)
    subject: Mapped[str] = mapped_column(Text, default="")
    message_id: Mapped[str] = mapped_column(String(998), default="")
    trigger: Mapped[str] = mapped_column(String(60))
    intent_token: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    status: Mapped[SendStatus] = mapped_column(Enum(SendStatus, native_enum=False))
    note: Mapped[str] = mapped_column(Text, default="")
    not_before: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # [{"at": iso time, "status": ..., "note": ...}], oldest first
    history: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)


class CalendarSource(enum.StrEnum):
    LOCAL = "local"  # MailHub's own calendar on this computer: add, edit, delete
    ICS = "ics"  # an iCal link (Google's secret address, a published calendar): read only
    WEB = "web"  # an Outlook on the web account's calendar, read in the desktop window
    GOOGLE = "google"  # a Google Calendar of a Gmail account signed in with Google (API)
    GRAPH = "graph"  # an Outlook calendar of a Microsoft Graph account (API)


class Calendar(Base):
    """One calendar in the unified view. ``account_id`` ties it to an account (its colour and
    the account filter); MailHub's own calendar has none and is always in scope."""

    __tablename__ = "calendar"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("account.id", ondelete="CASCADE"), nullable=True
    )
    source: Mapped[CalendarSource] = mapped_column(Enum(CalendarSource, native_enum=False))
    name: Mapped[str] = mapped_column(String(200))
    color: Mapped[str | None] = mapped_column(String(9), nullable=True)  # None: the account's
    # The iCal link is a credential (Google's secret address): kept in the SecretStore.
    secret_ref: Mapped[str | None] = mapped_column(String(100), nullable=True)
    shown: Mapped[bool] = mapped_column(Boolean, default=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    # API calendars (Google, Graph): the provider's calendar id, whether the account may add
    # and change events in it, whether it is the account's main calendar, the incremental
    # sync cursor (Google syncToken) and the end of the last full window read.
    remote_id: Mapped[str | None] = mapped_column(String(500), nullable=True)
    can_write: Mapped[bool] = mapped_column(Boolean, default=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    sync_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    window_end: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    @property
    def writable(self) -> bool:
        if self.source in (CalendarSource.GOOGLE, CalendarSource.GRAPH):
            return self.can_write
        return self.source is CalendarSource.LOCAL


class CalendarEvent(Base):
    """An event: a single one, a recurring series' master (``rrule`` set, expanded when
    shown) or one changed occurrence of a series (``recurrence_id`` set)."""

    __tablename__ = "calendar_event"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    calendar_id: Mapped[int] = mapped_column(ForeignKey("calendar.id", ondelete="CASCADE"))
    uid: Mapped[str] = mapped_column(String(500))
    recurrence_id: Mapped[str] = mapped_column(String(40), default="")  # "" for the master
    summary: Mapped[str] = mapped_column(String(1000), default="")
    location: Mapped[str] = mapped_column(String(1000), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    start: Mapped[datetime] = mapped_column(UTCDateTime())
    end: Mapped[datetime] = mapped_column(UTCDateTime())
    all_day: Mapped[bool] = mapped_column(Boolean, default=False)
    # The whole VEVENT (with its own and its series' time zones) for recurring series.
    ical: Mapped[str | None] = mapped_column(Text, nullable=True)
    rrule: Mapped[str | None] = mapped_column(Text, nullable=True)
    repeat_until: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False)
    organizer: Mapped[str] = mapped_column(String(320), default="")
    web_open_id: Mapped[str | None] = mapped_column(String(500), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())
    # API calendars: the provider's event id, its version (Google etag, Graph @odata.etag:
    # sent as If-Match so a change made elsewhere is a conflict) and, for one occurrence of a
    # series, the series' id.
    remote_id: Mapped[str | None] = mapped_column(String(500), nullable=True)
    etag: Mapped[str | None] = mapped_column(String(200), nullable=True)
    series_id: Mapped[str | None] = mapped_column(String(500), nullable=True)

    __table_args__ = (
        UniqueConstraint("calendar_id", "uid", "recurrence_id", name="uq_event_uid"),
        Index("ix_event_range", "calendar_id", "start", "end"),
    )


class ChatApp(Base):
    """A chat or meeting app in the Chats tab (Teams, Zoom, Meet or any other web app). Not
    account data: it holds no mail and no secret (the site signs in in its own profile)."""

    __tablename__ = "chat_app"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    preset: Mapped[str] = mapped_column(String(20))  # teams, zoom, meet or custom
    name: Mapped[str] = mapped_column(String(60))
    url: Mapped[str] = mapped_column(String(2000))
    color: Mapped[str] = mapped_column(String(7))
    # The app's own picture, a checked data: URL (PNG, JPEG, GIF or WebP); None: built-in icon
    # or the app's initials.
    icon: Mapped[str | None] = mapped_column(Text, nullable=True)
    notifications: Mapped[bool] = mapped_column(Boolean, default=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
