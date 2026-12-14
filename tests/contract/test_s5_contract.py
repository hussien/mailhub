"""Sprint 5 contract suite: the same behaviour from every mail adapter (IMAP, Gmail API,
Microsoft Graph). T-SYNC-03 and T-SRCH-06 rerun per adapter; the rest pin the MailProvider
contract the sync engine, outbox and reader rely on."""

from __future__ import annotations

from datetime import timedelta
from email.utils import make_msgid

import pytest
from sqlalchemy import func, select

from mailhub.domain.search_query import ServerQuery
from mailhub.providers.base import MailOperation, OutgoingMessage
from mailhub.storage.models import Folder, Message
from tests.contract.backends import MailBackend, Remote
from tests.fixtures.mail import make_raw
from tests.integration.conftest import Hub

pytestmark = pytest.mark.integration


def local_state(hub: Hub, r: Remote, role: str = "inbox") -> dict[str, tuple[bool, bool]]:
    with hub.sessions() as s:
        rows = s.execute(
            select(Message.message_id_header, Message.is_read, Message.is_flagged)
            .join(Folder, Folder.id == Message.folder_id)
            .where(Message.account_id == r.account_id, Folder.role == role)
        ).all()
    return {mid: (read, flagged) for mid, read, flagged in rows}


def folder_remote_id(hub: Hub, r: Remote, role: str) -> str:
    with hub.sessions() as s:
        rid = s.scalar(
            select(Folder.remote_id).where(Folder.account_id == r.account_id, Folder.role == role)
        )
    assert rid is not None, f"no {role} folder"
    return str(rid)


def remote_id_of(hub: Hub, r: Remote, message_id: str, role: str = "inbox") -> str:
    with hub.sessions() as s:
        rid = s.scalar(
            select(Message.remote_id)
            .join(Folder, Folder.id == Message.folder_id)
            .where(
                Message.account_id == r.account_id,
                Message.message_id_header == message_id,
                Folder.role == role,
            )
        )
    assert rid is not None, f"{message_id} not synced into {role}"
    return str(rid)


async def test_contract_initial_sync_inside_window(hub: Hub, backend: MailBackend) -> None:
    now = hub.clock.now()
    r = await backend.new_account(hub)
    recent = [make_msgid(domain="c.test") for _ in range(3)]
    for i, mid in enumerate(recent):
        when = now - timedelta(days=i + 1)
        backend.add(r, make_raw(f"recent {i}", date=when, msgid=mid), when=when)
    old_when = now - timedelta(days=500)
    old = make_msgid(domain="c.test")
    backend.add(r, make_raw("old", date=old_when, msgid=old), when=old_when)

    assert await hub.sync(r.account_id) is True
    assert set(local_state(hub, r)) == set(recent)
    with hub.sessions() as s:
        roles = set(s.scalars(select(Folder.role).where(Folder.account_id == r.account_id)))
    assert {"inbox", "sent", "trash"} <= roles
    assert hub.fts_rows() == 3


async def test_t_sync_03_incremental_sync(hub: Hub, backend: MailBackend) -> None:
    """Remote adds, flag changes and deletes reach the local DB through the adapter's own
    cursor (MODSEQ/UID, historyId, deltaLink); a pass with no remote change changes nothing."""
    now = hub.clock.now()
    r = await backend.new_account(hub)
    mids = [make_msgid(domain="c.test") for _ in range(5)]
    for i, mid in enumerate(mids):
        when = now - timedelta(hours=i + 1)
        backend.add(r, make_raw(f"m{i}", date=when, msgid=mid), when=when)
    await hub.sync(r.account_id)
    assert set(local_state(hub, r)) == set(mids)
    assert await hub.sync(r.account_id) is False  # nothing changed remotely

    backend.set_flags(r, mids[0], flagged=True)
    backend.set_flags(r, mids[1], seen=True)
    backend.delete(r, mids[2])
    new = [make_msgid(domain="c.test") for _ in range(2)]
    for i, mid in enumerate(new):
        backend.add(r, make_raw(f"new {i}", date=now, msgid=mid), when=now)

    assert await hub.sync(r.account_id) is True
    assert local_state(hub, r) == backend.state(r)
    assert len(local_state(hub, r)) == 6
    assert hub.fts_rows() == 6


