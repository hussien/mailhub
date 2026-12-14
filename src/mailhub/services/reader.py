"""Reader service: open a message, fetching and caching its body on first open (Sprint 2).

The first open downloads the raw message through the account's provider (``fetch_raw``, wired
by the web layer to the account's sync worker), parses it, and stores text, HTML and the
attachment list in ``message_body``. It also fills ``Message.preview`` and the FTS body and
attachment names. Later opens read the cache only. Opening an unread message marks it read
through ``MailActions`` (optimistic local change + outbox row).

Small inline images (``cid:`` parts) are kept in the attachment list as base64, so the
sandboxed reader frame can show them as ``data:`` URLs without another server round trip.
"""

from __future__ import annotations

import base64
import enum
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from email import message_from_bytes, policy
from email.message import Message as EmailMessage
from typing import Any
from urllib.parse import unquote

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.errors import (
    AuthExpired,
    MailhubError,
    NotFound,
    ProviderUnavailable,
    RateLimited,
    ValidationError,
)
from mailhub.domain.mime import AttachmentMeta, html_to_text, parse_message
from mailhub.domain.scope import AccountScope
from mailhub.events import EventBus
from mailhub.services.mail_actions import MailActions
from mailhub.storage import fts
from mailhub.storage.models import Account, Attachment, Folder, Message, MessageBody
from mailhub.storage.repos import SettingsRepo
from mailhub.sync.apply import PENDING_PREFIX

log = logging.getLogger(__name__)

FetchRaw = Callable[[int, str, str], Awaitable[bytes]]  # (account_id, folder, remote_id)
INLINE_IMAGE_TYPES = frozenset({"image/png", "image/gif", "image/jpeg", "image/webp", "image/bmp"})
MAX_INLINE_IMAGE = 1024 * 1024
MAX_INLINE_TOTAL = 5 * 1024 * 1024
THREAD_LIMIT = 50


WEB_PENDING = (
    "Only the preview has been collected from Outlook on the web so far. The full text "
    "arrives with the next collection, or open it in Outlook."
)


class BodyState(enum.StrEnum):
    READY = "ready"
    OFFLINE = "offline"  # not cached and the server cannot be reached
    NEEDS_REAUTH = "needs_reauth"
    GONE = "gone"  # the server no longer has it


@dataclass(frozen=True)
class AttachmentView:
    filename: str
    content_type: str
    size: int
    inline: bool
    content_id: str | None

    @property
    def size_label(self) -> str:
        return human_size(self.size)


@dataclass(frozen=True)
class ThreadItem:
    id: int
    from_addr: str
    subject: str
    date: datetime
    is_read: bool
    current: bool


@dataclass
class ReaderView:
    message_id: int
    account_id: int
    account_name: str
    account_email: str
    account_color: str
    subject: str
    from_addr: str
    to_addrs: str
    cc_addrs: str
    date: datetime
    is_read: bool
    is_flagged: bool
    can_archive: bool
    state: BodyState
    state_detail: str = ""
    text: str = ""
    html: str = ""
    attachments: list[AttachmentView] = field(default_factory=list)
    thread: list[ThreadItem] = field(default_factory=list)
    read_only: bool = False  # a copy of a web account's mail (Outlook on the web)

    @property
    def has_html(self) -> bool:
        return bool(self.html.strip())

    @property
    def visible_attachments(self) -> list[AttachmentView]:
        """Attachments to list: everything except inline images shown in the body."""
        return [
            a
            for a in self.attachments
            if not (a.inline and a.content_id and a.content_type in INLINE_IMAGE_TYPES)
        ]


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def normalize_cid(cid: str) -> str:
    return unquote(cid).strip().strip("<>").strip().lower()


def inline_images(raw: bytes) -> dict[str, tuple[str, bytes]]:
    """Content-ID -> (content type, bytes) of small inline images."""
    out: dict[str, tuple[str, bytes]] = {}
    try:
        msg: EmailMessage = message_from_bytes(raw, policy=policy.compat32)
    except Exception:  # pragma: no cover - compat32 is lenient
        return out
    total = 0
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        cid = part.get("Content-ID")
        if not cid or ctype not in INLINE_IMAGE_TYPES:
            continue
        try:
            payload = part.get_payload(decode=True)
        except Exception:  # malformed transfer encoding: skip the part
            payload = None
        if not isinstance(payload, bytes) or len(payload) > MAX_INLINE_IMAGE:
            continue
        if total + len(payload) > MAX_INLINE_TOTAL:
            break
        total += len(payload)
        out[normalize_cid(str(cid))] = (ctype, payload)
    return out


