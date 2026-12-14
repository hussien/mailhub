"""Attachment service (Sprint 4): the attachments list across accounts, and their bytes.

* ``find`` / ``get``: rows of the ``attachment`` table, always inside an ``AccountScope``.
  Inline images shown in a mail body are left out unless asked for.
* ``content``: the bytes, from the on-disk LRU cache (``storage/blobs.py``, size limit
  ``Settings.attachment_cache_mb``) or, on a miss, cut out of the raw message fetched again
  through the account's provider (``fetch_raw``).
* ``pending_count`` / ``prefetch``: messages that have attachments but no cached body yet are
  not listed; ``prefetch`` downloads their bodies (newest first) and stores them through
  ``store_body`` (``ReaderService.store_body``), which writes the attachment rows.

Outlook on the web copies list what the collector saw; their bytes stay with Outlook
(``remote_ref``), so ``content`` refuses them and the viewer offers "Open in Outlook".
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.attachments import PreviewKind, extension, preview_kind, safe_filename
from mailhub.domain.errors import (
    AuthExpired,
    MailhubError,
    NotFound,
    ProviderUnavailable,
    RateLimited,
    ValidationError,
)
from mailhub.domain.mime import attachment_bytes
from mailhub.domain.scope import AccountScope
from mailhub.domain.search_query import attachment_patterns
from mailhub.events import Event
from mailhub.storage.blobs import BlobCache
from mailhub.storage.models import (
    Account,
    AccountKind,
    AccountState,
    Attachment,
    Folder,
    Message,
    MessageBody,
)
from mailhub.sync.apply import PENDING_PREFIX

log = logging.getLogger(__name__)

FetchRaw = Callable[[int, str, str], Awaitable[bytes]]  # (account_id, folder, remote_id)
StoreBody = Callable[[int, bytes], None]  # (message_id, raw): ReaderService.store_body
DEFAULT_CACHE_BYTES = 500 * 1024 * 1024
PAGE = 100
Q = Select[Attachment, Message, Account]
INLINE_IMAGE_TYPES = frozenset({"image/png", "image/gif", "image/jpeg", "image/webp", "image/bmp"})


@dataclass(frozen=True)
class AttachmentFilter:
    """``type``: a name from ``domain.search_query.ATTACHMENT_TYPES`` (``pdf``, ``image``,
    ``document`` ...), an extension or a MIME type. ``sender``: part of the From address.
    ``name``: part of the file name."""

    type: str | None = None
    sender: str | None = None
    name: str | None = None
    include_inline: bool = False

    def __post_init__(self) -> None:
        if self.type and attachment_patterns(self.type) is None:
            raise ValidationError(f"unknown attachment type {self.type!r}")


@dataclass(frozen=True)
class AttachmentRow:
    id: int
    message_id: int
    account_id: int
    account_name: str
    account_color: str
    filename: str
    content_type: str
    size: int
    inline: bool
    from_addr: str
    subject: str
    date: datetime
    read_only: bool  # an Outlook on the web copy: bytes stay with Outlook

    @property
    def kind(self) -> PreviewKind:
        return preview_kind(self.filename, self.content_type, self.size)

    @property
    def extension(self) -> str:
        return extension(self.filename)


@dataclass(frozen=True)
class AttachmentContent:
    path: Path  # a complete file in the cache (never a partial one)
    size: int
    filename: str  # safe_filename(original)
    content_type: str
    # Bigger than the whole cache: not kept, the caller deletes it once served.
    temporary: bool = False

    def discard(self) -> None:
        if self.temporary:
            with contextlib.suppress(OSError):
                self.path.unlink()


WEB_COPY = "This file is with Outlook: open the message in Outlook to see it."


class AttachmentService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        clock: Clock,
        fetch_raw: FetchRaw | None = None,
        cache_dir: Path | None = None,
        *,
        cache_bytes: int = DEFAULT_CACHE_BYTES,
        store_body: StoreBody | None = None,
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._fetch_raw = fetch_raw
        self._store_body = store_body
        self.cache = BlobCache(cache_dir, cache_bytes) if cache_dir is not None else None

    # -- listing ----------------------------------------------------------------------------

    @staticmethod
    def _query(scope: AccountScope) -> Q:
        return (
            select(Attachment, Message, Account)
            .join(Message, Message.id == Attachment.message_id)
            .join(Account, Account.id == Attachment.account_id)
            .where(scope.apply(Attachment.account_id))
        )

    @staticmethod
    def _filtered(q: Q, f: AttachmentFilter) -> Q:
        if not f.include_inline:
            # Inline images shown in a body are not "attachments" to the user.
            q = q.where(
                or_(
                    Attachment.inline.is_(False),
                    Attachment.content_id.is_(None),
                    Attachment.content_type.not_in(INLINE_IMAGE_TYPES),
                )
            )
        if f.type:
            patterns = attachment_patterns(f.type)
            assert patterns is not None
            prefixes, exts = patterns
            conds = [func.lower(Attachment.content_type).startswith(p) for p in prefixes]
            conds += [func.lower(Attachment.filename).endswith(f".{e}") for e in exts]
            q = q.where(or_(*conds))
        if f.sender:
            q = q.where(func.lower(Message.from_addr).contains(f.sender.strip().lower()))
        if f.name:
            q = q.where(func.lower(Attachment.filename).contains(f.name.strip().lower()))
        return q

    @staticmethod
    def _row(a: Attachment, m: Message, acc: Account) -> AttachmentRow:
        return AttachmentRow(
            id=a.id,
            message_id=m.id,
            account_id=acc.id,
            account_name=acc.display_name or acc.email,
            account_color=acc.color,
            filename=a.filename,
            content_type=a.content_type,
            size=a.size,
            inline=a.inline,
            from_addr=m.from_addr,
            subject=m.subject,
            date=m.date,
            read_only=acc.kind is AccountKind.WEB,
        )

    def find(
        self,
        scope: AccountScope,
        f: AttachmentFilter | None = None,
        *,
        limit: int = PAGE,
        offset: int = 0,
    ) -> list[AttachmentRow]:
        """Attachments in ``scope``, newest message first."""
        q = self._filtered(self._query(scope), f or AttachmentFilter())
        q = q.order_by(Message.date.desc(), Attachment.id).limit(max(1, min(limit, 500)))
        with self._sessions() as s:
            return [self._row(a, m, acc) for a, m, acc in s.execute(q.offset(max(0, offset)))]

    def for_message(self, message_id: int, scope: AccountScope) -> list[AttachmentRow]:
        q = self._query(scope).where(Attachment.message_id == message_id)
        with self._sessions() as s:
            rows = s.execute(q.order_by(Attachment.part_index)).all()
            return [self._row(a, m, acc) for a, m, acc in rows]

    def get(self, attachment_id: int, scope: AccountScope) -> AttachmentRow:
        with self._sessions() as s:
            found = s.execute(self._query(scope).where(Attachment.id == attachment_id)).first()
            if found is None:
                raise NotFound("attachment not found")
            a, m, acc = found
            return self._row(a, m, acc)

    # -- content ----------------------------------------------------------------------------

    @staticmethod
    def _cache_key(a: Attachment, m: Message, folder: Folder) -> str:
        """Identifies the bytes, not just the row: ids can be reused after a delete, so the key
        also holds the message's remote identity and the part's name and size."""
        parts = (a.account_id, folder.remote_id, m.remote_id, m.message_id_header)
        return "att|" + "|".join(map(str, (*parts, a.part_index, a.filename, a.size)))

    async def content(self, attachment_id: int, scope: AccountScope) -> AttachmentContent:
        """The attachment's bytes as a complete file on disk.

        A cache hit marks the entry most recently used; a miss fetches the raw message again,
        cuts the part out, writes it to a temporary file and renames it into the cache, which
        then evicts least recently used entries until it is under its limit. A file bigger than
        the whole cache comes back with ``temporary=True``: serve it once, then delete it.
        """
        with self._sessions() as s:
            found = s.execute(self._query(scope).where(Attachment.id == attachment_id)).first()
            if found is None:
                raise NotFound("attachment not found")
            a, m, acc = found
            if acc.kind is AccountKind.WEB or a.remote_ref:
                raise ValidationError(WEB_COPY)
            folder = s.get(Folder, m.folder_id)
            assert folder is not None
            target = (m.account_id, folder.remote_id, m.remote_id)
            key = self._cache_key(a, m, folder)
            index, name, ctype = a.part_index, a.filename, a.content_type
        if self.cache is None:
            raise NotFound("attachment content is not available")
        fetch_raw = self._fetch_raw

        async def fetch() -> bytes:
            if fetch_raw is None:
                raise NotFound("attachment content is not available")
            if target[2].startswith(PENDING_PREFIX):
                raise ProviderUnavailable("This message is being moved. Try again in a moment.")
            data = attachment_bytes(await fetch_raw(*target), index)
            if data is None:
                raise NotFound("attachment no longer in this message")
            return data

        blob = await self.cache.open(key, fetch)
        return AttachmentContent(
            blob.path, blob.size, safe_filename(name), ctype, temporary=blob.temporary
        )

    # -- prefetch ---------------------------------------------------------------------------

    @staticmethod
    def _pending_query(scope: AccountScope) -> Select[int, int, str, str]:
        """Messages in scope that have attachments but no cached body, so their attachments
        are not listed yet. Outlook on the web copies are left out (nothing to download)."""
        return (
            select(Message.id, Message.account_id, Folder.remote_id, Message.remote_id)
            .join(Folder, Folder.id == Message.folder_id)
            .join(Account, Account.id == Message.account_id)
            .outerjoin(MessageBody, MessageBody.message_id == Message.id)
            .where(
                scope.apply(Message.account_id),
                Message.has_attachments.is_(True),
                MessageBody.message_id.is_(None),
                Account.kind != AccountKind.WEB,
                Account.state != AccountState.PAUSED,
                Folder.gone.is_(False),
                Message.remote_id.not_like(f"{PENDING_PREFIX}%"),
            )
        )

    def pending_count(self, scope: AccountScope) -> int:
        q = self._pending_query(scope).subquery()
        with self._sessions() as s:
            return int(s.scalar(select(func.count()).select_from(q)) or 0)

    async def prefetch(self, scope: AccountScope, limit: int = 50) -> int:
        """Download the bodies of up to ``limit`` pending messages, newest first, and store
        them like the reader does (so their attachment rows appear). An account that is
        offline or needs to sign in again is skipped for the rest of the run. Returns how many
        bodies were stored."""
        if self._fetch_raw is None or self._store_body is None or limit <= 0:
            return 0
        q = self._pending_query(scope).order_by(Message.date.desc(), Message.id.desc())
        with self._sessions() as s:
            todo = [(r[0], r[1], r[2], r[3]) for r in s.execute(q.limit(min(limit, 500)))]
        done = 0
        skip: set[int] = set()
        for message_id, account_id, folder, remote_id in todo:
            if account_id in skip:
                continue
            try:
                raw = await self._fetch_raw(account_id, folder, remote_id)
            except NotFound:
                continue  # gone from the server; the next sync removes it
            except (AuthExpired, ProviderUnavailable, RateLimited) as exc:
                log.info("prefetch: account %s skipped: %s", account_id, exc)
                skip.add(account_id)
                continue
            except MailhubError as exc:
                log.warning("prefetch: message %s not downloaded: %s", message_id, exc)
                continue
            self._store_body(message_id, raw)
            done += 1
        return done


class AutoPrefetch:
    """Fills the attachments list by itself: after an account's sync pass (bus events
    ``sync.status`` idle / ``mail.changed`` without message ids) it prefetches the newest
    ``limit`` pending bodies of that account, at most once per ``every`` per account and one
    run at a time. Started by the app's lifespan only when sync runs."""

    def __init__(
        self,
        service: AttachmentService,
        clock: Clock,
        *,
        limit: int = 50,
        every: timedelta = timedelta(minutes=10),
    ) -> None:
        self._service = service
        self._clock = clock
        self._limit = limit
        self._every = every
        self._last: dict[int, datetime] = {}
        self._queue: list[int] = []
        self._task: asyncio.Task[None] | None = None

    def on_event(self, event: Event) -> None:
        if event.kind == "sync.status" and event.data.get("state") != "idle":
            return
        if event.kind == "mail.changed" and event.data.get("message_ids"):
            return  # a local change, not a sync pass
        if event.kind not in ("sync.status", "mail.changed"):
            return
        account_id = event.data.get("account_id")
        if not isinstance(account_id, int):
            return
        now = self._clock.now()
        last = self._last.get(account_id)
        if (last is not None and now - last < self._every) or account_id in self._queue:
            return
        self._last[account_id] = now
        self._queue.append(account_id)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # published outside the event loop: the next event starts the run
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._run())

    async def _run(self) -> None:
        while self._queue:
            account_id = self._queue.pop(0)
            try:
                n = await self._service.prefetch(AccountScope.of(account_id), self._limit)
                if n:
                    log.info("prefetched %s bodies with attachments (account %s)", n, account_id)
            except Exception:  # never let a background run take the app down
                log.exception("attachment prefetch failed for account %s", account_id)

    async def stop(self) -> None:
        self._queue.clear()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
