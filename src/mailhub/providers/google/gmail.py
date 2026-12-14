"""Gmail API mail adapter (``MailProvider``) over ``providers/http.ApiClient``.

Folders are Gmail labels:

* system labels INBOX (role inbox), SENT (sent), DRAFT (drafts), TRASH (trash), SPAM (junk);
* user labels, by their full name ("Work/Grants"), role None;
* UNREAD, STARRED, IMPORTANT, CHAT and CATEGORY_* are not folders (UNREAD and STARRED are the
  \\Seen and \\Flagged flags);
* one virtual folder, remote id ``ARCHIVE`` (role archive): mail that is in none of INBOX,
  SENT, DRAFT, TRASH, SPAM (what Gmail's Archive button leaves behind). Gmail has no archive
  label, but MailActions archives by moving to the folder with role "archive": moving there
  removes the source label (INBOX), moving out of it adds the target label. Like Gmail's All
  Mail, it also shows archived mail that has user labels, so such a message is stored once
  per folder it shows in (as with Gmail over IMAP).

A message is in a label folder while it has that label and is not in Trash or Spam (Gmail
hides trashed and spam mail from every other label). Remote ids are Gmail message ids, the
same in every folder and stable for the life of the message.

Sync. The initial pass of a folder lists its messages in the sync window
(``messages.list`` with ``labelIds`` and ``q=after:<epoch>``) page by page and reads headers
with ``messages.get?format=metadata``; the mailbox historyId taken before the first page is
where the incremental sync starts. Later passes read ``history.list`` from the saved historyId
(all labels: a label filter would hide the record that takes a message out of the folder) and
turn it into new messages, flag changes and removals for this folder; unchanged messages are
never fetched again. When Gmail no longer has that history (HTTP 404, T-SYNC-07) the folder is
listed again as one full snapshot: rows are kept by remote id, so tags and links survive.

Actions: flags and moves are label changes (``messages.batchModify``); moving to Trash uses
``messages.trash`` and out of it ``messages.untrash``. "delete" of mail outside Trash moves it to
Trash; in Trash it asks Gmail to delete it for good, which needs the full-access scope
``https://mail.google.com/``. MailHub asks only for ``gmail.modify``, so Gmail refuses
(``Rejected``) and empties Trash itself after 30 days. Sent mail is filed in SENT by Gmail.

There is no push without Cloud Pub/Sub: ``watch`` polls the mailbox historyId (a cheap
``users.getProfile``) every minute and hints a sync when it moved.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from datetime import UTC, date, datetime
from email.utils import getaddresses
from typing import Any

import httpx

from mailhub.domain.errors import NotFound, Rejected, ValidationError
from mailhub.domain.google import GMAIL_API
from mailhub.domain.oauth import BearerTokens
from mailhub.domain.search_query import ServerQuery
from mailhub.providers.base import (
    ChangeHint,
    ChangeSet,
    MailOperation,
    OutgoingMessage,
    RemoteFolder,
    RemoteMessage,
)
from mailhub.providers.http import ApiClient

log = logging.getLogger(__name__)

ARCHIVE = "ARCHIVE"
INBOX, SENT, DRAFT, TRASH, SPAM = "INBOX", "SENT", "DRAFT", "TRASH", "SPAM"
UNREAD, STARRED = "UNREAD", "STARRED"
SYSTEM_FOLDERS: dict[str, tuple[str, str]] = {
    INBOX: ("Inbox", "inbox"),
    SENT: ("Sent", "sent"),
    DRAFT: ("Drafts", "drafts"),
    TRASH: ("Trash", "trash"),
    SPAM: ("Spam", "junk"),
}
ARCHIVE_NAME = "Archive"
# Labels that take a message out of the Archive folder.
NOT_ARCHIVED = frozenset({INBOX, SENT, DRAFT, TRASH, SPAM, "CHAT"})
HIDDEN = frozenset({TRASH, SPAM})  # hide a message from every other label
ARCHIVE_QUERY = "-in:inbox -in:sent -in:drafts -in:chats"
PENDING_PREFIX = "pending:"
DEFAULT_PAGE_SIZE = 500
MAX_PAGE = 500  # Gmail's maxResults limit
BATCH_MODIFY_MAX = 1000
WATCH_INTERVAL = 60.0
Sleeper = Callable[[float], Awaitable[None]]


# -- pure helpers ----------------------------------------------------------------------------


def folder_for_label(label: dict[str, Any]) -> RemoteFolder | None:
    """The folder of one Gmail label, or None for labels that are not folders."""
    lid = str(label.get("id") or "")
    if lid in SYSTEM_FOLDERS:
        name, role = SYSTEM_FOLDERS[lid]
        return RemoteFolder(lid, name, role)
    if str(label.get("type") or "").lower() == "user" and lid:
        return RemoteFolder(lid, str(label.get("name") or lid), None)
    return None  # UNREAD, STARRED, IMPORTANT, CHAT, CATEGORY_*, other system labels


def flags_of(labels: Iterable[str]) -> frozenset[str]:
    ls = set(labels)
    out = set()
    if UNREAD not in ls:
        out.add("\\Seen")
    if STARRED in ls:
        out.add("\\Flagged")
    return frozenset(out)


def in_folder(folder: str, labels: Iterable[str]) -> bool:
    """Whether a message with these labels shows in this folder."""
    ls = set(labels)
    if folder == ARCHIVE:
        return not (ls & NOT_ARCHIVED)
    if folder in HIDDEN:
        return folder in ls
    return folder in ls and not (ls & HIDDEN)


def _relevant(folder: str) -> frozenset[str]:
    """Labels whose change can move a message into or out of ``folder``."""
    if folder == ARCHIVE:
        return NOT_ARCHIVED
    return frozenset({folder}) | HIDDEN


_FOLD = re.compile(r"\r?\n(?=[ \t])")


def rebuild_headers(headers: Iterable[dict[str, Any]], labels: Iterable[str] = ()) -> bytes:
    """Header bytes from ``payload.headers`` of a ``format=metadata`` message (all headers
    kept, Content-Type included, so ``multipart/mixed`` still marks attachments). The message's
    Gmail categories go in an ``X-Gmail-Labels`` line (as in Google Takeout), so the inbox tabs
    see Gmail's Promotions category."""
    lines = []
    for h in headers:
        name = str(h.get("name") or "").strip()
        if not name or ":" in name:
            continue
        value = _FOLD.sub("", str(h.get("value") or ""))
        value = value.replace("\r", " ").replace("\n", " ")
        lines.append(f"{name}: {value}")
    categories = [str(x) for x in labels if str(x).startswith("CATEGORY_")]
    if categories:
        lines.append(f"X-Gmail-Labels: {', '.join(categories)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8", "replace")