async def test_t_srch_06_server_search_finds_mail_outside_window(
    hub: Hub, backend: MailBackend
) -> None:
    """A server search finds a message older than the sync window, inserts it once (headers
    only, indexed), and a second search maps to the same row."""
    now = hub.clock.now()
    r = await backend.new_account(hub)
    recent_when, old_when = now - timedelta(days=1), now - timedelta(days=500)
    backend.add(r, make_raw("recent orchid", date=recent_when), when=recent_when)
    backend.add(r, make_raw("ancient orchid", date=old_when), when=old_when)
    backend.add(r, make_raw("unrelated", date=now), when=now)
    await hub.sync(r.account_id)
    assert hub.message_count() == 2

    worker = hub.worker(r.account_id)
    ids = await worker.server_search(ServerQuery(text=("orchid",)))
    assert len(ids) == 2
    assert hub.message_count() == 3
    again = await worker.server_search(ServerQuery(subject=("orchid",)))
    assert sorted(again) == sorted(ids)
    with hub.sessions() as s:
        dupes = s.execute(
            select(Message.message_id_header, func.count())
            .where(Message.account_id == r.account_id)
            .group_by(Message.folder_id, Message.message_id_header)
            .having(func.count() > 1)
        ).all()
    assert dupes == []
    # The inserted hit sits below the sync range: the next pass neither deletes nor dupes it.
    await hub.sync(r.account_id)
    assert hub.message_count() == 3


async def test_contract_flag_read_move_delete(hub: Hub, backend: MailBackend) -> None:
    now = hub.clock.now()
    r = await backend.new_account(hub)
    a, b, c = (make_msgid(domain="c.test") for _ in range(3))
    for i, mid in enumerate((a, b, c)):
        backend.add(r, make_raw(f"op {i}", date=now, msgid=mid), when=now)
    await hub.sync(r.account_id)
    provider = hub.worker(r.account_id)._provider()
    inbox = folder_remote_id(hub, r, "inbox")
    trash = folder_remote_id(hub, r, "trash")

    await provider.apply(MailOperation("mark_read", inbox, (remote_id_of(hub, r, a),)))
    await provider.apply(MailOperation("flag", inbox, (remote_id_of(hub, r, a),)))
    assert backend.state(r)[a] == (True, True)
    await provider.apply(MailOperation("mark_unread", inbox, (remote_id_of(hub, r, a),)))
    await provider.apply(MailOperation("unflag", inbox, (remote_id_of(hub, r, a),)))
    assert backend.state(r)[a] == (False, False)

    await provider.apply(MailOperation("move", inbox, (remote_id_of(hub, r, b),), target=trash))
    assert b not in backend.state(r)
    assert b in backend.state(r, "trash")

    await provider.apply(MailOperation("delete", inbox, (remote_id_of(hub, r, c),)))
    assert c not in backend.state(r)

    await hub.sync(r.account_id)
    assert set(local_state(hub, r)) == {a}
    assert b in local_state(hub, r, "trash")


async def test_contract_send_and_sent_check(hub: Hub, backend: MailBackend) -> None:
    r = await backend.new_account(hub)
    provider = hub.worker(r.account_id)._provider()
    mid = make_msgid(domain="c.test")
    raw = make_raw("contract send", sender=r.email, to="friend@remote.test", msgid=mid)
    assert await provider.sent_contains(mid) is False
    await provider.send(OutgoingMessage(raw, r.email, ("friend@remote.test",), mid))
    assert await provider.sent_contains(mid) is True
    assert any(b"contract send" in m for m in backend.sent(r))


async def test_contract_fetch_body_is_the_whole_message(hub: Hub, backend: MailBackend) -> None:
    now = hub.clock.now()
    r = await backend.new_account(hub)
    mid = make_msgid(domain="c.test")
    backend.add(r, make_raw("with body", date=now, msgid=mid, body="the body text 42"), when=now)
    await hub.sync(r.account_id)
    provider = hub.worker(r.account_id)._provider()
    raw = await provider.fetch_body(folder_remote_id(hub, r, "inbox"), remote_id_of(hub, r, mid))
    assert b"the body text 42" in raw
    assert mid.encode() in raw
