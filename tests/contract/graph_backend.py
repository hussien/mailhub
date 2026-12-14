"""The contract suite's Microsoft Graph backend: the real ``GraphMailProvider`` against the
in-process fake Graph (``tests/fakes/graph.py``) through ``HostRouter``, with tokens from the
fake Microsoft identity platform (``tests/fixtures/microsoft.py``). No network."""

from __future__ import annotations

import json
import secrets
from datetime import datetime
from typing import Any

from mailhub.domain.microsoft import DEFAULT_AUTHORITY
from mailhub.providers.base import MailProvider
from mailhub.providers.graph.wiring import graph_provider, graph_tokens
from mailhub.storage.models import Account, AccountKind
from tests.contract.backends import Remote
from tests.fakes.graph import GRAPH_HOST, FakeGraph, GraphUser
from tests.fakes.router import HostRouter
from tests.fixtures.microsoft import FakeMicrosoft
from tests.integration.conftest import Hub

CLIENT_ID = "0a1b2c3d-1234-5678-9abc-0123456789ab"
_ROLE = {"inbox": "inbox", "sent": "sentitems", "trash": "deleteditems", "archive": "archive"}


def graph_config(email: str) -> dict[str, Any]:
    return {"client_id": CLIENT_ID, "authority": DEFAULT_AUTHORITY, "login": email, "email": email}


def token_store(user: GraphUser) -> str:
    """What a sign-in stores for this user (the fake MSAL cache)."""
    return json.dumps({"user": user.email, "token": user.token, "rt": 1})


class GraphBackend:
    name = "graph"
    kind = AccountKind.GRAPH

    def __init__(self) -> None:
        self.fake = FakeGraph()
        self.router = HostRouter({GRAPH_HOST: self.fake})
        self.ms = FakeMicrosoft()

    def build(self, account: Account, secret: str) -> MailProvider:
        config = dict(account.config)
        transport = self.router.transport
        tokens = graph_tokens(config, secret, None, transport, self.ms)
        return graph_provider(config, tokens, transport)

    async def new_account(self, hub: Hub) -> Remote:
        self.fake.now = hub.clock.now
        addr = f"g{secrets.token_hex(4)}@contoso.test"
        user = self.fake.add_user(addr)
        user.now = hub.clock.now
        hub.builders[AccountKind.GRAPH] = self.build
        res = await hub.accounts.add_api_account(
            AccountKind.GRAPH, addr, graph_config(addr), token_store(user), start_sync=False
        )
        return Remote(res.id, addr, user)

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
        r.handle.add_message(raw, _ROLE[folder], received=when, is_read=seen, flagged=flagged)

    def set_flags(
        self, r: Remote, message_id: str, *, seen: bool | None = None, flagged: bool | None = None
    ) -> None:
        user: GraphUser = r.handle
        m = user.by_message_id(message_id, "inbox")
        user.set_flags(m.id, is_read=seen, flagged=flagged)

    def delete(self, r: Remote, message_id: str, folder: str = "inbox") -> None:
        user: GraphUser = r.handle
        user.delete(user.by_message_id(message_id, _ROLE[folder]).id)

    def state(self, r: Remote, folder: str = "inbox") -> dict[str, tuple[bool, bool]]:
        user: GraphUser = r.handle
        return {m.message_id: (m.is_read, m.flagged) for m in user.in_folder(_ROLE[folder])}

    def sent(self, r: Remote) -> list[bytes]:
        return list(r.handle.sent)
