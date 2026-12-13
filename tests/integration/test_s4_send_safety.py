"""Send safety (Sprint 4): nothing is sent without the user's Send action (T-SAFE-*).

Undo window, restart and crash cases, injected outbox rows, sending disabled, automation that
calls the services directly, worker kicks, double clicks. Real SMTP/IMAP through GreenMail.
"""

from __future__ import annotations

import asyncio
import base64
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from mailhub.domain.activity import ACCOUNT_WIDTH, LABEL_WIDTH
from mailhub.domain.compose import Draft
from mailhub.domain.errors import NotFound
from mailhub.domain.scope import AccountScope
from mailhub.domain.send_safety import (
    ConfirmationRequired,
    SendingDisabled,
    SendIntent,
    SendNotAuthorized,
)
from mailhub.providers.base import OutgoingMessage
from mailhub.services.activity import ActivityLog
from mailhub.services.compose import ComposeService, DraftChanges
from mailhub.services.mail_actions import TooLateToUndo
from mailhub.services.send_safety import AuditFilters, SendSafetyService
from mailhub.storage.models import (
    AccountState,
    Notification,
    OperationStatus,
    PendingOperation,
    SendAudit,
    SendStatus,
)
from mailhub.sync.outbox import Outbox, enqueue, send_payload
from tests.fixtures.send import send_confirmed, set_undo_seconds, user_click
from tests.greenmail import GreenMail, Mailbox
from tests.integration.conftest import Hub
from tests.integration.test_s1_accounts import add

pytestmark = pytest.mark.integration


def label_of(line: str) -> str:
    start = 22 + ACCOUNT_WIDTH + 2
    return line[start : start + LABEL_WIDTH].strip()


def ops(hub: Hub) -> list[PendingOperation]:
    with hub.sessions() as s:
        return list(s.scalars(select(PendingOperation).order_by(PendingOperation.id)).all())


def audits(hub: Hub) -> list[SendAudit]:
    with hub.sessions() as s:
        return list(s.scalars(select(SendAudit).order_by(SendAudit.id)).all())


def notices(hub: Hub, kind: str) -> list[str]:
    with hub.sessions() as s:
        return list(s.scalars(select(Notification.message).where(Notification.kind == kind)))


def compose(hub: Hub) -> ComposeService:
    return ComposeService(hub.sessions, hub.clock, hub.actions)


async def draft_to(hub: Hub, account_id: int, rcpt: Mailbox, subject: str = "Hello") -> int:
    svc = compose(hub)
    d = svc.new_draft(account_id)
    svc.update(d.id, 1, DraftChanges(to=[rcpt.email], subject=subject, body_text="Hi there"))
    return d.id


async def replay(hub: Hub, account_id: int, outbox: Outbox | None = None) -> int:
    return await (outbox or hub.outbox).replay(account_id, hub.worker(account_id)._provider())


async def test_t_safe_01_waits_for_the_undo_window_then_sends_once(
    hub: Hub, greenmail: GreenMail
) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    result = send_confirmed(compose(hub), await draft_to(hub, a, rcpt))
    assert result.status == "queued" and result.undo_seconds == 10 and result.can_undo
    (op,) = ops(hub)
    assert op.not_before == hub.clock.now() + timedelta(seconds=10)
    assert hub.outbox.next_wake(a) == op.not_before

    hub.clock.advance(timedelta(seconds=9))
    assert await replay(hub, a) == 0  # still inside the window: never early
    assert greenmail.count(rcpt) == 0
    hub.clock.advance(timedelta(seconds=1))
    assert hub.outbox.next_wake(a) is None
    assert await replay(hub, a) == 1
    assert await replay(hub, a) == 0
    assert greenmail.count(rcpt) == 1
    (audit,) = audits(hub)
    assert audit.status is SendStatus.SENT and audit.trigger == "user click"
    assert [h["status"] for h in audit.history] == ["queued", "sent"]
    assert "send.sent" in hub.bus.kinds()
    state = compose(hub).send_state(result.draft_id)
    assert state is not None and state.status == "sent"


