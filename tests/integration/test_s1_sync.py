"""Sprint 1 IMAP sync tests: T-SYNC-01, 03, 05, 06, 08, 11, 12."""

from __future__ import annotations

import asyncio
import contextlib
import imaplib
import re
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from mailhub.domain.errors import ProviderUnavailable
from mailhub.providers.base import RemoteFolder
from mailhub.providers.imap_smtp.adapter import ImapSmtpProvider
from mailhub.storage.models import Folder
from mailhub.sync.apply import apply_changeset
from tests.fixtures.mail import make_raw
from tests.greenmail import GreenMail, Mailbox
from tests.integration.conftest import Hub
from tests.integration.test_s1_accounts import Spy, add

pytestmark = pytest.mark.integration


def folder(hub: Hub, account_id: int, name: str) -> Folder:
    with hub.sessions() as s:
        f = s.scalar(
            select(Folder).where(Folder.account_id == account_id, Folder.remote_id == name)
        )
        assert f is not None
        return f


async def test_t_sync_01_initial_window_and_paging(hub: Hub, greenmail: GreenMail) -> None:
    """1,200 messages over 3 years: only the last 12 months, newest first, 500 per page.

    The design doc names 50,000 messages; that scale is covered by the Sprint 9 performance
    test. Here 1,050 in-window messages force three pages through a real IMAP server.
    """
    box = greenmail.new_mailbox()
    now = hub.clock.now()
    items = [
        (
            make_raw(f"recent {i}", date=now - timedelta(hours=8 * i + 1)),
            now - timedelta(hours=8 * i + 1),
        )
        for i in range(1050)
    ]  # ~350 days
    items += [
        (
            make_raw(f"old {i}", date=now - timedelta(days=400 + 4 * i)),
            now - timedelta(days=400 + 4 * i),
        )
        for i in range(150)
    ]  # up to ~3 years
    items.sort(key=lambda x: x[1])  # servers assign UIDs in arrival order: oldest first
    greenmail.append_many(box, items)
    a = await add(hub, box)

    worker = hub.worker(a)
    provider = worker._provider()
    rf = RemoteFolder("INBOX", "INBOX", "inbox")
    # First page only: the UI can show mail after one page.
    with hub.sessions() as s, s.begin():
        s.add(Folder(account_id=a, remote_id="INBOX", name="INBOX", role="inbox"))
    cs = await provider.fetch_changes(rf, None, now - timedelta(days=365))
    assert cs.more and len(cs.new) == 500
    with hub.sessions() as s, s.begin():
        f = s.scalar(select(Folder).where(Folder.account_id == a))
        assert f is not None
        apply_changeset(s, f, cs, now)
    first_page = hub.messages(a)
    assert len(first_page) == 500
    assert first_page[0].subject == "recent 0"  # newest first
    assert first_page[-1].subject == "recent 499"

    await hub.sync(a)
    msgs = hub.messages(a)
    assert len(msgs) == 1050
    assert not any(m.subject.startswith("old") for m in msgs)
    assert all(not m.body_fetched for m in msgs)
    assert provider.header_fetches == 1050  # type: ignore[attr-defined]  # headers only, once each
    assert len({m.message_id_header for m in msgs}) == 1050


