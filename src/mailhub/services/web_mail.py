"""Read-only copies of Outlook on the web mail in the unified inbox.

The desktop window collects what a web account's signed-in Outlook page loads and posts it here
in batches (``mailhub.domain.web_mail``). Copies are stored like synced mail (folder, message,
body, search index) under the web account, so they appear in the unified list, search and tags.
They are read-only: read state, flags, moves and deletes stay in Outlook, and the copies follow
what Outlook shows at the next collection. Tags are mailhub's own and stay.

Collection runs only while the desktop window is open. Its health is kept on the account row
(``last_sync_at`` = last good collection, ``last_error`` = what went wrong).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.mime import html_to_text
from mailhub.domain.web_mail import (
    COLLECT_KEY,
    CONV_PREFIX,
    Address,
    CollectedBatch,
    CollectedMessage,
    WebFolder,
    collect_base,
    collects,
    item_url,
)
from mailhub.events import EventBus
from mailhub.storage import fts
from mailhub.storage.models import (
    Account,
    AccountState,
    Folder,
    Message,
    MessageBody,
    MessageTag,
)
from mailhub.storage.tagkeep import restore_tags, retain_tags

log = logging.getLogger(__name__)

NEED_ITEMS = 20
DEFAULT_INTERVAL = 300  # seconds between collections while the window is open
STALE_AFTER = timedelta(minutes=30)


@dataclass
class IngestResult:
    inserted: int = 0
    updated: int = 0
    deleted: int = 0
    need_items: list[tuple[str, str]] = field(default_factory=list)  # (remote_id, open_id)

    @property
    def changed(self) -> bool:
        return bool(self.inserted or self.updated or self.deleted)


@dataclass(frozen=True)
class CollectTarget:
    id: int
    base: str
    interval: int


@dataclass(frozen=True)
class CollectHealth:
    """What the account page and the picker say about collection."""

    enabled: bool
    supported: bool
    last_ok: datetime | None
    error: str | None
    stale: bool

    @property
    def problem(self) -> str | None:
        if not (self.enabled and self.supported):
            return None
        if self.error:
            return self.error
        if self.stale:
            return "Outlook mail has not been collected for a while. Is mailhub's window open?"
        return None


def collect_enabled(a: Account) -> bool:
    return collects(dict(a.config))


def _addr_list(addrs: tuple[Address, ...]) -> str:
    return ", ".join(a.header() for a in addrs)


class WebMailService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        clock: Clock,
        bus: EventBus,
        *,
        allow_loopback_http: bool = False,
        interval: int = DEFAULT_INTERVAL,
        attached: Callable[[], bool] = lambda: False,
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._bus = bus
        self.allow_loopback_http = allow_loopback_http
        self.interval = interval
        self._attached = attached

    @property
    def desktop_attached(self) -> bool:
        """Whether mailhub's desktop window (which does the collecting) is open."""
        return self._attached()

    # -- accounts -----------------------------------------------------------------------------

    def _web(self, s: Session, account_id: int) -> Account:
        a = s.get(Account, account_id)
        if a is None or not a.is_web:
            raise NotFound(f"web account {account_id} not found")
        return a

    def _base(self, a: Account) -> str | None:
        return collect_base(
            str(dict(a.config).get("web_url", "")), allow_loopback_http=self.allow_loopback_http
        )

    def targets(self) -> list[CollectTarget]:
        """Web accounts whose mail the desktop window should collect."""
        with self._sessions() as s:
            rows = s.scalars(select(Account).order_by(Account.id)).all()
            out = []
            for a in rows:
                base = self._base(a) if a.is_web and collect_enabled(a) else None
                if base is not None:
                    out.append(CollectTarget(a.id, base, self.interval))
            return out

    def set_enabled(self, account_id: int, enabled: bool) -> None:
        """Turn collection on or off. Off also deletes the copies (tags are kept for later)."""
        with self._sessions() as s, s.begin():
            a = self._web(s, account_id)
            if enabled and self._base(a) is None:
                raise ValidationError("Only Outlook on the web mail can be copied into mailhub.")
            cfg = dict(a.config)
            cfg[COLLECT_KEY] = bool(enabled)
            a.config = cfg
            if not enabled:
                ids = list(s.scalars(select(Message.id).where(Message.account_id == a.id)))
                if ids:
                    retain_tags(s, ids, self._clock.now())
                    fts.delete_messages(s, ids)
                    s.execute(delete(Message).where(Message.id.in_(ids)))
                a.last_error = None
        self._bus.publish("web.accounts", account_id=account_id)
        self._bus.publish("mail.changed", account_id=account_id, message_ids=[])

    def health(self, account_id: int) -> CollectHealth:
        with self._sessions() as s:
            a = self._web(s, account_id)
            last = a.last_sync_at
            stale = (
                self.desktop_attached
                and last is not None
                and self._clock.now() - last > STALE_AFTER
            )
            return CollectHealth(
                collect_enabled(a), self._base(a) is not None, last, a.last_error, stale
            )

    def open_url(self, account_id: int, message_id: int) -> str | None:
        """The Outlook on the web address that opens this copy, or None."""
        with self._sessions() as s:
            a = self._web(s, account_id)
            m = s.get(Message, message_id)
            base = self._base(a)
            if m is None or m.account_id != a.id or base is None:
                return None
            folder = s.get(Folder, m.folder_id)
            open_id = m.web_open_id or (
                None if m.remote_id.startswith(CONV_PREFIX) else m.remote_id
            )
            if folder is None or not open_id:
                return None
            return item_url(base, folder.remote_id, open_id)

    def request_refresh(self, account_id: int | None = None) -> bool:
        """Ask the desktop window to collect now. False when no window is open to do it."""
        self._bus.publish("web.refresh", account_id=account_id)
        return self.desktop_attached

    def status(self, account_id: int, ok: bool, detail: str) -> None:
        """The desktop window's report after a collection round."""
        detail = " ".join(detail.split())[:500]
        with self._sessions() as s, s.begin():
            a = self._web(s, account_id)
            now = self._clock.now()
            if ok:
                a.last_sync_at = now
                a.last_error = detail or None
                a.state = AccountState.IDLE
            else:
                a.last_error = detail or "Collecting Outlook mail failed."
                a.last_error_at = now
                a.state = AccountState.ERROR
        self._bus.publish("web.collect", account_id=account_id, ok=ok)

    # -- copies -------------------------------------------------------------------------------

    def _folder(self, s: Session, account_id: int, wf: WebFolder) -> Folder:
        f = s.scalar(
            select(Folder).where(Folder.account_id == account_id, Folder.remote_id == wf.key)
        )
        if f is None:
            f = Folder(account_id=account_id, remote_id=wf.key, name=wf.name, role=wf.role)
            s.add(f)
            s.flush()
        return f

    def ingest(self, account_id: int, batch: CollectedBatch) -> IngestResult:
        result = IngestResult()
        with self._sessions() as s, s.begin():
            a = self._web(s, account_id)
            if not collect_enabled(a):
                return result
            folder = self._folder(s, a.id, batch.folder)
            rows = s.scalars(select(Message).where(Message.folder_id == folder.id)).all()
            by_remote = {m.remote_id: m for m in rows}
            now = self._clock.now()
            inserted: list[Message] = []
            for cm in batch.messages:
                m = by_remote.get(cm.remote_id)
                if m is None:
                    m = self._insert(s, a, folder, cm)
                    by_remote[cm.remote_id] = m
                    inserted.append(m)
                    result.inserted += 1
                elif self._update(m, cm):
                    result.updated += 1
                if cm.body is not None:
                    self._store_body(s, m, cm, now)
                if not cm.is_conversation and cm.conversation_id:
                    # The conversation's own messages are here: its stand-in row goes.
                    placeholder = by_remote.pop(CONV_PREFIX + cm.conversation_id, None)
                    if placeholder is not None:
                        self._move_tags(s, placeholder.id, m.id)
                        self._drop(s, [placeholder])
                        result.deleted += 1
            s.flush()
            for m in inserted:
                self._index(s, m, None)
            restore_tags(s, inserted, now)
            if batch.listing_oldest is not None:
                listed = {cm.remote_id for cm in batch.messages}
                listed_convs = {cm.conversation_id for cm in batch.messages if cm.conversation_id}
                gone = [
                    m
                    for rid, m in by_remote.items()
                    if rid not in listed
                    and m.date >= batch.listing_oldest
                    and not (m.thread_key and m.thread_key[4:] in listed_convs)
                ]
                if gone:
                    retain_tags(s, [m.id for m in gone], now)
                    self._drop(s, gone)
                    result.deleted += len(gone)
            result.need_items = [
                (m.remote_id, m.web_open_id or m.remote_id)
                for m in s.scalars(
                    select(Message)
                    .where(
                        Message.folder_id == folder.id,
                        Message.body_fetched.is_(False),
                        Message.web_open_id.is_not(None),
                    )
                    .order_by(Message.date.desc())
                    .limit(NEED_ITEMS)
                )
            ]
        if result.changed:
            self._bus.publish("mail.changed", account_id=account_id, message_ids=[])
        return result

    def _insert(self, s: Session, a: Account, folder: Folder, cm: CollectedMessage) -> Message:
        m = Message(
            account_id=a.id,
            folder_id=folder.id,
            remote_id=cm.remote_id,
            message_id_header=cm.message_id_header,
            thread_key=cm.thread_key,
            subject=cm.subject,
            from_addr=cm.sender.header(),
            to_addrs=_addr_list(cm.to),
            cc_addrs=_addr_list(cm.cc),
            date=cm.date,
            preview=cm.preview,
            is_read=cm.is_read,
            is_flagged=cm.is_flagged,
            has_attachments=cm.has_attachments,
            body_fetched=False,
            web_open_id=cm.open_id,
        )
        s.add(m)
        return m

    @staticmethod
    def _update(m: Message, cm: CollectedMessage) -> bool:
        changed = False
        values = {
            "is_read": cm.is_read,
            "is_flagged": cm.is_flagged,
            "has_attachments": cm.has_attachments or m.has_attachments,
            "subject": cm.subject or m.subject,
            "date": cm.date if cm.is_conversation else m.date,  # a thread's newest message
            "preview": cm.preview or m.preview,
            "web_open_id": cm.open_id or m.web_open_id,
        }
        if cm.sender.email or cm.sender.name:
            values["from_addr"] = cm.sender.header()
        if cm.to:
            values["to_addrs"] = _addr_list(cm.to)
        if cm.cc:
            values["cc_addrs"] = _addr_list(cm.cc)
        if cm.internet_message_id:
            values["message_id_header"] = cm.internet_message_id
        for k, v in values.items():
            if getattr(m, k) != v:
                setattr(m, k, v)
                changed = changed or k != "web_open_id"
        return changed

    def _store_body(self, s: Session, m: Message, cm: CollectedMessage, now: datetime) -> None:
        html = cm.body if cm.body_type == "html" else ""
        text = cm.body if cm.body_type == "text" else ""
        s.flush()
        s.merge(MessageBody(message_id=m.id, text=text or "", html=html or "", fetched_at=now))
        m.body_fetched = True
        self._index(s, m, (text or html_to_text(html or "")))

    @staticmethod
    def _index(s: Session, m: Message, body: str | None) -> None:
        if body is None:
            existing = s.get(MessageBody, m.id)
            body = (existing.text or html_to_text(existing.html)) if existing else m.preview
        fts.index_message(
            s,
            m.id,
            subject=m.subject,
            sender=m.from_addr,
            recipients=f"{m.to_addrs} {m.cc_addrs}".strip(),
            body=body,
        )

    @staticmethod
    def _move_tags(s: Session, from_id: int, to_id: int) -> None:
        s.flush()
        have = set(s.scalars(select(MessageTag.tag_id).where(MessageTag.message_id == to_id)))
        for mt in s.scalars(select(MessageTag).where(MessageTag.message_id == from_id)).all():
            if mt.tag_id not in have:
                s.add(MessageTag(message_id=to_id, tag_id=mt.tag_id, created_at=mt.created_at))

    @staticmethod
    def _drop(s: Session, msgs: list[Message]) -> None:
        ids = [m.id for m in msgs if m.id is not None]
        if ids:
            fts.delete_messages(s, ids)
            s.execute(delete(Message).where(Message.id.in_(ids)))