async def test_t_safe_01_undo_reopens_the_draft_unchanged(hub: Hub, greenmail: GreenMail) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    svc = compose(hub)
    draft_id = await draft_to(hub, a, rcpt, "Keep me")
    before = svc.get(draft_id)
    send_confirmed(svc, draft_id)
    assert svc.get(draft_id).sent

    back = svc.undo_send(draft_id)
    assert not back.sent
    assert (back.version, back.to, back.subject, back.body_text, back.body_html) == (
        before.version,
        before.to,
        before.subject,
        before.body_text,
        before.body_html,
    )
    assert ops(hub) == [] and svc.send_state(draft_id) is None
    assert svc.undo_send(draft_id).id == draft_id  # a second click changes nothing
    (audit,) = audits(hub)
    assert audit.status is SendStatus.UNDONE
    hub.clock.advance(timedelta(minutes=1))
    await replay(hub, a)
    assert greenmail.count(rcpt) == 0

    # The draft can be sent again later: a new Message-ID, a new audit row.
    result = send_confirmed(svc, draft_id)
    hub.clock.advance(timedelta(seconds=10))
    await replay(hub, a)
    assert greenmail.count(rcpt) == 1
    assert len(audits(hub)) == 2 and result.message_id != audit.message_id


async def test_t_safe_01_undo_after_the_delay_is_too_late(hub: Hub, greenmail: GreenMail) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    svc = compose(hub)
    draft_id = await draft_to(hub, a, rcpt)
    send_confirmed(svc, draft_id)
    hub.clock.advance(timedelta(seconds=10))
    await replay(hub, a)
    with pytest.raises(TooLateToUndo, match="already sent"):
        svc.undo_send(draft_id)
    assert svc.get(draft_id).sent and greenmail.count(rcpt) == 1

    # In flight (claimed by the worker) is too late as well.
    d2 = await draft_to(hub, a, rcpt)
    send_confirmed(svc, d2)
    with hub.sessions() as s, s.begin():
        row = s.scalars(select(PendingOperation).order_by(PendingOperation.id.desc())).first()
        assert row is not None
        row.status = OperationStatus.IN_FLIGHT
    with pytest.raises(TooLateToUndo, match="being sent"):
        svc.undo_send(d2)
    with hub.sessions() as s, s.begin():
        row = s.scalars(select(PendingOperation).order_by(PendingOperation.id.desc())).first()
        assert row is not None
        row.status = OperationStatus.FAILED
    with pytest.raises(TooLateToUndo, match="failed"):
        svc.undo_send(d2)


async def test_t_safe_06_restart_inside_the_undo_window_still_waits_and_can_undo(
    hub: Hub, greenmail: GreenMail
) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    svc = compose(hub)
    d1, d2 = await draft_to(hub, a, rcpt, "one"), await draft_to(hub, a, rcpt, "two")
    send_confirmed(svc, d1)
    send_confirmed(svc, d2)
    hub.clock.advance(timedelta(seconds=3))

    fresh = Outbox(hub.sessions, hub.clock, hub.bus)  # the app restarted
    assert fresh.recover() == 0
    assert await replay(hub, a, fresh) == 0
    assert greenmail.count(rcpt) == 0
    svc.undo_send(d1)  # still undoable after the restart
    hub.clock.advance(timedelta(seconds=7))
    assert await replay(hub, a, fresh) == 1
    (raw,) = greenmail.fetch_all(rcpt)
    assert b"Subject: two" in raw


async def test_t_safe_06_crash_after_the_delay_sends_once(hub: Hub, greenmail: GreenMail) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    send_confirmed(compose(hub), await draft_to(hub, a, rcpt))
    hub.clock.advance(timedelta(seconds=10))
    (op,) = ops(hub)
    # The worker claimed it and SMTP delivered it, then the process died before "done".
    with hub.sessions() as s, s.begin():
        row = s.get(PendingOperation, op.id)
        assert row is not None
        row.status = OperationStatus.IN_FLIGHT
    provider = hub.worker(a)._provider()
    p = op.payload
    await provider.send(
        OutgoingMessage(base64.b64decode(p["raw"]), sender.email, (rcpt.email,), p["message_id"])
    )
    fresh = Outbox(hub.sessions, hub.clock, hub.bus)
    assert fresh.recover() == 1
    await replay(hub, a, fresh)
    assert ops(hub)[0].status is OperationStatus.DONE
    assert greenmail.count(rcpt) == 1
    assert audits(hub)[0].status is SendStatus.SENT


