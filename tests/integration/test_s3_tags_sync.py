"""Sprint 3 tags against a real IMAP server (GreenMail): T-TAG-05.

Tags are local and sit on message rows. When the server changes UIDVALIDITY, sync keeps the
row (rematched by Message-ID). When rows are removed and the message shows up again (folder
gone for a pass and recreated, message moved by another client), the tags are re-attached by
Message-ID within the same account: none lost, none duplicated, none leaked to other accounts.
"""

from __future__ import annotations

import asyncio
from collections import Counter

import pytest
from sqlalchemy import func, select

from mailhub.services.tags import TagService
from mailhub.storage.models import Message, MessageTag, Tag, TagRetained
from tests.fixtures.mail import make_raw
from tests.greenmail import GreenMail
from tests.integration.conftest import Hub
from tests.integration.test_s1_accounts import add
from tests.integration.test_s1_sync import _uidvalidity, folder

pytestmark = pytest.mark.integration


def tags_by_msgid(hub: Hub, account_id: int) -> Counter[tuple[str, str]]:
    """(Message-ID, tag name) -> how many rows of the account carry that pair."""
    with hub.sessions() as s:
        rows = s.execute(
            select(Message.message_id_header, Tag.name)
            .join(MessageTag, MessageTag.message_id == Message.id)
            .join(Tag, Tag.id == MessageTag.tag_id)
            .where(Message.account_id == account_id)
        ).all()
    return Counter((m, t) for m, t in rows)


def ids_by_msgid(hub: Hub, account_id: int, folder_id: int) -> dict[str, int]:
    return {m.message_id_header: m.id for m in hub.messages(account_id) if m.folder_id == folder_id}


def parked(hub: Hub) -> int:
    with hub.sessions() as s:
        return int(s.scalar(select(func.count()).select_from(TagRetained)) or 0)


async def test_t_tag_05_tags_survive_uidvalidity_change_and_folder_recreate(
    hub: Hub, greenmail: GreenMail
) -> None:
    box, other_box = greenmail.new_mailbox(), greenmail.new_mailbox()
    msgids = [f"<tag05-{i}@test.local>" for i in range(4)]
    raws = [make_raw(f"p{i}", msgid=mid) for i, mid in enumerate(msgids)]
    for r in raws:
        greenmail.append(box, r, folder="Projects", when=hub.clock.now())
        greenmail.append(other_box, r, folder="Projects", when=hub.clock.now())
    a = await add(hub, box)
    b = await add(hub, other_box)  # same Message-IDs in another account: must stay untagged
    await hub.sync(a)
    await hub.sync(b)
    pid = folder(hub, a, "Projects").id
    before = ids_by_msgid(hub, a, pid)
    assert len(before) == 4

    svc = TagService(hub.sessions, hub.clock)
    urgent, invoice = svc.create("Urgent").id, svc.create("Invoice").id
    svc.tag_messages([before[msgids[0]], before[msgids[1]]], urgent)
    svc.tag_messages([before[msgids[1]], before[msgids[2]]], invoice)
    expected = Counter(
        {
            (msgids[0], "Urgent"): 1,
            (msgids[1], "Urgent"): 1,
            (msgids[1], "Invoice"): 1,
            (msgids[2], "Invoice"): 1,
        }
    )
    assert tags_by_msgid(hub, a) == expected

    # 1) UIDVALIDITY changes (folder deleted and recreated with the same messages between two
    #    syncs): same local rows, same tags.
    v1 = _uidvalidity(greenmail, box, "Projects")
    with greenmail.imap(box) as c:
        c.delete('"Projects"')
    await asyncio.sleep(1.1)  # GreenMail derives UIDVALIDITY from the clock
    for r in raws:
        greenmail.append(box, r, folder="Projects", when=hub.clock.now())
    assert _uidvalidity(greenmail, box, "Projects") != v1
    await hub.sync(a)
    assert ids_by_msgid(hub, a, pid) == before
    assert tags_by_msgid(hub, a) == expected

    # 2) The folder is gone for a whole sync pass (rows removed), then comes back with new
    #    UIDs: new rows, tags re-attached by Message-ID, nothing duplicated.
    with greenmail.imap(box) as c:
        c.delete('"Projects"')
    await hub.sync(a)
    assert folder(hub, a, "Projects").gone is True
    assert not ids_by_msgid(hub, a, pid)
    assert tags_by_msgid(hub, a) == Counter()
    assert parked(hub) == 4
    await asyncio.sleep(1.1)
    for r in raws:
        greenmail.append(box, r, folder="Projects", when=hub.clock.now())
    await hub.sync(a)
    after = ids_by_msgid(hub, a, pid)
    assert set(after) == set(msgids) and set(after.values()).isdisjoint(before.values())
    assert tags_by_msgid(hub, a) == expected
    assert parked(hub) == 0
    await hub.sync(a)  # a further pass changes nothing
    assert tags_by_msgid(hub, a) == expected

    # 3) Another client moves a tagged message to Archive: the tag follows it.
    with greenmail.imap(box) as c:
        c.create('"Archive"')
        c.select('"Projects"')
        _, data = c.uid("SEARCH", "HEADER", "Message-ID", msgids[1])
        uid = data[0].split()[0]
        assert c.uid("COPY", uid, '"Archive"')[0] == "OK"
        c.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
        c.expunge()
    await hub.sync(a)
    await hub.sync(a)
    arch = ids_by_msgid(hub, a, folder(hub, a, "Archive").id)
    assert set(arch) == {msgids[1]}
    assert msgids[1] not in ids_by_msgid(hub, a, pid)
    assert {t.name for t in svc.tags_for([arch[msgids[1]]])[arch[msgids[1]]]} == {
        "Urgent",
        "Invoice",
    }
    assert tags_by_msgid(hub, a) == expected
    assert parked(hub) == 0

    # The other account's copies of the same messages never got a tag.
    assert tags_by_msgid(hub, b) == Counter()
    assert svc.usage(urgent) == 2 and svc.usage(invoice) == 2
