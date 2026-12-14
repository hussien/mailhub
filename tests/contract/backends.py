"""The contract suite's view of a mail service: one ``MailBackend`` per adapter (IMAP via
GreenMail, Gmail API and Microsoft Graph via in-process fakes). Each backend makes a fresh
remote mailbox, changes it "from the server side" and reports its state, so the same tests run
against every adapter (Sprint 5: "shared contract suite run against all three mail adapters").

Messages are named by their Message-ID header everywhere, since remote ids differ per service.
Folders are named by role: "inbox", "sent", "trash", "archive".
"""

from __future__ import annotations

import email
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from mailhub.storage.models import AccountKind
from tests.greenmail import GreenMail, Mailbox
from tests.integration.conftest import Hub

_ROLE_FOLDER = {"inbox": "INBOX", "sent": "Sent", "trash": "Trash", "archive": "Archive"}


@dataclass
class Remote:
    """A fresh remote mailbox and the local account that syncs it."""

    account_id: int
    email: str
    handle: Any  # backend-specific (GreenMail Mailbox, fake Gmail user, fake Graph user)


class MailBackend(Protocol):
    name: str
    kind: AccountKind

    async def new_account(self, hub: Hub) -> Remote:
        """Make a fresh remote mailbox and add it to ``hub`` (``start_sync=False``)."""
        ...

    def add(
        self,
        r: Remote,
        raw: bytes,
        *,
        when: datetime,
        folder: str = "inbox",
        seen: bool = False,
        flagged: bool = False,
    ) -> None:
        """Put a message into a folder (by role) as if it arrived at ``when``."""
        ...

    def set_flags(
        self, r: Remote, message_id: str, *, seen: bool | None = None, flagged: bool | None = None
    ) -> None: ...

    def delete(self, r: Remote, message_id: str, folder: str = "inbox") -> None:
        """Remove a message for good, server side."""
        ...

    def state(self, r: Remote, folder: str = "inbox") -> dict[str, tuple[bool, bool]]:
        """Message-ID -> (seen, flagged) of every message in a folder (by role)."""
        ...

    def sent(self, r: Remote) -> list[bytes]:
        """Raw messages this mailbox sent (the Sent folder, or what the fake recorded)."""
        ...


def message_id_of(raw: bytes) -> str:
    return str(email.message_from_bytes(raw).get("Message-ID", "")).strip()


class ImapBackend:
    name = "imap"
    kind = AccountKind.IMAP

    def __init__(self, greenmail: GreenMail) -> None:
        self.gm = greenmail

    async def new_account(self, hub: Hub) -> Remote:
        box = self.gm.new_mailbox()
        with self.gm.imap(box) as c:  # real servers have these; a new GreenMail box has none
            for name in ("Sent", "Trash", "Archive"):
                c.create(f'"{name}"')
        # GreenMail keeps no Sent copy of SMTP mail: the adapter appends one (append_sent).
        account_id = await hub.accounts.add_imap_account(
            box.config(), box.password, start_sync=False
        )
        return Remote(account_id, box.email, box)

    def add(
        self,
        r: Remote,
        raw: bytes,
        *,
        when: datetime,
        folder: str = "inbox",
        seen: bool = False,
        flagged: bool = False,
    ) -> None:
        flags = " ".join(f for f, on in (("\\Seen", seen), ("\\Flagged", flagged)) if on)
        self.gm.append(r.handle, raw, folder=_ROLE_FOLDER[folder], when=when, flags=flags)

    def _uid(self, box: Mailbox, c: Any, message_id: str) -> bytes:
        _, data = c.uid("SEARCH", "HEADER", "Message-ID", message_id)
        uids = (data[0] or b"").split()
        assert uids, f"{message_id} not found"
        return bytes(uids[0])

    def set_flags(
        self, r: Remote, message_id: str, *, seen: bool | None = None, flagged: bool | None = None
    ) -> None:
        with self.gm.imap(r.handle) as c:
            c.select("INBOX")
            uid = self._uid(r.handle, c, message_id)
            for flag, on in (("\\Seen", seen), ("\\Flagged", flagged)):
                if on is not None:
                    c.uid("STORE", uid, "+FLAGS" if on else "-FLAGS", f"({flag})")

    def delete(self, r: Remote, message_id: str, folder: str = "inbox") -> None:
        with self.gm.imap(r.handle) as c:
            c.select(f'"{_ROLE_FOLDER[folder]}"')
            uid = self._uid(r.handle, c, message_id)
            c.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
            c.expunge()

    def state(self, r: Remote, folder: str = "inbox") -> dict[str, tuple[bool, bool]]:
        out: dict[str, tuple[bool, bool]] = {}
        with self.gm.imap(r.handle) as c:
            typ, _ = c.select(f'"{_ROLE_FOLDER[folder]}"', readonly=True)
            if typ != "OK":
                return out
            _, data = c.uid("FETCH", "1:*", "(FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            for item in data:
                if not isinstance(item, tuple):
                    continue
                meta, hdr = item[0], item[1]
                mid = message_id_of(bytes(hdr))
                out[mid] = (b"\\Seen" in meta, b"\\Flagged" in meta)
        return out

    def sent(self, r: Remote) -> list[bytes]:
        return self.gm.fetch_all(r.handle, "Sent")


def ids_in(text: str) -> list[str]:
    return re.findall(r"<[^>]+>", text)