def _inject(hub: Hub, account_id: int, sender: Mailbox, rcpt: Mailbox, **extra: Any) -> int:
    """An outbox send row written by something other than the user's Send (a bug, a rule)."""
    raw = (
        f"From: {sender.email}\r\nTo: {rcpt.email}\r\nSubject: sneaky\r\n"
        "Message-ID: <sneaky@x>\r\n\r\nhi\r\n"
    ).encode()
    with hub.sessions() as s, s.begin():
        op = enqueue(
            s,
            account_id=account_id,
            kind="send",
            now=hub.clock.now(),
            payload=send_payload(raw, sender.email, [rcpt.email], "<sneaky@x>"),
            **extra,
        )
        assert op is not None
        return op.id


async def test_t_safe_05_injected_send_without_user_action_is_refused_with_alert(
    hub: Hub, greenmail: GreenMail
) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    no_token = _inject(hub, a, sender, rcpt)
    assert await replay(hub, a) == 0
    assert greenmail.count(rcpt) == 0
    row = next(o for o in ops(hub) if o.id == no_token)
    assert row.status is OperationStatus.FAILED and "no valid user action" in (row.last_error or "")
    assert len(notices(hub, "send.alert")) == 1
    assert "send.alert" in hub.bus.kinds()
    (audit,) = audits(hub)
    assert audit.status is SendStatus.REFUSED and audit.trigger.startswith("unknown")
    assert audit.to_addrs == [rcpt.email]

    # A forged token (no audit row), or a real token of another message: refused as well.
    _inject(hub, a, sender, rcpt, idempotency_key="k2", intent_token="forged" * 4)
    good = send_confirmed(compose(hub), await draft_to(hub, a, rcpt))
    (real,) = [x for x in audits(hub) if x.message_id == good.message_id]
    _inject(hub, a, sender, rcpt, idempotency_key="k3", intent_token=real.intent_token)
    await replay(hub, a)
    assert len(notices(hub, "send.alert")) == 3
    hub.clock.advance(timedelta(seconds=10))
    assert await replay(hub, a) == 1  # the user's own send still goes out
    (raw,) = greenmail.fetch_all(rcpt)
    assert b"sneaky" not in raw


async def test_t_safe_03_automation_cannot_send_without_the_users_action(
    hub: Hub, greenmail: GreenMail
) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    draft = Draft(from_addr=sender.email, to=[rcpt.email], subject="auto", text="x")
    for bad in (None, "click", object()):
        with pytest.raises(SendNotAuthorized):
            hub.actions.send(a, draft, bad)  # type: ignore[arg-type]
    svc = compose(hub)
    draft_id = await draft_to(hub, a, rcpt)
    with pytest.raises(SendNotAuthorized):
        svc.send(draft_id, None)  # type: ignore[arg-type]
    stale = SendIntent(
        token=secrets.token_urlsafe(24),
        origin="compose",
        issued_at=hub.clock.now() - timedelta(minutes=6),
    )
    with pytest.raises(SendNotAuthorized, match="too old"):
        svc.send(draft_id, stale)
    once = user_click(hub.clock)
    hub.actions.send(a, draft, once)
    other = Draft(from_addr=sender.email, to=[rcpt.email], subject="again", text="y")
    with pytest.raises(SendNotAuthorized, match="already used"):
        hub.actions.send(a, other, once)  # a kept intent cannot be replayed for another mail
    assert len(ops(hub)) == 1
    assert svc.get(draft_id).sent is False