def _q_value(value: str) -> str:
    v = " ".join(value.replace('"', " ").split())
    return f'"{v}"' if v else ""


def _q_date(d: date) -> str:
    return f"{d.year:04d}/{d.month:02d}/{d.day:02d}"


def gmail_query(query: ServerQuery) -> str:
    """Gmail search syntax for a provider-neutral server search."""
    parts: list[str] = []
    for v in query.text:
        q = _q_value(v)
        if q:
            parts.append(q)
    for op, values in (("subject", query.subject), ("from", query.from_), ("to", query.to)):
        for v in values:
            q = _q_value(v)
            if q:
                parts.append(f"{op}:{q}")
    if query.since is not None:
        parts.append(f"after:{_q_date(query.since)}")
    if query.before is not None:
        parts.append(f"before:{_q_date(query.before)}")
    if query.unread:
        parts.append("is:unread")
    if query.flagged:
        parts.append("is:starred")
    return " ".join(parts)


def b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value.encode("ascii") + b"=" * (-len(value) % 4))


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def with_bcc(raw: bytes, recipients: Iterable[str]) -> bytes:
    """Gmail sends to the To, Cc and Bcc headers. MailHub drops Bcc from the raw message (SMTP
    gets envelope recipients), so recipients missing from the headers go back in as Bcc; Gmail
    removes that header from what the other recipients receive."""
    head, sep, _ = raw.partition(b"\r\n\r\n")
    if not sep:
        head, sep, _ = raw.partition(b"\n\n")
    text = head.decode("utf-8", "replace")
    listed = {a.lower() for _, a in getaddresses(_header_values(text, ("to", "cc", "bcc")))}
    missing = [r for r in recipients if r.lower() not in listed]
    if not missing:
        return raw
    return f"Bcc: {', '.join(missing)}\r\n".encode() + raw


