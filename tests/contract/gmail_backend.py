"""The contract suite's Gmail backend: the real Gmail API adapter against ``FakeGoogle``."""

from __future__ import annotations

import json
import secrets
from datetime import datetime
from typing import Any

from mailhub.providers.base import MailProvider
from mailhub.providers.google import wiring
from mailhub.storage.models import Account, AccountKind
from tests.contract.backends import Remote
from tests.fakes.google import FakeGoogle, GMessage
from tests.fakes.router import HostRouter
from tests.integration.conftest import Hub

_ROLE_LABEL = {"inbox": "INBOX", "sent": "SENT", "trash": "TRASH", "archive": None}
_HIDDEN = {"TRASH", "SPAM"}
_NOT_ARCHIVED = {"INBOX", "SENT", "DRAFT", "TRASH", "SPAM", "CHAT"}


def _in_role(m: GMessage, role: str) -> bool:
    label = _ROLE_LABEL[role]
    if label is None:
        return not (m.labels & _NOT_ARCHIVED)
    if label in _HIDDEN:
        return label in m.labels
    return label in m.labels and not (m.labels & _HIDDEN)


class GmailBackend:
    name = "gmail"
    kind = AccountKind.GMAIL

    def __init__(self) -> None:
        self.router = HostRouter()
        self.google = FakeGoogle().install(self.router)
        self.client_id, self.client_secret = self.google.add_client()

    def build(self, account: Account, secret: str, **options: Any) -> MailProvider:
        config = dict(account.config)
        tokens = wiring.google_tokens(
            config, secret, None, self.router.transport, client_secret=self.client_secret
        )
        return wiring.gmail_provider(config, tokens, self.router.transport, **options)

    async def new_account(self, hub: Hub) -> Remote:
        address = f"user-{secrets.token_hex(4)}@gmail.test"
        self.google.add_user(address)
        store = json.dumps(self.google.issue_tokens(address, self.client_id))
        hub.builders[AccountKind.GMAIL] = self.build
        result = await hub.accounts.add_api_account(
            AccountKind.GMAIL,
            address,
            {"client_id": self.client_id, "email": address},
            store,
            start_sync=False,
        )
        return Remote(result.id, address, address)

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
        labels = set()
        label = _ROLE_LABEL[folder]
        if label is not None:
            labels.add(label)
        if not seen:
            labels.add("UNREAD")
        if flagged:
            labels.add("STARRED")
        self.google.insert(r.handle, raw, labels=labels, when=when)

    def set_flags(
        self, r: Remote, message_id: str, *, seen: bool | None = None, flagged: bool | None = None
    ) -> None:
        m = self.google.find(r.handle, message_id)
        add: list[str] = []
        remove: list[str] = []
        if seen is not None:
            (remove if seen else add).append("UNREAD")
        if flagged is not None:
            (add if flagged else remove).append("STARRED")
        self.google.modify(r.handle, m.id, add, remove)

    def delete(self, r: Remote, message_id: str, folder: str = "inbox") -> None:
        m = self.google.find(r.handle, message_id)
        self.google.delete_forever(r.handle, m.id)

    def state(self, r: Remote, folder: str = "inbox") -> dict[str, tuple[bool, bool]]:
        out: dict[str, tuple[bool, bool]] = {}
        for m in self.google.user(r.handle).messages.values():
            if _in_role(m, folder):
                out[m.header("Message-ID").strip()] = (
                    "UNREAD" not in m.labels,
                    "STARRED" in m.labels,
                )
        return out

    def sent(self, r: Remote) -> list[bytes]:
        return list(self.google.user(r.handle).sent)
