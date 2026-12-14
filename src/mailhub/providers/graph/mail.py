"""Microsoft Graph mail adapter (Sprint 5): the ``MailProvider`` contract over the Graph REST API
(``https://graph.microsoft.com/v1.0/me/``) through the shared ``ApiClient``.

Folders
    ``mailFolders`` with their ``childFolders``; the remote id is the folder id and names are
    nested with "/" (``Inbox/Projects``). Roles come from Graph's well-known folder names
    (``inbox``, ``sentitems``, ``deleteditems``, ``drafts``, ``junkemail``, ``archive``),
    resolved to ids once per provider.

Sync (``fetch_changes``)
    One ``mailFolders/{id}/messages/delta`` page per ChangeSet. The first request carries
    ``$select`` (only what the header synthesis needs) and ``$filter=receivedDateTime ge <since>``
    (the only filter delta supports for messages); the page size is set with
    ``Prefer: odata.maxpagesize``. The cursor is the ``@odata.nextLink`` (``more=True``) or the
    ``@odata.deltaLink`` of the finished round. ``@removed`` entries become ``ChangeSet.deleted``.
    Items carry their properties, so no message is ever fetched again: a known remote id only
    updates its flags (``apply_changeset``), a new one becomes a row with header bytes
    synthesized from the JSON (``synthesize_headers``).

    A 410 Gone (the delta token expired) restarts the folder from scratch. Rows are kept by
    remote id (Graph message ids do not change unless a message moves), so tags and links stay;
    when the new round ends, one id listing of the whole folder is sent as a full snapshot so
    rows deleted meanwhile go away.

Threading
    Delta does not return ``In-Reply-To`` or ``References`` (only ``internetMessageHeaders`` on a
    single-message GET, one request per message, which the initial sync of a large folder cannot
    afford). Synced Graph rows therefore thread by Message-ID links that other messages carry
    (our own replies have both headers) and by the subject fallback of ``MailService``; the
    downloaded body (``$value``) has the full headers for the reader.

Moves
    ``POST /messages/{id}/move`` gives the message a new id. The local row was already moved
    with a ``pending:`` remote id (``MailActions``); the next delta of the target folder brings
    the message under its new id and ``apply_changeset`` takes the pending row over by
    Message-ID, so the row (and its tags) survives; the source folder's ``@removed`` entry for
    the old id matches no row any more.

Watching
    Graph change notifications need a public HTTPS endpoint, which a local app does not have.
    ``watch`` polls cheaply instead: once a minute it reads the folder's counts and its most
    recently changed message and yields a hint when they differ.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from datetime import UTC, date, datetime
from email.header import Header
from email.utils import format_datetime, formataddr
from typing import Any

from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.search_query import ServerQuery
from mailhub.providers.base import (
    ChangeHint,
    ChangeSet,
    MailOperation,
    OutgoingMessage,
    RemoteFolder,
    RemoteMessage,
)
from mailhub.providers.http import ApiClient, Gone

GRAPH_BASE = "https://graph.microsoft.com/v1.0/me/"
PAGE_SIZE = 200
LIST_PAGE = 500  # id listing after a resync
SEARCH_PAGE = 100
SEARCH_MAX_PAGES = 10
POLL_INTERVAL = 60.0
# Well-known folder name -> role.
WELL_KNOWN = {
    "inbox": "inbox",
    "sentitems": "sent",
    "deleteditems": "trash",
    "drafts": "drafts",
    "junkemail": "junk",
    "archive": "archive",
}
SELECT = (
    "id,internetMessageId,subject,from,sender,toRecipients,ccRecipients,receivedDateTime,"
    "sentDateTime,isRead,flag,hasAttachments,conversationId,parentFolderId"
)
FLAG_SELECT = "id,isRead,flag"
Sleeper = Callable[[float], Awaitable[None]]
# Local rows moved by MailActions wait under "pending:<row>:<old id>" (sync.apply.PENDING_PREFIX)
# until the server copy arrives; a resync snapshot must not count them as deleted.
PENDING_PREFIX = "pending:"


# -- pure helpers (unit tested) ---------------------------------------------------------------


def parse_time(value: Any) -> datetime | None:
    """A Graph timestamp (``2024-05-01T08:30:00Z``) as an aware UTC datetime."""
    if not isinstance(value, str) or not value:
        return None
    try:
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d.replace(tzinfo=UTC) if d.tzinfo is None else d.astimezone(UTC)


def graph_time(d: datetime) -> str:
    """UTC timestamp as Graph filters want it."""
    return d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def flags_of(item: dict[str, Any]) -> frozenset[str]:
    out = set()
    if item.get("isRead"):
        out.add("\\Seen")
    flag = item.get("flag")
    if isinstance(flag, dict) and str(flag.get("flagStatus", "")).lower() == "flagged":
        out.add("\\Flagged")
    return frozenset(out)


def _clean(value: Any) -> str:
    """Header-safe text: no CR, LF or other control characters (no header injection)."""
    text = "" if value is None else str(value)
    return " ".join("".join(ch if ch >= " " or ch == "\t" else " " for ch in text).split())


def _encode(text: str) -> str:
    return text if text.isascii() else Header(text, "utf-8").encode()


def _address(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return None
    ea = entry.get("emailAddress")
    if not isinstance(ea, dict):
        return None
    addr = _clean(ea.get("address"))
    name = _clean(ea.get("name"))
    if not addr:
        return _encode(name) if name else None
    if not name or name.lower() == addr.lower():
        return addr
    return formataddr((name, addr), charset="utf-8")


def _addresses(entries: Any) -> str:
    if not isinstance(entries, list):
        return ""
    return ", ".join(a for a in (_address(e) for e in entries) if a)


def stand_in_message_id(remote_id: str) -> str:
    """A stable Message-ID for an item without one (e.g. some drafts)."""
    digest = hashlib.sha256(remote_id.encode()).hexdigest()[:32]
    return f"<graph.{digest}@graph.mailhub>"


MEETING_TYPES = ("meetingRequest", "meetingCancelled")


def is_meeting_item(item: dict[str, Any]) -> bool:
    """A meeting invitation or cancellation (an ``eventMessage``), not an answer to one."""
    kind = item.get("meetingMessageType")
    if kind:
        return kind in MEETING_TYPES
    return str(item.get("@odata.type") or "").endswith(("eventMessageRequest", "eventMessage"))


def synthesize_headers(item: dict[str, Any]) -> bytes:
    """RFC 5322 header bytes for a delta item: what ``parse_message(headers_only=True)`` needs
    (From, To, Cc, Subject, Date, Message-ID), and ``Content-Type: multipart/mixed`` when the
    message has attachments so the row's attachment marker is right."""
    lines: list[str] = []
    sender = _address(item.get("from")) or _address(item.get("sender"))
    if sender:
        lines.append(f"From: {sender}")
    to = _addresses(item.get("toRecipients"))
    if to:
        lines.append(f"To: {to}")
    cc = _addresses(item.get("ccRecipients"))
    if cc:
        lines.append(f"Cc: {cc}")
    lines.append(f"Subject: {_encode(_clean(item.get('subject')))}")
    when = parse_time(item.get("sentDateTime")) or parse_time(item.get("receivedDateTime"))
    if when is not None:
        lines.append(f"Date: {format_datetime(when)}")
    mid = _clean(item.get("internetMessageId")) or stand_in_message_id(str(item.get("id", "")))
    lines.append(f"Message-ID: {mid}")
    lines.append("MIME-Version: 1.0")
    if is_meeting_item(item):  # the inbox tabs' Meetings tab reads Exchange's own marker
        lines.append("Content-Class: urn:content-classes:calendarmessage")
    if item.get("hasAttachments"):
        lines.append('Content-Type: multipart/mixed; boundary="graph-synthesized"')
    else:
        lines.append("Content-Type: text/plain; charset=utf-8")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")