async def test_t_sync_03_incremental_imap(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    for i in range(5):
        greenmail.append(box, make_raw(f"m{i}"), when=hub.clock.now() - timedelta(hours=i + 1))
    a = await add(hub, box)
    await hub.sync(a)
    provider = hub.providers[a][-1]
    before = provider.header_fetches  # type: ignore[attr-defined]

    with greenmail.imap(box) as c:
        c.select("INBOX")
        _, data = c.uid("SEARCH", "ALL")
        uids = data[0].split()
        c.uid("STORE", uids[0], "+FLAGS", "(\\Flagged)")
        c.uid("STORE", uids[1], "+FLAGS", "(\\Seen)")
        c.uid("STORE", uids[2], "+FLAGS", "(\\Deleted)")
        c.expunge()
    greenmail.append(box, make_raw("new A"), when=hub.clock.now())
    greenmail.append(box, make_raw("new B"), when=hub.clock.now())

    assert await hub.sync(a) is True
    assert provider.header_fetches - before == 2  # type: ignore[attr-defined]
    with greenmail.imap(box) as c:
        c.select("INBOX", readonly=True)
        _, data = c.uid("FETCH", "1:*", "(UID FLAGS)")
    remote = {}
    for line in data:
        raw = line if isinstance(line, bytes) else line[0]
        uid = int(re.search(rb"UID (\d+)", raw).group(1))  # type: ignore[union-attr]
        remote[uid] = (b"\\Seen" in raw, b"\\Flagged" in raw)
    local = {int(m.remote_id.split(":")[1]): (m.is_read, m.is_flagged) for m in hub.messages(a)}
    assert local == remote
    assert hub.fts_rows() == 6


async def test_t_sync_05_network_drop_mid_sync(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    for i in range(12):
        greenmail.append(box, make_raw(f"m{i}"), when=hub.clock.now() - timedelta(minutes=i + 1))
    hub.page_size = 5
    a = await add(hub, box)

    class DropOnPage2(Spy):
        pages = 0

        async def fetch_changes(self, *args: Any) -> Any:
            DropOnPage2.pages += 1
            if DropOnPage2.pages == 2:
                raise ProviderUnavailable("connection reset by peer")
            return await self.inner.fetch_changes(*args)

    hub.wrap[a] = DropOnPage2
    with pytest.raises(ProviderUnavailable):
        await hub.sync(a)
    assert len(hub.messages(a)) == 5  # page 1 committed with its cursor, page 2 not
    cur = folder(hub, a, "INBOX").cursor
    assert cur is not None and cur["initial_done"] is False
    assert hub.accounts.status(a).state == "error"

    await hub.sync(a)  # retry resumes after page 1
    msgs = hub.messages(a)
    assert len(msgs) == 12 and len({m.message_id_header for m in msgs}) == 12
    assert hub.accounts.status(a).state == "idle"


def _uidvalidity(greenmail: GreenMail, box: Mailbox, name: str) -> int:
    with greenmail.imap(box) as c:
        _, data = c.status(f'"{name}"', "(UIDVALIDITY)")
        return int(data[0].split(b"UIDVALIDITY ")[1].rstrip(b")"))


async def test_t_sync_06_uidvalidity_change_keeps_local_ids(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    raws = [make_raw(f"p{i}") for i in range(4)]
    for r in raws:
        greenmail.append(box, r, folder="Projects", when=hub.clock.now())
    a = await add(hub, box)
    await hub.sync(a)
    pid = folder(hub, a, "Projects").id
    before = {
        m.message_id_header: (m.id, m.remote_id) for m in hub.messages(a) if m.folder_id == pid
    }
    v1 = _uidvalidity(greenmail, box, "Projects")

    with greenmail.imap(box) as c:
        c.delete('"Projects"')
    await asyncio.sleep(1.1)  # GreenMail derives UIDVALIDITY from the clock
    for r in raws[:3]:  # one message did not come back
        greenmail.append(box, r, folder="Projects", when=hub.clock.now())
    v2 = _uidvalidity(greenmail, box, "Projects")
    assert v1 != v2

    await hub.sync(a)
    after = {
        m.message_id_header: (m.id, m.remote_id) for m in hub.messages(a) if m.folder_id == pid
    }
    assert len(after) == 3
    for mid, (local_id, rid) in after.items():
        assert before[mid][0] == local_id  # same local row: tags and task links survive
        assert rid.startswith(f"{v2}:")
    assert hub.fts_rows() == 3


async def test_t_sync_08_deleted_remote_folder(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    greenmail.append(box, make_raw("old project"), folder="Old", when=hub.clock.now())
    greenmail.append(box, make_raw("inbox 1"), when=hub.clock.now())
    a = await add(hub, box)
    await hub.sync(a)
    assert len(hub.messages(a)) == 2

    with greenmail.imap(box) as c:
        c.delete('"Old"')
    greenmail.append(box, make_raw("inbox 2"), when=hub.clock.now())
    await hub.sync(a)
    await hub.sync(a)  # no error loop on the next pass either
    assert folder(hub, a, "Old").gone is True
    assert sorted(m.subject for m in hub.messages(a)) == ["inbox 1", "inbox 2"]
    assert hub.accounts.status(a).state == "idle"


async def test_t_sync_08_folder_deleted_between_list_and_select(
    hub: Hub, greenmail: GreenMail
) -> None:
    box = greenmail.new_mailbox()
    greenmail.append(box, make_raw("x"), folder="Temp", when=hub.clock.now())
    greenmail.append(box, make_raw("y"), when=hub.clock.now())
    a = await add(hub, box)

    class DeleteAfterList(Spy):
        async def list_folders(self) -> Any:
            out = await self.inner.list_folders()
            with greenmail.imap(box) as c:
                c.delete('"Temp"')
            return out

    hub.wrap[a] = DeleteAfterList
    await hub.sync(a)
    assert folder(hub, a, "Temp").gone is True
    assert [m.subject for m in hub.messages(a)] == ["y"]


async def test_t_sync_11_one_failing_account_does_not_stall_others(
    hub: Hub, greenmail: GreenMail
) -> None:
    boxes = [greenmail.new_mailbox() for _ in range(4)]
    for b in boxes:
        greenmail.append(b, make_raw("hello"), when=hub.clock.now())
    ids = [await add(hub, b) for b in boxes]
    # Account 4's server goes away for good after it was added.
    with hub.sessions() as s, s.begin():
        from mailhub.storage.models import Account

        acct = s.get(Account, ids[3])
        assert acct is not None
        acct.config = {**acct.config, "imap_port": 1, "timeout": 2.0}

    results = await hub.engine.sync_all_once()
    assert [results[i] for i in ids[:3]] == [True, True, True]
    assert isinstance(results[ids[3]], ProviderUnavailable)
    for i in ids[:3]:
        assert len(hub.messages(i)) == 1
    st = hub.accounts.status(ids[3])
    assert st.state == "error" and st.last_error and st.last_error_at is not None

    # The failing worker keeps retrying with back-off instead of dying.
    worker = hub.worker(ids[3])
    task = asyncio.create_task(worker.run())
    for _ in range(200):
        await asyncio.sleep(0.02)
        if len(hub.sleeps.calls) >= 2:
            break
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert hub.sleeps.calls[:2] == [30.0, 30.0]
    greenmail.append(boxes[0], make_raw("still syncing"), when=hub.clock.now())
    await hub.sync(ids[0])
    assert len(hub.messages(ids[0])) == 2


class NoIdle(ImapSmtpProvider):
    def _open(self) -> imaplib.IMAP4:
        conn = super()._open()
        self.capabilities = self.capabilities - {"IDLE"}
        return conn


async def test_t_sync_12_connection_cap_and_idle(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    for i in range(6):
        greenmail.append(box, make_raw(f"m{i}"), when=hub.clock.now())
    a = await add(hub, box)
    await hub.sync(a)
    provider = hub.providers[a][-1]
    assert isinstance(provider, ImapSmtpProvider) and "IDLE" in provider.capabilities
    provider.idle_chunk = 5.0

    inbox = RemoteFolder("INBOX", "INBOX", "inbox")
    watcher = provider.watch(inbox)
    hint = asyncio.create_task(anext(watcher))  # holds one connection in IDLE
    await asyncio.sleep(0.5)
    msgs = hub.messages(a)
    # Parallel work while IDLE is open: bodies and a sync pass all share the other slot.
    await asyncio.gather(*(provider.fetch_body("INBOX", m.remote_id) for m in msgs), hub.sync(a))
    assert provider.pool.max_live <= 2

    greenmail.deliver(box.email, make_raw("wake up", to=box.email))
    got = await asyncio.wait_for(hint, 10)
    assert got.folder == "INBOX"
    await watcher.aclose()
    assert provider.pool.max_live <= 2


async def test_t_sync_12_polls_every_30s_without_idle(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    provider = NoIdle(box.config(), box.password, sleeper=hub.sleeps)
    try:
        await provider.connect()
        assert "IDLE" not in provider.capabilities
        watcher = provider.watch(RemoteFolder("INBOX", "INBOX", "inbox"))
        await anext(watcher)
        await anext(watcher)
        assert hub.sleeps.calls == [30.0, 30.0]
        await watcher.aclose()
    finally:
        await provider.close()


async def test_close_interrupts_idle_promptly(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    provider = ImapSmtpProvider(box.config(), box.password)  # default 25-minute IDLE rounds
    await provider.connect()
    watcher = provider.watch(RemoteFolder("INBOX", "INBOX", "inbox"))
    pending = asyncio.ensure_future(anext(watcher))
    await asyncio.sleep(0.5)
    t0 = asyncio.get_running_loop().time()
    await provider.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(pending, 5)
    assert asyncio.get_running_loop().time() - t0 < 5
    assert provider.pool._all == set()