async def test_t_safe_04_sending_disabled_holds_queued_mail_then_sends_once(
    hub: Hub, greenmail: GreenMail
) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    kicked: list[int] = []
    safety = SendSafetyService(hub.sessions, hub.clock, bus=hub.bus, kick=kicked.append)
    send_confirmed(compose(hub), await draft_to(hub, a, rcpt))
    safety.set_disabled(True)
    hub.clock.advance(timedelta(seconds=10))
    for _ in range(3):
        assert await replay(hub, a) == 0
    assert greenmail.count(rcpt) == 0
    assert len(notices(hub, "send.held")) == 1  # told once, not on every pass
    assert audits(hub)[0].status is SendStatus.HELD
    assert safety.held(AccountScope.all()) == 1
    assert hub.outbox.next_wake(a) is None  # no busy waiting while held

    # New sends are refused while sending is off (nothing queued, the attempt is audited).
    svc = compose(hub)
    d2 = await draft_to(hub, a, rcpt, "blocked")
    with pytest.raises(SendingDisabled, match="all accounts"):
        svc.send(d2, user_click(hub.clock))
    assert svc.get(d2).sent is False and len(ops(hub)) == 1
    assert audits(hub)[-1].status is SendStatus.REFUSED

    safety.set_disabled(False)
    assert kicked == [a]  # the worker is woken to send the held mail
    assert await replay(hub, a) == 1
    assert await replay(hub, a) == 0
    assert greenmail.count(rcpt) == 1
    statuses = [h["status"] for h in audits(hub)[0].history]
    assert statuses == ["queued", "held", "queued", "sent"]


async def test_t_safe_04_per_account_switch(hub: Hub, greenmail: GreenMail) -> None:
    b1, b2, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox(), greenmail.new_mailbox()
    a1, a2 = await add(hub, b1), await add(hub, b2)
    safety = SendSafetyService(hub.sessions, hub.clock)
    safety.set_account_disabled(a1, True)
    assert safety.settings().blocked(a1) and not safety.settings().blocked(a2)
    svc = compose(hub)
    with pytest.raises(SendingDisabled, match="this account"):
        svc.send(await draft_to(hub, a1, rcpt), user_click(hub.clock))
    send_confirmed(svc, await draft_to(hub, a2, rcpt))
    assert [o.account_id for o in ops(hub)] == [a2]
    with pytest.raises(NotFound):
        safety.set_account_disabled(9999, True)
    safety.set_account_disabled(a1, False)
    assert safety.settings().disabled_accounts == frozenset()
    entries = safety.audit(AccountScope.of(a1))
    assert [e.status for e in entries] == ["refused"]
    assert safety.audit(AccountScope.all(), AuditFilters(status="queued"))[0].account_id == a2
    assert safety.audit(AccountScope.all(), AuditFilters(text=rcpt.email[:6]))
    assert safety.audit(AccountScope.all(), AuditFilters(text="nothing-like-this")) == []


async def test_t_safe_06_worker_kicks_never_bypass_the_delay(
    hub: Hub, greenmail: GreenMail
) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    hub.actions._on_queued = hub.engine.kick
    hub.engine.start(a)
    for _ in range(200):
        if hub.account(a).state is AccountState.IDLE:  # type: ignore[union-attr]
            break
        await asyncio.sleep(0.05)
    send_confirmed(compose(hub), await draft_to(hub, a, rcpt))
    for _ in range(5):  # other activity wakes the worker again and again
        hub.engine.kick(a)
        await asyncio.sleep(0.1)
    assert greenmail.count(rcpt) == 0
    assert ops(hub)[0].status is OperationStatus.QUEUED
    worker = hub.worker(a)
    assert 0 < worker._wait_seconds() <= 10.05  # it would wake when the window ends

    hub.clock.advance(timedelta(seconds=10))
    hub.engine.kick(a)
    for _ in range(200):
        if ops(hub)[0].status is OperationStatus.DONE:
            break
        await asyncio.sleep(0.05)
    assert greenmail.count(rcpt) == 1
    assert worker._wait_seconds() == 300.0