def replace_attachments(s: Session, m: Message, parts: list[AttachmentMeta]) -> None:
    """Write the ``attachment`` rows of ``m`` (one per parsed part, in parse order)."""
    s.execute(delete(Attachment).where(Attachment.message_id == m.id))
    for index, a in enumerate(parts):
        s.add(
            Attachment(
                message_id=m.id,
                account_id=m.account_id,
                part_index=index,
                filename=a.filename[:500],
                content_type=a.content_type[:200],
                size=a.size,
                content_id=a.content_id[:500] if a.content_id else None,
                inline=a.inline,
            )
        )


class ReaderService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        clock: Clock,
        actions: MailActions,
        fetch_raw: FetchRaw,
        bus: EventBus | None = None,
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._actions = actions
        self._fetch_raw = fetch_raw
        self._bus = bus

    # -- lookup -----------------------------------------------------------------------------

    def _scope(self, s: Session, scope: AccountScope | None) -> AccountScope:
        return scope if scope is not None else SettingsRepo(s).active_scope()[0]

    def _message(self, s: Session, message_id: int, scope: AccountScope | None) -> Message:
        m = s.scalar(
            select(Message).where(
                Message.id == message_id, self._scope(s, scope).apply(Message.account_id)
            )
        )
        if m is None:
            raise NotFound("message not found")
        return m

    def cached_body(self, message_id: int, scope: AccountScope | None = None) -> MessageBody | None:
        with self._sessions() as s:
            self._message(s, message_id, scope)
            body = s.get(MessageBody, message_id)
            if body is not None:
                s.expunge(body)
            return body

    def inline_image(self, body: MessageBody, cid: str) -> str | None:
        """A ``data:`` URL for an inline image of a cached body, or None."""
        want = normalize_cid(cid)
        for a in body.attachments:
            if normalize_cid(str(a.get("content_id") or "")) == want and a.get("data"):
                ctype = str(a.get("content_type", ""))
                if ctype in INLINE_IMAGE_TYPES:
                    return f"data:{ctype};base64,{a['data']}"
        return None

    # -- open -------------------------------------------------------------------------------

    async def open(
        self, message_id: int, scope: AccountScope | None = None, *, mark_read: bool = True
    ) -> ReaderView:
        with self._sessions() as s:
            m = self._message(s, message_id, scope)
            folder = s.get(Folder, m.folder_id)
            assert folder is not None
            target = (m.account_id, folder.remote_id, m.remote_id)
            cached = s.get(MessageBody, message_id) is not None
            was_read = m.is_read
            account = s.get(Account, m.account_id)
            read_only = account is not None and account.is_web

        if read_only:
            # A copy from Outlook on the web: nothing to download, and the read state is
            # Outlook's (opening it here does not mark it read there).
            if mark_read and self._actions.activity is not None:
                self._actions.activity.messages("read", [message_id])
            detail = "" if cached else WEB_PENDING
            state = BodyState.READY if cached else BodyState.OFFLINE
            return self.view(message_id, scope, state=state, detail=detail)

        state, detail = BodyState.READY, ""
        if not cached:
            state, detail = await self._download(message_id, *target)

        if mark_read and self._actions.activity is not None:
            self._actions.activity.messages("read", [message_id])
        if mark_read and not was_read:
            self._actions.set_state([message_id], "mark_read", quiet=True)
            if self._bus is not None:
                self._bus.publish("mail.changed", account_id=target[0], message_ids=[message_id])
        return self.view(message_id, scope, state=state, detail=detail)

    async def _download(
        self, message_id: int, account_id: int, folder: str, remote_id: str
    ) -> tuple[BodyState, str]:
        if remote_id.startswith(PENDING_PREFIX):
            return BodyState.OFFLINE, "This message is being moved. Its text appears afterwards."
        try:
            raw = await self._fetch_raw(account_id, folder, remote_id)
        except AuthExpired:
            return BodyState.NEEDS_REAUTH, "Sign in to this account again to download it."
        except NotFound:
            return BodyState.GONE, "This message is no longer on the server."
        except (ProviderUnavailable, RateLimited) as exc:
            log.info("body of message %s not downloaded: %s", message_id, exc)
            return BodyState.OFFLINE, "Not downloaded yet: you're offline or the server is down."
        except MailhubError as exc:
            log.warning("body of message %s not downloaded: %s", message_id, exc)
            return BodyState.OFFLINE, "Not downloaded yet: the server refused the request."
        self.store_body(message_id, raw)
        return BodyState.READY, ""

    def store_body(self, message_id: int, raw: bytes) -> None:
        """Parse ``raw`` and cache it for ``message_id`` (body, preview, FTS)."""
        parsed = parse_message(raw)
        images = inline_images(raw)
        attachments: list[dict[str, Any]] = []
        for a in parsed.attachments:
            item: dict[str, Any] = {
                "filename": a.filename,
                "content_type": a.content_type,
                "size": a.size,
                "content_id": a.content_id,
                "inline": a.inline,
            }
            found = images.get(normalize_cid(a.content_id)) if a.content_id else None
            if found is not None and found[0] == a.content_type:
                item["data"] = base64.b64encode(found[1]).decode("ascii")
            attachments.append(item)
        names = " ".join(a.filename for a in parsed.attachments if not a.inline)
        with self._sessions() as s, s.begin():
            m = s.get(Message, message_id)
            if m is None:  # deleted while downloading
                return
            s.merge(
                MessageBody(
                    message_id=message_id,
                    text=parsed.text_body,
                    html=parsed.html_body,
                    attachments=attachments,
                    fetched_at=self._clock.now(),
                )
            )
            m.body_fetched = True
            m.preview = parsed.preview
            replace_attachments(s, m, parsed.attachments)
            m.has_attachments = any(not a.inline for a in parsed.attachments)
            # The full message: its headers and calendar parts settle the inbox tabs. An ad stays
            # one: a provider's own category (Gmail Promotions) is not in the raw message.
            m.is_ad = parsed.is_ad or (m.is_ad and m.kinds_checked)
            m.is_meeting, m.kinds_checked = parsed.is_meeting, True
            fts.index_message(
                s,
                m.id,
                subject=m.subject,
                sender=m.from_addr,
                recipients=f"{m.to_addrs} {m.cc_addrs}".strip(),
                body=parsed.text_body or html_to_text(parsed.html_body),
                attachment_names=names,
            )

    def view(
        self,
        message_id: int,
        scope: AccountScope | None = None,
        *,
        state: BodyState = BodyState.READY,
        detail: str = "",
    ) -> ReaderView:
        with self._sessions() as s:
            sc = self._scope(s, scope)
            m = self._message(s, message_id, sc)
            account = s.get(Account, m.account_id)
            assert account is not None
            body = s.get(MessageBody, message_id)
            if body is None and state is BodyState.READY:
                state = BodyState.OFFLINE
                detail = (
                    WEB_PENDING
                    if account.is_web
                    else "Not downloaded yet: you're offline or the server is down."
                )
            thread: list[ThreadItem] = []
            if m.thread_key:
                rows = s.scalars(
                    select(Message)
                    .where(Message.thread_key == m.thread_key, sc.apply(Message.account_id))
                    .order_by(Message.date)
                    .limit(THREAD_LIMIT)
                ).all()
                if len(rows) > 1:
                    thread = [
                        ThreadItem(r.id, r.from_addr, r.subject, r.date, r.is_read, r.id == m.id)
                        for r in rows
                    ]
            return ReaderView(
                message_id=m.id,
                account_id=account.id,
                account_name=account.display_name or account.email,
                account_email=account.email,
                account_color=account.color,
                subject=m.subject,
                from_addr=m.from_addr,
                to_addrs=m.to_addrs,
                cc_addrs=m.cc_addrs,
                date=m.date,
                is_read=m.is_read,
                is_flagged=m.is_flagged,
                can_archive=self._archive_folder(s, m) is not None,
                state=state,
                state_detail=detail,
                text=body.text if body else "",
                html=body.html if body else "",
                attachments=[
                    AttachmentView(
                        filename=str(a.get("filename", "")),
                        content_type=str(a.get("content_type", "")),
                        size=int(a.get("size", 0)),
                        inline=bool(a.get("inline")),
                        content_id=a.get("content_id"),
                    )
                    for a in (body.attachments if body else [])
                ],
                thread=thread,
                read_only=account.is_web,
            )

    # -- actions ----------------------------------------------------------------------------

    def _archive_folder(self, s: Session, m: Message) -> Folder | None:
        f = s.scalar(
            select(Folder).where(
                Folder.account_id == m.account_id, Folder.role == "archive", Folder.gone.is_(False)
            )
        )
        return None if f is None or f.id == m.folder_id else f

    def _changed(self, account_id: int, message_id: int) -> None:
        if self._bus is not None:
            self._bus.publish("mail.changed", account_id=account_id, message_ids=[message_id])

    def set_flag(self, message_id: int, flagged: bool, scope: AccountScope | None = None) -> None:
        with self._sessions() as s:
            account_id = self._message(s, message_id, scope).account_id
        self._actions.set_state([message_id], "flag" if flagged else "unflag")
        self._changed(account_id, message_id)

    def mark_unread(self, message_id: int, scope: AccountScope | None = None) -> None:
        with self._sessions() as s:
            account_id = self._message(s, message_id, scope).account_id
        self._actions.set_state([message_id], "mark_unread")
        self._changed(account_id, message_id)

    def archive(self, message_id: int, scope: AccountScope | None = None) -> None:
        with self._sessions() as s:
            m = self._message(s, message_id, scope)
            target = self._archive_folder(s, m)
            if target is None:
                raise ValidationError("This account has no Archive folder.")
            account_id, target_id = m.account_id, target.id
        self._actions.move([message_id], target_id)
        self._changed(account_id, message_id)
