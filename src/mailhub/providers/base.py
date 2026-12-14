"""Provider-neutral types and the MailProvider protocol. Services never import provider SDKs."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from mailhub.domain.search_query import ServerQuery


@dataclass(frozen=True)
class RemoteFolder:
    remote_id: str
    name: str
    role: str | None = None  # inbox, sent, drafts, trash, junk, archive


@dataclass(frozen=True)
class RemoteMessage:
    remote_id: str
    header_bytes: bytes
    flags: frozenset[str]
    internal_date: datetime | None = None
    size: int = 0


@dataclass
class ChangeSet:
    """One page of changes for a folder. Applying it and saving ``cursor`` is one transaction."""

    cursor: dict[str, Any]
    new: list[RemoteMessage] = field(default_factory=list)
    flags: dict[str, frozenset[str]] = field(default_factory=dict)
    # Set when ``flags`` covers every message the server still has in the synced range,
    # so local rows missing from it were deleted remotely.
    full_snapshot: bool = False
    # The folder's identity changed (e.g. IMAP UIDVALIDITY): remote ids are reassigned.
    reset: bool = False
    # More pages remain for this pass.
    more: bool = False
    # Remote ids of the current folder generation start with this (IMAP: "<UIDVALIDITY>:").
    # Rows of older generations are matched by Message-ID and then removed when a resync ends.
    generation: str | None = None
    # With full_snapshot: says whether a remote id lies in the range the snapshot covers.
    covers: Callable[[str], bool] | None = None
    # The initial pass over the sync window has finished.
    initial_done: bool = True
    # Remote ids deleted on the server (or no longer in this folder: a Gmail label removed,
    # a Graph message moved out). Used by change-log providers (Gmail history, Graph delta).
    deleted: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class MailOperation:
    kind: str  # move, flag, unflag, mark_read, mark_unread, delete
    folder: str
    remote_ids: tuple[str, ...]
    target: str | None = None


@dataclass(frozen=True)
class OutgoingMessage:
    raw: bytes
    from_addr: str
    recipients: tuple[str, ...]
    message_id: str


@dataclass(frozen=True)
class ChangeHint:
    folder: str | None = None


class MailProvider(Protocol):
    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def list_folders(self) -> list[RemoteFolder]: ...

    async def fetch_changes(
        self, folder: RemoteFolder, cursor: dict[str, Any] | None, since: datetime
    ) -> ChangeSet: ...

    async def fetch_body(self, folder: str, remote_id: str) -> bytes: ...

    async def apply(self, op: MailOperation) -> None: ...

    async def send(self, msg: OutgoingMessage) -> None: ...

    async def sent_contains(self, message_id: str) -> bool: ...

    def watch(self, folder: RemoteFolder) -> AsyncIterator[ChangeHint]: ...

    async def search(self, folder: str, query: ServerQuery) -> list[str]:
        """Server-side search in one folder (SRCH-3): remote ids of the newest
        ``query.limit`` matches, oldest first."""
        ...

    async def fetch_headers(self, folder: str, remote_ids: list[str]) -> list[RemoteMessage]:
        """Headers and flags of the given messages (ids of an older generation are skipped)."""
        ...
