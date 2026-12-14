"""Sprint 5 base: API accounts (Gmail API, Graph) are stored with their token store in the
SecretStore only, re-signed in without a resync, and explicit remote deletes apply."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from mailhub.domain.errors import ProviderUnavailable, ValidationError
from mailhub.providers.base import ChangeSet, RemoteMessage
from mailhub.storage.models import Account, AccountKind, AccountState, Folder
from mailhub.sync.apply import apply_changeset
from tests.fixtures.mail import make_raw
from tests.integration.conftest import Hub

pytestmark = pytest.mark.integration
TOKENS = json.dumps({"refresh_token": "r-123"})


async def test_api_account_keeps_tokens_out_of_the_database(hub: Hub) -> None:
    res = await hub.accounts.add_api_account(
        AccountKind.GMAIL, "me@gmail.test", {"client_id": "x"}, TOKENS, start_sync=False
    )
    acc = hub.account(res.id)
    assert acc is not None and acc.kind is AccountKind.GMAIL
    assert acc.state is AccountState.SYNCING
    assert "r-123" not in json.dumps(acc.config)
    assert hub.secrets.get(acc.secret_ref) == TOKENS
    assert hub.accounts.find_account(AccountKind.GMAIL, "ME@gmail.test") == res.id
    with pytest.raises(ValidationError, match="already added"):
        await hub.accounts.add_api_account(
            AccountKind.GMAIL, "me@gmail.test", {}, TOKENS, start_sync=False
        )
    assert len(hub.secrets._load()) == 1
    with pytest.raises(ValidationError, match="Google or Microsoft"):
        await hub.accounts.reauthenticate(res.id, "pw", start_sync=False)


async def test_failed_api_test_stores_nothing(hub: Hub) -> None:
    async def failing(kind: AccountKind, config: dict[str, object], secret: str) -> str | None:
        raise ProviderUnavailable("down")

    hub.accounts.api_tester = failing
    with pytest.raises(ProviderUnavailable):
        await hub.accounts.add_api_account(
            AccountKind.GRAPH, "me@ms.test", {}, TOKENS, start_sync=False
        )
    assert hub.count("SELECT count(*) FROM account") == 0
    assert hub.secrets._load() == {}


async def test_replace_api_credentials_keeps_mail_and_cursors(hub: Hub) -> None:
    res = await hub.accounts.add_api_account(
        AccountKind.GMAIL, "me@gmail.test", {"a": 1}, TOKENS, start_sync=False
    )
    with hub.sessions() as s, s.begin():
        s.add(
            Folder(
                account_id=res.id,
                remote_id="INBOX",
                name="Inbox",
                role="inbox",
                cursor={"history_id": "42"},
            )
        )
        a = s.get(Account, res.id)
        assert a is not None
        a.state = AccountState.NEEDS_REAUTH
    await hub.accounts.replace_api_credentials(res.id, '{"refresh_token": "new"}', start_sync=False)
    acc = hub.account(res.id)
    assert acc is not None and acc.state is AccountState.SYNCING
    assert acc.config == {"a": 1}
    assert hub.secrets.get(acc.secret_ref) == '{"refresh_token": "new"}'
    with hub.sessions() as s:
        f = s.scalar(select(Folder).where(Folder.account_id == res.id))
        assert f is not None and f.cursor == {"history_id": "42"}


async def test_changeset_deleted_removes_rows(hub: Hub) -> None:
    res = await hub.accounts.add_api_account(
        AccountKind.GMAIL, "me@gmail.test", {}, TOKENS, start_sync=False
    )
    now = hub.clock.now()
    with hub.sessions() as s, s.begin():
        f = Folder(account_id=res.id, remote_id="INBOX", name="Inbox", role="inbox")
        s.add(f)
        s.flush()
        new = [
            RemoteMessage(f"id{i}", make_raw(f"s{i}", date=now - timedelta(hours=i)), frozenset())
            for i in range(3)
        ]
        apply_changeset(s, f, ChangeSet(cursor={"h": 1}, new=new), now)
    with hub.sessions() as s, s.begin():
        f2 = s.scalar(select(Folder).where(Folder.account_id == res.id))
        assert f2 is not None
        stats = apply_changeset(s, f2, ChangeSet(cursor={"h": 2}, deleted=["id1", "unknown"]), now)
        assert stats.deleted == 1
    assert sorted(m.remote_id for m in hub.messages(res.id)) == ["id0", "id2"]
    assert hub.fts_rows() == 2