async def test_t_out_04_double_click_is_one_send_one_audit(hub: Hub, greenmail: GreenMail) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    svc = compose(hub)
    draft_id = await draft_to(hub, a, rcpt)
    first = svc.send(draft_id, user_click(hub.clock))
    second = svc.send(draft_id, user_click(hub.clock))
    assert first.message_id == second.message_id
    assert len(ops(hub)) == 1 and len(audits(hub)) == 1
    hub.clock.advance(timedelta(seconds=10))
    await replay(hub, a)
    await replay(hub, a)
    assert greenmail.count(rcpt) == 1


async def test_t_safe_02_server_enforces_confirmation(hub: Hub, greenmail: GreenMail) -> None:
    sender = greenmail.new_mailbox()
    a = await add(hub, sender)
    svc = compose(hub)
    d = svc.new_draft(a)
    d = svc.update(d.id, 1, DraftChanges(to=["someone@elsewhere.org"], body_text="see attached"))
    with pytest.raises(ConfirmationRequired) as exc:
        svc.send(d.id, user_click(hub.clock))
    assert [w.code for w in exc.value.warnings] == [
        "external",
        "missing_attachment",
        "empty_subject",
    ]
    assert [w.code for w in svc.warnings(d.id)] == [w.code for w in exc.value.warnings]
    assert ops(hub) == [] and svc.get(d.id).sent is False
    with pytest.raises(ConfirmationRequired):  # a made-up token
        svc.send(d.id, user_click(hub.clock, "0" * 32))
    # The draft changes after the dialog: the old confirmation no longer counts.
    d = svc.update(d.id, d.version, DraftChanges(subject="Report"))
    with pytest.raises(ConfirmationRequired) as again:
        svc.send(d.id, user_click(hub.clock, exc.value.token))
    assert "empty_subject" not in [w.code for w in again.value.warnings]
    svc.send(d.id, user_click(hub.clock, again.value.token))
    assert len(ops(hub)) == 1


async def test_t_safe_02_reply_from_another_account_needs_confirmation(
    hub: Hub, greenmail: GreenMail
) -> None:
    from tests.fixtures.mail import make_raw

    a_box, b_box = greenmail.new_mailbox(), greenmail.new_mailbox()
    a, b = await add(hub, a_box), await add(hub, b_box)
    greenmail.append(b_box, make_raw("Q", to=b_box.email, sender=a_box.email), when=hub.clock.now())
    await hub.sync(b)
    (orig,) = hub.messages(b)
    svc = compose(hub)
    d = await svc.reply_draft(orig.id, "reply")
    assert svc.warnings(d.id) == []
    d = svc.update(d.id, d.version, DraftChanges(account_id=a))
    assert [w.code for w in svc.warnings(d.id)] == ["other_account"]


async def test_t_act_04_activity_records_sends(
    hub: Hub, greenmail: GreenMail, tmp_path: Path
) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, sender)
    log = ActivityLog(hub.sessions, hub.clock, tmp_path / "activity", bus=hub.bus)
    hub.actions.activity = log
    svc = compose(hub)
    draft_id = await draft_to(hub, a, rcpt, "Logged")
    send_confirmed(svc, draft_id)
    svc.undo_send(draft_id)
    send_confirmed(svc, draft_id)
    hub.clock.advance(timedelta(seconds=10))
    await replay(hub, a)
    set_undo_seconds(hub.sessions, 0)
    SendSafetyService(hub.sessions, hub.clock, activity=log).set_disabled(True)
    with pytest.raises(SendingDisabled):
        send_confirmed(svc, await draft_to(hub, a, rcpt, "Nope"))
    text = log.read_week(log.current_week().name)
    labels = [label_of(line) for line in text.splitlines() if line[:4] == "2026"]
    assert labels == [
        "New message",
        "Sending",
        "Undo send",
        "Sending",
        "Sent",
        "Setting",
        "New message",
        "Send refused",
    ]
    assert f'"Logged"  to {rcpt.email}' in text and "Hi there" not in text