def remote_message(item: dict[str, Any]) -> RemoteMessage:
    return RemoteMessage(
        remote_id=str(item["id"]),
        header_bytes=synthesize_headers(item),
        flags=flags_of(item),
        internal_date=parse_time(item.get("receivedDateTime")),
    )


def _kql_value(value: str) -> str:
    """One KQL value: quotes and backslashes dropped (they cannot be escaped reliably inside
    ``$search="..."``); a value with spaces is a quoted phrase."""
    v = " ".join(value.replace('"', " ").replace("\\", " ").split())
    return f'\\"{v}\\"' if " " in v else v


def build_kql(query: ServerQuery) -> str:
    """The ``$search`` expression for a ServerQuery (KQL; terms are ANDed). ``unread`` and
    ``flagged`` have no reliable KQL form for messages: they are checked on the results."""
    parts: list[str] = []
    for prop, values in (
        ("", query.text),
        ("subject", query.subject),
        ("from", query.from_),
        ("to", query.to),
    ):
        for raw in values:
            v = _kql_value(raw)
            if v and v != '\\"\\"':
                parts.append(f"{prop}:{v}" if prop else v)
    if query.since is not None:
        parts.append(f"received>={_day(query.since).isoformat()}")
    if query.before is not None:
        parts.append(f"received<{_day(query.before).isoformat()}")
    return " ".join(parts)


