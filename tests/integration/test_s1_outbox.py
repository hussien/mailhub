"""Sprint 1 outbox and sending tests: T-OUT-01, T-OUT-03, T-OUT-05, T-MAIL-05, T-MAIL-07."""

from __future__ import annotations

from datetime import timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from typing import Any

import pytest
from sqlalchemy import select

from mailhub.domain.compose import Draft, InlineImage, OutgoingAttachment
from mailhub.domain.errors import Rejected
from mailhub.storage.models import Folder, Message, OperationStatus, PendingOperation
from tests.fixtures.corpus import PDF_MIN, PNG_1PX
from tests.fixtures.mail import make_raw
from tests.fixtures.send import send_now
from tests.greenmail import GreenMail
from tests.integration.conftest import Hub
from tests.integration.test_s1_accounts import Spy, add

pytestmark = pytest.mark.integration


def ops(hub: Hub) -> list[PendingOperation]:
    with hub.sessions() as s:
        return list(s.scalars(select(PendingOperation).order_by(PendingOperation.id)).all())


def msg(hub: Hub, message_id: int) -> Message:
    with hub.sessions() as s:
        m = s.get(Message, message_id)
        assert m is not None
        return m


def folder_id(hub: Hub, account_id: int, name: str) -> int:
    with hub.sessions() as s:
        f = s.scalar(
            select(Folder.id).where(Folder.account_id == account_id, Folder.remote_id == name)
        )
        assert f is not None
        return f