def _header_values(head: str, names: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for line in _FOLD.sub("", head).splitlines():
        name, colon, value = line.partition(":")
        if colon and name.strip().lower() in names:
            out.append(value.strip())
    return out


def _epoch(when: datetime) -> int:
    return int(when.astimezone(UTC).timestamp())


# -- the adapter -----------------------------------------------------------------------------


class GmailProvider:
    def __init__(
        self,
        tokens: BearerTokens,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str = GMAIL_API,
        page_size: int = DEFAULT_PAGE_SIZE,
        concurrency: int = 8,
        watch_interval: float = WATCH_INTERVAL,
        sleeper: Sleeper = asyncio.sleep,
    ) -> None:
        self.api = ApiClient(base_url, tokens, transport=transport, name="Gmail")
        self.page_size = max(1, min(MAX_PAGE, page_size))
        self._concurrency = max(1, concurrency)
        self._watch_interval = watch_interval
        self._sleep = sleeper

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        await self.api.close()

    async def profile(self) -> dict[str, Any]:
        data = await self.api.get_json("profile")
        return data if isinstance(data, dict) else {}

    async def _history_id(self) -> str:
        return str((await self.profile()).get("historyId") or "")

    # -- folders -----------------------------------------------------------------------------

    async def list_folders(self) -> list[RemoteFolder]:
        data = await self.api.get_json("labels")
        out: list[RemoteFolder] = []
        for label in data.get("labels") or []:
            f = folder_for_label(label)
            if f is not None:
                out.append(f)
        out.sort(key=lambda f: (f.role is None, f.role or "", f.name.lower()))
        out.append(RemoteFolder(ARCHIVE, ARCHIVE_NAME, "archive"))
        return out

    # -- reading -----------------------------------------------------------------------------

    def _list_params(
        self, folder: str, q: str, page_token: str | None, size: int
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"maxResults": size}
        if folder == ARCHIVE:
            q = f"{ARCHIVE_QUERY} {q}".strip()
        else:
            params["labelIds"] = folder
        if q:
            params["q"] = q
        if page_token:
            params["pageToken"] = page_token
        return params

    async def _list_page(
        self, folder: str, q: str, page_token: str | None, size: int | None = None
    ) -> tuple[list[str], str | None]:
        data = await self.api.get_json(
            "messages", self._list_params(folder, q, page_token, size or self.page_size)
        )
        ids = [str(m["id"]) for m in data.get("messages") or [] if m.get("id")]
        return ids, (str(data["nextPageToken"]) if data.get("nextPageToken") else None)

    async def _metadata(self, remote_id: str) -> RemoteMessage | None:
        try:
            m = await self.api.get_json(f"messages/{remote_id}", {"format": "metadata"})
        except NotFound:  # deleted meanwhile
            return None
        return self._remote_message(m)

    @staticmethod
    def _remote_message(m: dict[str, Any]) -> RemoteMessage:
        internal = None
        with contextlib.suppress(TypeError, ValueError, OverflowError):
            internal = datetime.fromtimestamp(int(m["internalDate"]) / 1000, UTC)
        return RemoteMessage(
            remote_id=str(m["id"]),
            header_bytes=rebuild_headers(
                (m.get("payload") or {}).get("headers") or [], m.get("labelIds") or []
            ),
            flags=flags_of(m.get("labelIds") or []),
            internal_date=internal,
            size=int(m.get("sizeEstimate") or 0),
        )

    async def _metadata_many(self, remote_ids: list[str]) -> list[RemoteMessage]:
        """Headers of several messages, a few requests at a time, in the given order."""
        sem = asyncio.Semaphore(self._concurrency)
        results: dict[str, RemoteMessage | None] = {}

        async def one(rid: str) -> None:
            async with sem:
                results[rid] = await self._metadata(rid)

        async with asyncio.TaskGroup() as tg:
            for rid in dict.fromkeys(remote_ids):
                tg.create_task(one(rid))
        return [m for rid in dict.fromkeys(remote_ids) if (m := results.get(rid)) is not None]

    async def fetch_changes(
        self, folder: RemoteFolder, cursor: dict[str, Any] | None, since: datetime
    ) -> ChangeSet:
        fid = folder.remote_id
        if cursor is None or not cursor.get("history_id"):
            cur: dict[str, Any] = {
                "history_id": await self._history_id(),
                "page_token": None,
                "initial_done": False,
            }
        else:
            cur = dict(cursor)
        if not cur.get("initial_done"):
            ids, token = await self._list_page(fid, f"after:{_epoch(since)}", cur.get("page_token"))
            new = await self._metadata_many(ids)
            cur["page_token"] = token
            cur["initial_done"] = token is None
            return ChangeSet(
                cursor=cur, new=new, more=token is not None, initial_done=token is None
            )
        try:
            return await self._incremental(fid, cur)
        except NotFound:
            log.info("Gmail history of folder %s expired: resyncing it", fid)
            return await self._resync(fid, since)

    async def _incremental(self, fid: str, cur: dict[str, Any]) -> ChangeSet:
        start = str(cur["history_id"])
        records: list[dict[str, Any]] = []
        token: str | None = None
        latest = start
        while True:
            params: dict[str, Any] = {"startHistoryId": start, "maxResults": MAX_PAGE}
            if token:
                params["pageToken"] = token
            data = await self.api.get_json("history", params)
            records.extend(data.get("history") or [])
            latest = str(data.get("historyId") or latest)
            token = str(data["nextPageToken"]) if data.get("nextPageToken") else None
            if token is None:
                break
        relevant = _relevant(fid)
        labels: dict[str, list[str]] = {}
        entered: set[str] = set()
        removed: set[str] = set()
        for rec in records:
            for item in rec.get("messagesAdded") or []:
                m = item.get("message") or {}
                rid = str(m.get("id") or "")
                if rid:
                    labels[rid] = list(m.get("labelIds") or [])
                    entered.add(rid)
                    removed.discard(rid)
            for key in ("labelsAdded", "labelsRemoved"):
                for item in rec.get(key) or []:
                    m = item.get("message") or {}
                    rid = str(m.get("id") or "")
                    if not rid:
                        continue
                    labels[rid] = list(m.get("labelIds") or [])
                    if set(item.get("labelIds") or []) & relevant:
                        entered.add(rid)
            for item in rec.get("messagesDeleted") or []:
                rid = str((item.get("message") or {}).get("id") or "")
                if rid:
                    removed.add(rid)
                    labels.pop(rid, None)
                    entered.discard(rid)
        new_ids: list[str] = []
        flags: dict[str, frozenset[str]] = {}
        deleted: list[str] = sorted(removed)
        for rid, ls in labels.items():
            if not in_folder(fid, ls):
                deleted.append(rid)
            elif rid in entered:
                new_ids.append(rid)
            else:
                flags[rid] = flags_of(ls)
        new = await self._metadata_many(new_ids)
        # A message deleted before we fetched it is simply gone.
        fetched = {m.remote_id for m in new}
        deleted.extend(r for r in new_ids if r not in fetched)
        cur = {**cur, "history_id": latest}
        return ChangeSet(cursor=cur, new=new, flags=flags, deleted=deleted)

    async def _resync(self, fid: str, since: datetime) -> ChangeSet:
        """The whole folder (sync window) as one snapshot, from a fresh historyId."""
        history_id = await self._history_id()
        ids: list[str] = []
        token: str | None = None
        while True:
            page, token = await self._list_page(fid, f"after:{_epoch(since)}", token, MAX_PAGE)
            ids.extend(page)
            if token is None:
                break
        new = await self._metadata_many(ids)
        return ChangeSet(
            cursor={"history_id": history_id, "page_token": None, "initial_done": True},
            new=new,
            full_snapshot=True,
            covers=lambda rid: not rid.startswith(PENDING_PREFIX),
        )

    async def fetch_body(self, folder: str, remote_id: str) -> bytes:
        m = await self.api.get_json(f"messages/{remote_id}", {"format": "raw"})
        raw = m.get("raw")
        if not raw:
            raise NotFound(f"message {remote_id} has no content")
        return b64url_decode(str(raw))

    async def fetch_headers(self, folder: str, remote_ids: list[str]) -> list[RemoteMessage]:
        ids = [r for r in remote_ids if r and not r.startswith(PENDING_PREFIX)]
        return await self._metadata_many(ids)

    async def search(self, folder: str, query: ServerQuery) -> list[str]:
        q = gmail_query(query)
        if not q or query.limit <= 0:
            return []
        hits: list[str] = []
        token: str | None = None
        while len(hits) < query.limit:
            size = min(MAX_PAGE, query.limit - len(hits))
            page, token = await self._list_page(folder, q, token, size)
            hits.extend(page)
            if token is None:
                break
        return list(reversed(hits[: query.limit]))  # Gmail lists newest first

    # -- changes -----------------------------------------------------------------------------

    async def _modify(self, ids: list[str], add: list[str], remove: list[str]) -> None:
        if not ids or not (add or remove):
            return
        for i in range(0, len(ids), BATCH_MODIFY_MAX):
            body: dict[str, Any] = {"ids": ids[i : i + BATCH_MODIFY_MAX]}
            if add:
                body["addLabelIds"] = add
            if remove:
                body["removeLabelIds"] = remove
            await self.api.post_json("messages/batchModify", body)

    async def _each(self, ids: list[str], action: str) -> None:
        for rid in ids:
            await self.api.post_json(f"messages/{rid}/{action}")

    async def apply(self, op: MailOperation) -> None:
        ids = [r for r in op.remote_ids if not r.startswith(PENDING_PREFIX)]
        if not ids:
            return
        if op.kind == "mark_read":
            await self._modify(ids, [], [UNREAD])
        elif op.kind == "mark_unread":
            await self._modify(ids, [UNREAD], [])
        elif op.kind == "flag":
            await self._modify(ids, [STARRED], [])
        elif op.kind == "unflag":
            await self._modify(ids, [], [STARRED])
        elif op.kind == "move":
            if not op.target:
                raise ValidationError("move needs a target folder")
            await self._move(ids, op.folder, op.target)
        elif op.kind == "delete":
            if op.folder == TRASH:
                await self._delete_for_good(ids)
            else:
                await self._each(ids, "trash")
        else:
            raise ValidationError(f"unknown operation {op.kind!r}")

    async def _move(self, ids: list[str], source: str, target: str) -> None:
        if source == target:
            return
        if target == TRASH:
            await self._each(ids, "trash")
            return
        add: list[str] = []
        remove: list[str] = []
        if source == TRASH:
            await self._each(ids, "untrash")
        elif source in (SENT, DRAFT, ARCHIVE):
            pass  # SENT and DRAFT cannot be removed; Archive is no label
        else:
            remove.append(source)  # INBOX, SPAM or a user label
        if target == ARCHIVE:
            if INBOX not in remove:
                remove.append(INBOX)
        elif target in (SENT, DRAFT):
            raise Rejected("Gmail cannot move mail into Sent or Drafts")
        else:
            add.append(target)
            if target == SPAM and INBOX not in remove:
                remove.append(INBOX)
        remove = [r for r in remove if r not in add]
        await self._modify(ids, add, remove)

    async def _delete_for_good(self, ids: list[str]) -> None:
        try:
            for rid in ids:
                await self.api.delete(f"messages/{rid}")
        except Rejected as exc:
            raise Rejected(
                "Gmail lets MailHub move mail to Trash but not delete it for good; Gmail "
                "empties Trash after 30 days (or empty it in Gmail)."
            ) from exc
        except NotFound:
            return

    async def send(self, msg: OutgoingMessage) -> None:
        raw = with_bcc(msg.raw, msg.recipients)
        await self.api.post_json("messages/send", {"raw": b64url_encode(raw)})

    async def sent_contains(self, message_id: str) -> bool:
        mid = message_id.strip().strip("<>")
        if not mid:
            return False
        ids, _ = await self._list_page(SENT, f"rfc822msgid:{mid}", None, 1)
        return bool(ids)

    # -- watch -------------------------------------------------------------------------------

    async def watch(self, folder: RemoteFolder) -> AsyncIterator[ChangeHint]:
        """Poll the mailbox historyId; a change anywhere hints a sync. Cancel to stop."""
        last = await self._history_id()
        while True:
            await self._sleep(self._watch_interval)
            current = await self._history_id()
            if current != last:
                last = current
                yield ChangeHint(folder.remote_id)
