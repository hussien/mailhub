"""Attachment service (Sprint 4): the attachments list across accounts, and their bytes.

* ``find`` / ``get``: rows of the ``attachment`` table, always inside an ``AccountScope``.
  Inline images shown in a mail body are left out unless asked for.
* ``content``: the bytes, from the on-disk cache (``storage/blobs.py``) or, on a miss, cut
  out of the raw message fetched again through the account's provider (``fetch_raw``).

Outlook on the web copies list what the collector saw; their bytes stay with Outlook
(``remote_ref``), so ``content`` refuses them and the viewer offers "Open in Outlook".
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.attachments import PreviewKind, extension, preview_kind, safe_filename
from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.mime import attachment_bytes
from mailhub.domain.scope import AccountScope
from mailhub.domain.search_query import attachment_patterns
from mailhub.storage.models import Account, AccountKind, Attachment, Folder, Message

FetchRaw = Callable[[int, str, str], Awaitable[bytes]]  # (account_id, folder, remote_id)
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


WEB_COPY = "This file is with Outlook: open the message in Outlook to see it."


class AttachmentService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        clock: Clock,
        fetch_raw: FetchRaw | None = None,
        cache_dir: Path | None = None,
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._fetch_raw = fetch_raw
        self._cache_dir = cache_dir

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
    # Minimal base version (no size limit yet): group A replaces the internals with the LRU
    # blob cache, keeping this signature.

    async def content(self, attachment_id: int, scope: AccountScope) -> AttachmentContent:
        with self._sessions() as s:
            found = s.execute(self._query(scope).where(Attachment.id == attachment_id)).first()
            if found is None:
                raise NotFound("attachment not found")
            a, m, acc = found
            if acc.kind is AccountKind.WEB:
                raise ValidationError(WEB_COPY)
            folder = s.get(Folder, m.folder_id)
            assert folder is not None
            target = (m.account_id, folder.remote_id, m.remote_id)
            index, name, ctype = a.part_index, a.filename, a.content_type
        if self._fetch_raw is None or self._cache_dir is None:
            raise NotFound("attachment content is not available")
        path = self._cache_dir / f"{attachment_id}.bin"
        if not path.exists():
            data = attachment_bytes(await self._fetch_raw(*target), index)
            if data is None:
                raise NotFound("attachment no longer in this message")
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".part")
            tmp.write_bytes(data)
            tmp.replace(path)
        return AttachmentContent(path, path.stat().st_size, safe_filename(name), ctype)