async def test_t_out_01_rejected_move_rolls_back(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    greenmail.append(box, make_raw("keep me"), when=hub.clock.now())
    greenmail.append(box, make_raw("x"), folder="Archive", when=hub.clock.now())
    a = await add(hub, box)
    await hub.sync(a)
    m = next(x for x in hub.messages(a) if x.subject == "keep me")
    archive = folder_id(hub, a, "Archive")
    with greenmail.imap(box) as c:  # target vanishes on the server before replay
        c.delete('"Archive"')

    hub.actions.move([m.id], archive)
    moved = msg(hub, m.id)
    assert moved.folder_id == archive  # optimistic: the UI shows it moved at once
    await hub.outbox.replay(a, hub.worker(a)._provider())

    back = msg(hub, m.id)
    assert (back.folder_id, back.remote_id) == (m.folder_id, m.remote_id)
    assert ops(hub)[-1].status is OperationStatus.FAILED
    assert "op.failed" in hub.bus.kinds()
    assert hub.count("SELECT count(*) FROM notification WHERE kind='move.failed'") == 1


async def test_t_out_01_rejected_flag_rolls_back(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    greenmail.append(box, make_raw("f"), when=hub.clock.now())
    a = await add(hub, box)
    await hub.sync(a)
    m = hub.messages(a)[0]

    class RejectApply(Spy):
        async def apply(self, op: Any) -> None:
            raise Rejected("NO permission denied")

    hub.actions.set_state([m.id], "flag")
    assert msg(hub, m.id).is_flagged is True
    await hub.outbox.replay(a, RejectApply(hub.worker(a)._provider()))
    assert msg(hub, m.id).is_flagged is False
    assert hub.count("SELECT count(*) FROM notification WHERE kind='flag.failed'") == 1


async def test_t_out_03_crash_after_smtp_accept(hub: Hub, greenmail: GreenMail) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    await hub.sync(a)
    send_now(
        hub.actions,
        hub.sessions,
        hub.clock,
        a,
        Draft(from_addr=sender.email, to=[rcpt.email], subject="once", text="hi"),
    )
    op = ops(hub)[0]

    # Process is killed after SMTP said 250 and the Sent copy was saved, before "done".
    with hub.sessions() as s, s.begin():
        row = s.get(PendingOperation, op.id)
        assert row is not None
        row.status = OperationStatus.IN_FLIGHT
    provider = hub.worker(a)._provider()
    import base64

    from mailhub.providers.base import OutgoingMessage
    from mailhub.sync.outbox import Outbox

    await provider.send(
        OutgoingMessage(
            base64.b64decode(op.payload["raw"]),
            sender.email,
            (rcpt.email,),
            op.payload["message_id"],
        )
    )

    # Restart: a new outbox recovers in-flight rows and replays.
    fresh = Outbox(hub.sessions, hub.clock, hub.bus)
    assert fresh.recover() == 1
    await fresh.replay(a, provider)
    assert ops(hub)[0].status is OperationStatus.DONE
    assert greenmail.count(rcpt) == 1  # exactly one copy delivered


async def test_t_out_05_offline_replay_in_order(hub: Hub, greenmail: GreenMail) -> None:
    box, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    for i in range(3):
        greenmail.append(box, make_raw(f"m{i}"), when=hub.clock.now() - timedelta(minutes=i))
    greenmail.append(box, make_raw("z"), folder="Archive", when=hub.clock.now())
    a = await add(hub, box)
    await hub.sync(a)
    m0, m1, _ = [x for x in hub.messages(a) if x.subject.startswith("m")]
    online = hub.worker(a)._provider()

    # Network drops. User sends, moves and flags while offline.
    from mailhub.providers.imap_smtp.adapter import ImapSmtpProvider

    offline = ImapSmtpProvider(box.config(imap_port=1, smtp_port=1, timeout=1.0), box.password)
    send_now(
        hub.actions,
        hub.sessions,
        hub.clock,
        a,
        Draft(from_addr=box.email, to=[rcpt.email], subject="offline", text="q"),
    )
    hub.actions.move([m0.id], folder_id(hub, a, "Archive"))
    hub.actions.set_state([m1.id], "flag")
    assert await hub.outbox.replay(a, offline) == 0
    rows = ops(hub)
    assert [r.status for r in rows] == [OperationStatus.QUEUED] * 3
    assert rows[0].attempts == 1 and rows[0].next_attempt_at is not None

    # The app crashes with the first row in flight, then restarts after the network returns.
    with hub.sessions() as s, s.begin():
        r = s.get(PendingOperation, rows[0].id)
        assert r is not None
        r.status = OperationStatus.IN_FLIGHT
    hub.outbox.recover()
    hub.clock.advance(timedelta(minutes=1))

    order: list[str] = []

    class Recorder(Spy):
        async def send(self, m: Any) -> None:
            order.append("send")
            await self.inner.send(m)

        async def apply(self, op: Any) -> None:
            order.append(op.kind)
            await self.inner.apply(op)

    assert await hub.outbox.replay(a, Recorder(online)) == 3
    assert order == ["send", "move", "flag"]
    assert all(r.status is OperationStatus.DONE for r in ops(hub))
    assert greenmail.count(rcpt) == 1
    await hub.sync(a)
    archived = [x for x in hub.messages(a) if x.folder_id == folder_id(hub, a, "Archive")]
    assert {x.subject for x in archived} == {"z", "m0"}
    assert archived[[x.subject for x in archived].index("m0")].id == m0.id  # same local row
    assert msg(hub, m1.id).is_flagged is True


async def test_t_mail_05_send_failure_queues_on_same_account(
    hub: Hub, greenmail: GreenMail
) -> None:
    a_box, b_box, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox(), greenmail.new_mailbox()
    a, b = await add(hub, a_box), await add(hub, b_box)
    hub.wrap[b] = Spy
    await hub.sync(b)
    b_spy = hub.providers[b][-1]
    # Account A's SMTP server is down.
    with hub.sessions() as s, s.begin():
        from mailhub.storage.models import Account

        acct = s.get(Account, a)
        assert acct is not None
        acct.config = {**acct.config, "smtp_port": 1, "timeout": 1.0}
    send_now(
        hub.actions,
        hub.sessions,
        hub.clock,
        a,
        Draft(from_addr=a_box.email, to=[rcpt.email], subject="s", text="t"),
    )
    calls_b = len(b_spy.calls)  # type: ignore[attr-defined]

    await hub.sync(a)  # sync works (IMAP fine); the send waits for retry
    st = hub.accounts.status(a)
    assert st.pending_operations == 1
    row = ops(hub)[0]
    assert row.status is OperationStatus.QUEUED and row.attempts == 1
    assert row.next_attempt_at == hub.clock.now() + timedelta(seconds=30)
    assert len(b_spy.calls) == calls_b  # type: ignore[attr-defined]  # never another account
    assert greenmail.count(rcpt) == 0


async def test_t_mail_07_inline_images_and_attachments(hub: Hub, greenmail: GreenMail) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    html = '<p>Result:</p><img src="cid:fig1@mailhub"><p>Thanks</p>'
    send_now(
        hub.actions,
        hub.sessions,
        hub.clock,
        a,
        Draft(
            from_addr=sender.email,
            to=[rcpt.email],
            subject="Figures",
            text="Result attached",
            html=html,
            inline_images=[InlineImage("fig1@mailhub", "image/png", PNG_1PX)],
            attachments=[
                OutgoingAttachment("paper.pdf", "application/pdf", PDF_MIN),
                OutgoingAttachment("data.csv", "text/csv", b"a,b\n1,2\n"),
            ],
        ),
    )
    await hub.outbox.replay(a, hub.worker(a)._provider())

    (raw,) = greenmail.fetch_all(rcpt)
    m = message_from_bytes(raw, policy=policy.default)
    assert isinstance(m, EmailMessage)
    related = [p for p in m.walk() if p.get_content_type() == "multipart/related"]
    assert len(related) == 1
    img = next(p for p in related[0].walk() if p.get_content_type() == "image/png")
    assert img["Content-ID"] == "<fig1@mailhub>"
    assert img.get_payload(decode=True) == PNG_1PX
    html_part = next(p for p in related[0].walk() if p.get_content_type() == "text/html")
    assert 'src="cid:fig1@mailhub"' in html_part.get_content()
    atts = {p.get_filename(): p.get_payload(decode=True) for p in m.iter_attachments()}
    assert atts == {"paper.pdf": PDF_MIN, "data.csv": b"a,b\n1,2\n"}
    # A copy was saved to the sender's Sent folder.
    assert greenmail.count(sender, "Sent") == 1