def _day(d: date) -> date:
    return d.date() if isinstance(d, datetime) else d


def matches_client_side(item: dict[str, Any], query: ServerQuery) -> bool:
    """What ``$search`` cannot express (unread, flagged) and a guard on the date range."""
    flags = flags_of(item)
    if query.unread and "\\Seen" in flags:
        return False
    if query.flagged and "\\Flagged" not in flags:
        return False
    received = parse_time(item.get("receivedDateTime"))
    if received is not None:
        if query.since is not None and received.date() < _day(query.since):
            return False
        if query.before is not None and received.date() >= _day(query.before):
            return False
    return True


def folder_paths(
    folders: Iterable[dict[str, Any]], parents: dict[str, str | None]
) -> dict[str, str]:
    """Folder id -> nested name ("Inbox/Projects") from id -> displayName and id -> parent id."""
    names = {str(f["id"]): str(f.get("displayName") or f["id"]) for f in folders}
    out: dict[str, str] = {}
    for fid in names:
        parts: list[str] = []
        cur: str | None = fid
        seen: set[str] = set()
        while cur is not None and cur in names and cur not in seen:
            seen.add(cur)
            parts.append(names[cur])
            cur = parents.get(cur)
        out[fid] = "/".join(reversed(parts))
    return out


def roles_by_id(well_known: dict[str, str]) -> dict[str, str]:
    """Folder id -> role from well-known name -> folder id."""
    return {fid: WELL_KNOWN[name] for name, fid in well_known.items() if name in WELL_KNOWN}


# -- the adapter --------------------------------------------------------------------------------


