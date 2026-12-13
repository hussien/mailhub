"""Sprint 2 integration fixes found while merging the feature groups.

* A send cut off mid-flight (worker cancelled by pause) must look in Sent before sending
  again, even without a process restart (T-OUT-03 / T-OUT-04).
* A sync pass must not overwrite a local read/flag change that is still in the outbox.
* Queuing outbox work wakes the account's worker at once instead of waiting for the poll.
"""

from __future__ import annotations

import asyncio
import base64

import pytest
from sqlalchemy import select

from mailhub.domain.compose import Draft
from mailhub.providers.base import OutgoingMessage
from mailhub.storage.models import AccountState, OperationStatus, PendingOperation
from tests.fixtures.mail import make_raw
from tests.fixtures.send import send_now
from tests.greenmail import GreenMail
from tests.integration.conftest import Hub
from tests.integration.test_s1_accounts import add

pytestmark = pytest.mark.integration


def ops(hub: Hub) -> list[PendingOperation]:
    with hub.sessions() as s:
        return list(s.scalars(select(PendingOperation).order_by(PendingOperation.id)).all())


async def test_t_out_03_send_cut_off_mid_flight_is_not_sent_twice(
    hub: Hub, greenmail: GreenMail
) -> None:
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

    # The worker marked the row in flight and SMTP delivered it, then the worker was cancelled
    # (account paused) before it could record "done". No restart, so recover() never runs.
    with hub.sessions() as s, s.begin():
        row = s.get(PendingOperation, op.id)
        assert row is not None
        row.status = OperationStatus.IN_FLIGHT
    provider = hub.worker(a)._provider()
    await provider.send(
        OutgoingMessage(
            base64.b64decode(op.payload["raw"]),
            sender.email,
            (rcpt.email,),
            op.payload["message_id"],
        )
    )

    await hub.outbox.replay(a, provider)
    assert ops(hub)[0].status is OperationStatus.DONE
    assert greenmail.count(rcpt) == 1


async def test_t_sync_local_read_change_survives_sync_before_replay(
    hub: Hub, greenmail: GreenMail
) -> None:
    box = greenmail.new_mailbox()
    greenmail.append(box, make_raw("to read"), when=hub.clock.now())
    greenmail.append(box, make_raw("to flag"), when=hub.clock.now())
    a = await add(hub, box)
    await hub.sync(a)
    by_subject = {m.subject: m.id for m in hub.messages(a)}

    hub.actions.set_state([by_subject["to read"]], "mark_read")
    hub.actions.set_state([by_subject["to flag"]], "flag")

    # One pass: folders are fetched (server still says unread/unflagged), then the outbox runs.
    await hub.sync(a)
    state = {m.subject: (m.is_read, m.is_flagged) for m in hub.messages(a)}
    assert state == {"to read": (True, False), "to flag": (False, True)}
    assert all(o.status is OperationStatus.DONE for o in ops(hub))

    # The server now agrees, and later passes apply server changes as usual again.
    with greenmail.imap(box) as c:
        c.select("INBOX")
        c.store("1:*", "-FLAGS", "(\\Seen \\Flagged)")
    await hub.sync(a)
    state = {m.subject: (m.is_read, m.is_flagged) for m in hub.messages(a)}
    assert state == {"to read": (False, False), "to flag": (False, False)}


async def test_t_out_queued_send_wakes_worker_without_waiting_for_poll(
    hub: Hub, greenmail: GreenMail
) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    kicked: list[int] = []

    def on_queued(account_id: int) -> None:
        kicked.append(account_id)
        hub.engine.kick(account_id)

    hub.actions._on_queued = on_queued
    hub.engine.start(a)
    for _ in range(200):
        if hub.account(a).state is AccountState.IDLE:  # type: ignore[union-attr]
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)  # the worker is now waiting on its 300 s poll

    send_now(
        hub.actions,
        hub.sessions,
        hub.clock,
        a,
        Draft(from_addr=sender.email, to=[rcpt.email], subject="now", text="x"),
    )
    assert kicked == [a]
    for _ in range(200):
        if ops(hub)[0].status is OperationStatus.DONE:
            break
        await asyncio.sleep(0.05)
    assert greenmail.count(rcpt) == 1
    assert ops(hub)[0].status is OperationStatus.DONE


async def test_mail_actions_report_queued_accounts_once_per_account(
    hub: Hub, greenmail: GreenMail
) -> None:
    b1, b2 = greenmail.new_mailbox(), greenmail.new_mailbox()
    for b in (b1, b2):
        for i in range(2):
            greenmail.append(b, make_raw(f"m{i}"), when=hub.clock.now())
    a1, a2 = await add(hub, b1), await add(hub, b2)
    await hub.sync(a1)
    await hub.sync(a2)
    kicked: list[int] = []
    hub.actions._on_queued = kicked.append

    ids = [m.id for m in hub.messages()]
    hub.actions.bulk(ids, "mark_read")
    assert kicked == [a1, a2]
    kicked.clear()
    hub.actions.bulk(ids, "mark_read")  # nothing changes, nothing queued
    assert kicked == []


async def test_t_acc_03_new_accounts_get_distinct_default_colors(
    hub: Hub, greenmail: GreenMail
) -> None:
    from mailhub.services.accounts import ACCOUNT_PALETTE

    assert hub.accounts.suggested_color() == ACCOUNT_PALETTE[0]
    ids = [await add(hub, greenmail.new_mailbox()) for _ in range(3)]
    colors = [hub.account(i).color for i in ids]  # type: ignore[union-attr]
    assert colors == list(ACCOUNT_PALETTE[:3])
    assert hub.accounts.suggested_color() == ACCOUNT_PALETTE[3]
    # A colour the user picks is kept, and is then skipped for the next suggestion.
    box = greenmail.new_mailbox()
    picked = await hub.accounts.add_imap_account(
        box.config(), box.password, color=ACCOUNT_PALETTE[3], start_sync=False
    )
    assert hub.account(picked).color == ACCOUNT_PALETTE[3]  # type: ignore[union-attr]
    assert hub.accounts.suggested_color() == ACCOUNT_PALETTE[4]