class GraphMailProvider:
    def __init__(
        self,
        api: ApiClient,
        *,
        page_size: int = PAGE_SIZE,
        poll_interval: float = POLL_INTERVAL,
        sleeper: Sleeper = asyncio.sleep,
    ) -> None:
        self.api = api
        self.page_size = page_size
        self.poll_interval = poll_interval
        self._sleep = sleeper
        self._well_known: dict[str, str] | None = None
        self._search_cache: dict[str, dict[str, Any]] = {}

    async def connect(self) -> None:
        await self.api.get_json("mailFolders/inbox", {"$select": "id"})

    async def close(self) -> None:
        await self.api.close()

    # -- folders ------------------------------------------------------------------------------

    async def _pages(self, url: str, params: dict[str, Any] | None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_url: str | None = url
        while next_url:
            page = await self.api.get_json(next_url, params)
            params = None  # the next link carries the query
            items.extend(v for v in page.get("value", []) if isinstance(v, dict))
            next_url = page.get("@odata.nextLink")
        return items

    async def well_known(self) -> dict[str, str]:
        """Well-known folder name -> folder id (the ones this mailbox has), resolved once."""
        if self._well_known is None:
            found: dict[str, str] = {}
            for name in WELL_KNOWN:
                try:
                    f = await self.api.get_json(f"mailFolders/{name}", {"$select": "id"})
                except NotFound:  # e.g. no Archive folder yet
                    continue
                if f.get("id"):
                    found[name] = str(f["id"])
            self._well_known = found
        return self._well_known

    async def list_folders(self) -> list[RemoteFolder]:
        params = {"$top": "100", "$select": "id,displayName,parentFolderId,childFolderCount"}
        all_folders: list[dict[str, Any]] = []
        parents: dict[str, str | None] = {}
        queue: list[tuple[str, str | None]] = [("mailFolders", None)]
        while queue:
            url, parent = queue.pop(0)
            for f in await self._pages(url, dict(params)):
                fid = str(f["id"])
                if fid in parents:
                    continue
                parents[fid] = parent
                all_folders.append(f)
                if int(f.get("childFolderCount") or 0) > 0:
                    queue.append((f"mailFolders/{fid}/childFolders", fid))
        roles = roles_by_id(await self.well_known())
        names = folder_paths(all_folders, parents)
        return [RemoteFolder(fid, names[fid], roles.get(fid)) for fid in parents]

    async def _folder_id(self, name: str) -> str:
        wk = await self.well_known()
        if name not in wk:
            raise NotFound(f"this mailbox has no {name} folder")
        return wk[name]

    # -- sync ---------------------------------------------------------------------------------

    def _prefer(self, size: int) -> dict[str, str]:
        return {"Prefer": f"odata.maxpagesize={size}"}

    async def _delta_page(self, url: str, params: dict[str, Any] | None) -> dict[str, Any]:
        resp = await self.api.request(
            "GET", url, params=params, headers=self._prefer(self.page_size)
        )
        data: dict[str, Any] = resp.json() if resp.content else {}
        return data

    async def fetch_changes(
        self, folder: RemoteFolder, cursor: dict[str, Any] | None, since: datetime
    ) -> ChangeSet:
        cur: dict[str, Any] = dict(cursor or {})
        link = cur.get("link")
        start_params = {
            "$select": SELECT,
            "$filter": f"receivedDateTime ge {graph_time(since)}",
        }
        start_url = f"mailFolders/{folder.remote_id}/messages/delta"
        try:
            if link:
                page = await self._delta_page(str(link), None)
            else:
                page = await self._delta_page(start_url, start_params)
        except Gone:
            # The delta token expired: start the folder again and prune at the end.
            cur = {"link": None, "resync": True, "initial_done": False}
            page = await self._delta_page(start_url, start_params)

        new: list[RemoteMessage] = []
        flags: dict[str, frozenset[str]] = {}
        deleted: list[str] = []
        for item in page.get("value", []):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            rid = str(item["id"])
            if "@removed" in item:
                deleted.append(rid)
            elif "receivedDateTime" in item:
                new.append(remote_message(item))
            elif "isRead" in item or "flag" in item:
                flags[rid] = flags_of(item)

        next_link = page.get("@odata.nextLink")
        if next_link:
            cur["link"] = str(next_link)
            return ChangeSet(
                cursor=cur,
                new=new,
                flags=flags,
                deleted=deleted,
                more=True,
                initial_done=bool(cur.get("initial_done")),
            )
        delta_link = page.get("@odata.deltaLink")
        if not delta_link:
            raise ValidationError("Microsoft Graph sent a delta page without a next or delta link")
        resync = bool(cur.get("resync"))
        cur = {"link": str(delta_link), "resync": False, "initial_done": True}
        if not resync:
            return ChangeSet(cursor=cur, new=new, flags=flags, deleted=deleted)
        # After a resync: every message id of the folder (any date, so rows a server search
        # inserted below the window stay), as a full snapshot. Rows not listed are gone.
        for item in await self._pages(
            f"mailFolders/{folder.remote_id}/messages",
            {"$select": FLAG_SELECT, "$top": str(LIST_PAGE)},
        ):
            if item.get("id"):
                flags.setdefault(str(item["id"]), flags_of(item))
        listed = set(flags) | {m.remote_id for m in new}
        return ChangeSet(
            cursor=cur,
            new=new,
            flags=flags,
            deleted=[d for d in deleted if d not in listed],
            full_snapshot=True,
            covers=lambda rid: not rid.startswith(PENDING_PREFIX),
        )

    async def fetch_body(self, folder: str, remote_id: str) -> bytes:
        return await self.api.get_bytes(f"messages/{remote_id}/$value")

    async def fetch_headers(self, folder: str, remote_ids: list[str]) -> list[RemoteMessage]:
        out: list[RemoteMessage] = []
        for rid in remote_ids:
            item = self._search_cache.pop(rid, None)
            if item is None:
                try:
                    item = await self.api.get_json(f"messages/{rid}", {"$select": SELECT})
                except NotFound:
                    continue
            out.append(remote_message(item))
        return out

    # -- server search (SRCH-3) ---------------------------------------------------------------

    async def search(self, folder: str, query: ServerQuery) -> list[str]:
        """``$search`` (KQL) in one folder. ``$search`` cannot be combined with ``$orderby``
        and results come newest first by sent date: unread/flagged and the date range are
        checked here, the newest ``limit`` hits by received date are kept, oldest first."""
        kql = build_kql(query)
        if not kql or query.limit <= 0:
            return []
        params: dict[str, Any] | None = {
            "$search": f'"{kql}"',
            "$select": SELECT,
            "$top": str(SEARCH_PAGE),
        }
        hits: list[dict[str, Any]] = []
        url: str | None = f"mailFolders/{folder}/messages"
        pages = 0
        while url and pages < SEARCH_MAX_PAGES:
            page = await self.api.get_json(url, params)
            params = None
            pages += 1
            hits.extend(
                v
                for v in page.get("value", [])
                if isinstance(v, dict) and v.get("id") and matches_client_side(v, query)
            )
            url = page.get("@odata.nextLink")
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        hits.sort(key=lambda v: parse_time(v.get("receivedDateTime")) or epoch)
        newest = hits[-query.limit :]
        self._search_cache = {str(v["id"]): v for v in newest}
        return [str(v["id"]) for v in newest]

    # -- actions ------------------------------------------------------------------------------

    async def apply(self, op: MailOperation) -> None:
        bodies: dict[str, dict[str, Any]] = {
            "flag": {"flag": {"flagStatus": "flagged"}},
            "unflag": {"flag": {"flagStatus": "notFlagged"}},
            "mark_read": {"isRead": True},
            "mark_unread": {"isRead": False},
        }
        body = bodies.get(op.kind)
        if body is None and op.kind not in ("move", "delete"):
            raise ValidationError(f"unknown operation {op.kind!r}")
        if op.kind == "move" and not op.target:
            raise ValidationError("move needs a target folder")
        missing = 0
        for rid in op.remote_ids:
            try:
                if body is not None:
                    await self.api.patch_json(f"messages/{rid}", body)
                elif op.kind == "move":
                    # The moved copy gets a new id; the next delta of the target folder brings
                    # it and the local pending row is matched to it by Message-ID.
                    await self.api.post_json(f"messages/{rid}/move", {"destinationId": op.target})
                else:  # delete for good, like IMAP's \\Deleted + EXPUNGE
                    await self.api.request("POST", f"messages/{rid}/permanentDelete")
            except NotFound:
                missing += 1  # gone already (deleted or moved elsewhere): the sync catches up
        if op.remote_ids and missing == len(op.remote_ids):
            raise NotFound(f"{op.kind}: the message is no longer on the server")

    async def send(self, msg: OutgoingMessage) -> None:
        """``sendMail`` with the MIME message (base64, ``text/plain``). Exchange keeps the copy
        in Sent Items itself."""
        await self.api.request(
            "POST",
            "sendMail",
            content=base64.b64encode(msg.raw),
            headers={"Content-Type": "text/plain"},
        )

    async def sent_contains(self, message_id: str) -> bool:
        sent = await self._folder_id("sentitems")
        mid = message_id.replace("'", "''")
        page = await self.api.get_json(
            f"mailFolders/{sent}/messages",
            {"$filter": f"internetMessageId eq '{mid}'", "$select": "id", "$top": "1"},
        )
        return bool(page.get("value"))

    # -- watch --------------------------------------------------------------------------------

    async def _signature(self, folder: str) -> tuple[Any, ...]:
        f = await self.api.get_json(
            f"mailFolders/{folder}", {"$select": "id,totalItemCount,unreadItemCount"}
        )
        top = await self.api.get_json(
            f"mailFolders/{folder}/messages",
            {
                "$top": "1",
                "$orderby": "lastModifiedDateTime desc",
                "$select": "id,lastModifiedDateTime",
            },
        )
        latest: dict[str, Any] = next(iter(top.get("value") or []), {})
        return (
            f.get("totalItemCount"),
            f.get("unreadItemCount"),
            latest.get("id"),
            latest.get("lastModifiedDateTime"),
        )

    async def watch(self, folder: RemoteFolder) -> AsyncIterator[ChangeHint]:
        """A cheap poll (two small GETs a minute): yields when the folder's counts or its most
        recently changed message differ from the last look. Cancel the iteration to stop."""
        last: tuple[Any, ...] | None = None
        while True:
            await self._sleep(self.poll_interval)
            sig = await self._signature(folder.remote_id)
            if last is not None and sig != last:
                yield ChangeHint(folder.remote_id)
            last = sig


async def check_mailbox(api: ApiClient) -> str:
    """GET /me, then the Inbox: the sign-in works and the account has an Exchange Online
    mailbox. Returns the mailbox address Graph reports."""
    me = await api.get_json("", {"$select": "id,mail,userPrincipalName,displayName"})
    try:
        await api.get_json("mailFolders/inbox", {"$select": "id"})
    except NotFound as exc:
        raise ValidationError(
            "Microsoft accepted the sign-in, but this account has no Outlook mailbox that "
            "Microsoft Graph can open. Try the IMAP/SMTP connection, or the Outlook web window."
        ) from exc
    return str(me.get("mail") or me.get("userPrincipalName") or "")
