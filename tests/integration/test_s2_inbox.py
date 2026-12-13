"""Sprint 2 unified inbox: T-MAIL-02, T-FLT-05, T-MAIL-08, list paging/filters, scope, API, UI."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any
from urllib.parse import urlencode

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.providers.imap_smtp.adapter import ImapSmtpProvider
from mailhub.services.mail import MailService, MessageFilters, decode_cursor, encode_cursor
from mailhub.storage.models import Folder, Message, OperationStatus, PendingOperation
from mailhub.storage.repos import SettingsRepo
from tests.fixtures.factories import BASE_TIME, AccountFactory, FolderFactory, MessageFactory, bind
from tests.greenmail import GreenMail, Mailbox
from tests.integration.conftest import Hub

pytestmark = pytest.mark.integration


# -- helpers ---------------------------------------------------------------------------------


def raw_mail(
    subject: str,
    msgid: str,
    *,
    when: datetime,
    sender: str = "Alice <alice@example.com>",
    to: str = "me@local.test",
    refs: str | None = None,
    irt: str | None = None,
    attachment: bool = False,
) -> bytes:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = to
    m["Subject"] = subject
    m["Date"] = format_datetime(when)
    m["Message-ID"] = msgid
    if refs is not None:
        m["References"] = refs
    if irt is not None:
        m["In-Reply-To"] = irt
    m.set_content(f"body of {subject}")
    if attachment:
        m.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf", filename="a.pdf")
    return m.as_bytes()


async def add(hub: Hub, box: Mailbox, color: str = "#3b82f6", **cfg: Any) -> int:
    return await hub.accounts.add_imap_account(
        box.config(**cfg), box.password, color=color, start_sync=False
    )


def svc(sessions: sessionmaker[Session]) -> tuple[Session, MailService]:
    s = sessions()
    return s, MailService(s)


def ops(sessions: sessionmaker[Session]) -> list[PendingOperation]:
    with sessions() as s:
        return list(s.scalars(select(PendingOperation).order_by(PendingOperation.id)).all())


def folder_of(sessions: sessionmaker[Session], message_id: int) -> Folder:
    with sessions() as s:
        m = s.get(Message, message_id)
        assert m is not None
        f = s.get(Folder, m.folder_id)
        assert f is not None
        return f


# -- T-MAIL-02 -------------------------------------------------------------------------------


async def test_t_mail_02_threading_with_broken_references(hub: Hub, greenmail: GreenMail) -> None:
    box, other = greenmail.new_mailbox(), greenmail.new_mailbox()
    t0 = hub.clock.now() - timedelta(days=2)
    me = f"Me <{box.email}>"
    ids = [f"<t{i}.{box.login}@test.local>" for i in range(1, 6)]
    root = ids[0]
    inbox = [
        raw_mail("Project kickoff", ids[0], when=t0),
        raw_mail(
            "Re: Project kickoff",
            ids[2],
            when=t0 + timedelta(hours=2),
            refs=f"{ids[0]} {ids[1]}",
            irt=ids[1],
        ),
        raw_mail(
            "Re: Project kickoff",
            ids[4],
            when=t0 + timedelta(hours=4),
            refs=f"{ids[0]} {ids[1]} {ids[2]} {ids[3]}",
            irt=ids[3],
        ),
        # unrelated mail with a similar subject but no reply prefix: never merged
        raw_mail(
            "Project kickoff", f"<other.{box.login}@test.local>", when=t0 + timedelta(hours=5)
        ),
    ]
    sent = [
        raw_mail(
            "Re: Project kickoff",
            ids[1],
            when=t0 + timedelta(hours=1),
            sender=me,
            refs=root,
            irt=root,
        ),
        # a client mangled References and dropped In-Reply-To: subject fallback is needed
        raw_mail(
            "RE:  project   KICKOFF",
            ids[3],
            when=t0 + timedelta(hours=3),
            sender=me,
            refs="this-is-not-a-message-id",
        ),
    ]
    for r in inbox:
        greenmail.append(box, r, when=hub.clock.now())
    for r in sent:
        greenmail.append(box, r, folder="Sent", when=hub.clock.now())
    # Another account holds a reply to the same root: it must stay in its own account.
    greenmail.append(
        other,
        raw_mail(
            "Re: Project kickoff",
            f"<x.{other.login}@t>",
            when=t0 + timedelta(hours=6),
            refs=root,
            irt=root,
        ),
        when=hub.clock.now(),
    )
    a, b = await add(hub, box), await add(hub, other)
    await hub.sync(a)
    await hub.sync(b)

    rows = {m.message_id_header: m for m in hub.messages(a)}
    thread_ids = [rows[i].id for i in ids]
    s, service = svc(hub.sessions)
    with s:
        for mid in thread_ids:
            thread = service.get_thread(AccountScope.all(), mid)
            assert [t.id for t in thread] == thread_ids  # date order across folders
        thread = service.get_thread(AccountScope.all(), thread_ids[0])
        assert {t.folder_role for t in thread} == {"inbox", "sent"}
        assert [t.folder_role for t in thread] == ["inbox", "sent", "inbox", "sent", "inbox"]
        lone = rows[f"<other.{box.login}@test.local>"].id
        assert [t.id for t in service.get_thread(AccountScope.all(), lone)] == [lone]
        b_row = hub.messages(b)[0]
        assert [t.id for t in service.get_thread(AccountScope.all(), b_row.id)] == [b_row.id]
        # threads respect scope
        with pytest.raises(NotFound):
            service.get_thread(AccountScope.of(b), thread_ids[0])
        # each reply keeps its own row in the list
        page = service.list_messages(AccountScope.of(a), folder_role="sent")
        assert {r.id for r in page.items} == {thread_ids[1], thread_ids[3]}

    # Each reply has its own actions: flag only the broken one, then mark one read.
    hub.actions.set_state([thread_ids[3]], "flag")
    hub.actions.set_state([thread_ids[2]], "mark_read")
    state = {m.id: (m.is_flagged, m.is_read) for m in hub.messages(a)}
    assert state[thread_ids[3]] == (True, False)
    assert state[thread_ids[2]] == (False, True)
    assert all(state[i] == (False, False) for i in thread_ids if i not in thread_ids[2:4])
    await hub.outbox.replay(a, hub.worker(a)._provider())
    assert all(o.status is OperationStatus.DONE for o in ops(hub.sessions))
    await hub.sync(a)
    state = {m.id: (m.is_flagged, m.is_read) for m in hub.messages(a)}
    assert state[thread_ids[3]] == (True, False) and state[thread_ids[2]] == (False, True)


# -- T-FLT-05 --------------------------------------------------------------------------------


async def test_t_flt_05_same_message_in_two_accounts(hub: Hub, greenmail: GreenMail) -> None:
    box_a, box_b = greenmail.new_mailbox(), greenmail.new_mailbox()
    mid = f"<shared.{box_a.login}@test.local>"
    raw = raw_mail(
        "Team update",
        mid,
        when=hub.clock.now() - timedelta(hours=1),
        to=f"{box_a.email}, {box_b.email}",
    )
    greenmail.deliver(box_a.email, raw)
    greenmail.deliver(box_b.email, raw)
    a = await add(hub, box_a, color="#ff0000")
    b = await add(hub, box_b, color="#00aa00")
    await hub.sync(a)
    await hub.sync(b)

    s, service = svc(hub.sessions)
    with s:
        both = [
            r for r in service.list_messages(AccountScope.all()).items if r.message_id_header == mid
        ]
        assert len(both) == 2
        assert {r.account_id for r in both} == {a, b}
        assert {r.account_color for r in both} == {"#ff0000", "#00aa00"}
        only_a = service.list_messages(AccountScope.of(a)).items
        assert [r.account_id for r in only_a] == [a]
        assert service.folder_counts(AccountScope.of(a)).roles["inbox"] == 1
        assert service.folder_counts(AccountScope.all()).roles["inbox"] == 2
        row_a = next(r for r in both if r.account_id == a)
        row_b = next(r for r in both if r.account_id == b)

    hub.actions.set_state([row_a.id], "flag")
    hub.actions.set_state([row_a.id], "mark_read")
    flags = {m.id: (m.is_flagged, m.is_read) for m in hub.messages()}
    assert flags[row_a.id] == (True, True)
    assert flags[row_b.id] == (False, False)
    assert {o.account_id for o in ops(hub.sessions)} == {a}

    await hub.outbox.replay(a, hub.worker(a)._provider())
    await hub.sync(a)
    await hub.sync(b)
    flags = {m.id: (m.is_flagged, m.is_read) for m in hub.messages()}
    assert flags[row_a.id] == (True, True)
    assert flags[row_b.id] == (False, False)  # the server copy in B was not touched
    # thread lookups of either copy stay in their own account
    with hub.sessions() as s2:
        svc2 = MailService(s2)
        assert [t.id for t in svc2.get_thread(AccountScope.all(), row_b.id)] == [row_b.id]


# -- T-MAIL-08 -------------------------------------------------------------------------------


async def test_t_mail_08_bulk_archive_across_accounts_one_offline(
    hub: Hub, greenmail: GreenMail
) -> None:
    boxes = [greenmail.new_mailbox() for _ in range(3)]
    counts = [34, 33, 33]
    accounts = []
    for n, (box, count) in enumerate(zip(boxes, counts, strict=True)):
        items = [
            (
                raw_mail(
                    f"bulk {n}-{i}",
                    f"<b{n}.{i}.{box.login}@t>",
                    when=hub.clock.now() - timedelta(minutes=i),
                ),
                hub.clock.now(),
            )
            for i in range(count)
        ]
        greenmail.append_many(box, items)
        with greenmail.imap(box) as c:
            c.create('"Archive"')
        accounts.append(await add(hub, box))
    for acc in accounts:
        await hub.sync(acc)
    ids = [m.id for m in hub.messages()]
    assert len(ids) == 100
    offline_acc = accounts[2]

    result = hub.actions.bulk(ids, "archive")

    # Local state: all 100 moved at once, in every account.
    assert result.applied == sorted(ids) and result.errors == [] and result.missing == []
    for m in hub.messages():
        assert folder_of(hub.sessions, m.id).role == "archive"
    with hub.sessions() as s:
        assert MailService(s).list_messages(AccountScope.all()).items == []
        assert (
            len(
                MailService(s)
                .list_messages(AccountScope.all(), folder_role="archive", limit=200)
                .items
            )
            == 100
        )
    # One outbox operation per (account, folder).
    queued = ops(hub.sessions)
    assert len(queued) == 3
    assert sorted(o.account_id for o in queued) == sorted(accounts)
    assert all(o.kind == "move" and o.status is OperationStatus.QUEUED for o in queued)
    assert sorted(len(o.payload["remote_ids"]) for o in queued) == sorted(counts)

    # Replay: two accounts complete, the offline one is queued for retry.
    for acc in accounts[:2]:
        await hub.outbox.replay(acc, hub.worker(acc)._provider())
    offline = ImapSmtpProvider(
        boxes[2].config(imap_port=1, smtp_port=1, timeout=1.0), boxes[2].password
    )
    try:
        assert await hub.outbox.replay(offline_acc, offline) == 0
    finally:
        await offline.close()
    by_acc = {o.account_id: o for o in ops(hub.sessions)}
    for acc in accounts[:2]:
        assert by_acc[acc].status is OperationStatus.DONE
    stuck = by_acc[offline_acc]
    assert stuck.status is OperationStatus.QUEUED
    assert stuck.attempts == 1 and stuck.next_attempt_at is not None
    for n in range(2):
        assert greenmail.count(boxes[n], "Archive") == counts[n]
        assert greenmail.count(boxes[n]) == 0
    assert greenmail.count(boxes[2]) == counts[2]  # not yet on the server
    # local state of the offline account stays archived meanwhile (no rollback on retry)
    assert all(folder_of(hub.sessions, m.id).role == "archive" for m in hub.messages(offline_acc))

    # The network returns: the retry completes.
    hub.clock.advance(timedelta(minutes=5))
    assert await hub.outbox.replay(offline_acc, hub.worker(offline_acc)._provider()) == 1
    assert greenmail.count(boxes[2], "Archive") == counts[2]
    for acc in accounts:
        await hub.sync(acc)
    assert len(hub.messages()) == 100
    assert all(folder_of(hub.sessions, m.id).role == "archive" for m in hub.messages())


# -- factory-based service, API and UI tests ------------------------------------------------


@dataclass
class Seed:
    a: int
    b: int
    c: int
    inbox_a: int
    inbox_b: int
    archive_a: int
    trash_a: int
    sent_a: int
    gone_a: int
    inbox_c: int


def seed(sessions: sessionmaker[Session]) -> Seed:
    """Account a: Inbox/Archive/Trash/Sent and a gone folder; b: Inbox only; c: Inbox."""
    with sessions() as s, s.begin():
        bind(s)
        acc_a = AccountFactory(color="#ff0000", display_name="Work")
        acc_b = AccountFactory(color="#00aa00", display_name="Home")
        acc_c = AccountFactory(color="javascript:alert(1)", display_name="Odd")
        fa = FolderFactory(account=acc_a)
        fb = FolderFactory(account=acc_b)
        fc = FolderFactory(account=acc_c)
        arch = FolderFactory(account=acc_a, remote_id="Archive", name="Archive", role="archive")
        trash = FolderFactory(account=acc_a, remote_id="Trash", name="Trash", role="trash")
        sent = FolderFactory(account=acc_a, remote_id="Sent", name="Sent", role="sent")
        gone = FolderFactory(account=acc_a, remote_id="Old", name="Old/Stuff", role=None, gone=True)
        return Seed(
            acc_a.id, acc_b.id, acc_c.id, fa.id, fb.id, arch.id, trash.id, sent.id, gone.id, fc.id
        )


def add_msgs(sessions: sessionmaker[Session], folder_id: int, n: int, **kw: Any) -> list[int]:
    with sessions() as s, s.begin():
        bind(s)
        folder = s.get(Folder, folder_id)
        return [MessageFactory(folder=folder, **kw).id for _ in range(n)]


def test_list_paging_newest_first_with_equal_dates(sessions: sessionmaker[Session]) -> None:
    sd = seed(sessions)
    ids = add_msgs(sessions, sd.inbox_a, 7)
    same = add_msgs(sessions, sd.inbox_b, 4, date=BASE_TIME + timedelta(hours=1))
    with sessions() as s:
        svc_ = MailService(s)
        seen: list[int] = []
        cursor = None
        while True:
            page = svc_.list_messages(AccountScope.all(), cursor=cursor, limit=3)
            assert len(page.items) <= 3
            seen += [r.id for r in page.items]
            cursor = page.next_cursor
            if cursor is None:
                break
        assert len(seen) == len(set(seen)) == 11
        assert seen[:4] == sorted(same, reverse=True)  # newest first, ties by id
        dates = [svc_.get_message(AccountScope.all(), i).date for i in seen]
        assert dates == sorted(dates, reverse=True)
        assert set(seen) == set(ids) | set(same)
        exact = svc_.list_messages(AccountScope.all(), limit=11)
        assert exact.next_cursor is None
        with pytest.raises(ValidationError):
            svc_.list_messages(AccountScope.all(), limit=0)
        with pytest.raises(ValidationError):
            svc_.list_messages(AccountScope.all(), cursor="not a cursor!")
        with pytest.raises(ValidationError):
            svc_.list_messages(AccountScope.all(), folder_role="nope")


def test_cursor_roundtrip_and_rejects_naive_time() -> None:
    c = encode_cursor(BASE_TIME, 42)
    assert decode_cursor(c) == (BASE_TIME, 42)
    import base64

    naive = base64.urlsafe_b64encode(b"2026-03-01T12:00:00|4").decode()
    with pytest.raises(ValidationError):
        decode_cursor(naive)


def test_list_filters_and_gone_folders(sessions: sessionmaker[Session]) -> None:
    sd = seed(sessions)
    unread = add_msgs(sessions, sd.inbox_a, 2)
    read = add_msgs(sessions, sd.inbox_a, 2, is_read=True)
    flagged = add_msgs(sessions, sd.inbox_a, 1, is_read=True, is_flagged=True)
    att = add_msgs(sessions, sd.inbox_b, 1, is_read=True, has_attachments=True)
    add_msgs(sessions, sd.gone_a, 3)
    with sessions() as s:
        svc_ = MailService(s)

        def ids(**f: bool) -> set[int]:
            page = svc_.list_messages(AccountScope.all(), filters=MessageFilters(**f))
            return {r.id for r in page.items}

        assert ids() == set(unread + read + flagged + att)
        assert ids(unread=True) == set(unread)
        assert ids(flagged=True) == set(flagged)
        assert ids(has_attachment=True) == set(att)
        assert ids(unread=True, flagged=True) == set()
        # gone folders are hidden everywhere
        with pytest.raises(NotFound):
            svc_.list_messages(AccountScope.all(), folder_id=sd.gone_a)
        names = [
            f.name for acc in svc_.folder_counts(AccountScope.all()).accounts for f in acc.folders
        ]
        assert "Old/Stuff" not in names
        # by folder id, only inside the scope
        assert len(svc_.list_messages(AccountScope.of(sd.b), folder_id=sd.inbox_b).items) == 1
        with pytest.raises(NotFound):
            svc_.list_messages(AccountScope.of(sd.b), folder_id=sd.inbox_a)


def test_every_list_and_count_query_respects_scope(sessions: sessionmaker[Session]) -> None:
    sd = seed(sessions)
    a_ids = add_msgs(sessions, sd.inbox_a, 3)
    b_ids = add_msgs(sessions, sd.inbox_b, 2)
    c_ids = add_msgs(sessions, sd.inbox_c, 1)
    add_msgs(sessions, sd.sent_a, 2)
    with sessions() as s:
        svc_ = MailService(s)
        for scope, expected in [
            (AccountScope.all(), a_ids + b_ids + c_ids),
            (AccountScope.of(sd.a), a_ids),
            (AccountScope.of(sd.b, sd.c), b_ids + c_ids),
        ]:
            assert {r.id for r in svc_.list_messages(scope).items} == set(expected)
            counts = svc_.folder_counts(scope)
            assert counts.roles["inbox"] == len(expected)
            assert {acc.account_id for acc in counts.accounts} == (scope.ids or {sd.a, sd.b, sd.c})
        counts = svc_.folder_counts(AccountScope.of(sd.a))
        assert counts.roles == {
            "inbox": 3,
            "sent": 2,
            "drafts": 0,
            "archive": 0,
            "trash": 0,
            "junk": 0,
        }
        roles = [f.role for f in counts.accounts[0].folders]
        assert roles == ["inbox", "sent", "archive", "trash"]  # role order
        assert counts.accounts[0].unread == 5
        # by-id reads respect scope too
        with pytest.raises(NotFound):
            svc_.get_message(AccountScope.of(sd.b), a_ids[0])
        assert svc_.get_message(AccountScope.of(sd.a), a_ids[0]).account_name == "Work"
        # an unsafe stored color never reaches a style attribute
        assert svc_.get_message(AccountScope.all(), c_ids[0]).account_color == "#64748b"


def test_bulk_archive_reports_account_without_archive_folder(
    sessions: sessionmaker[Session], clock: Any
) -> None:
    from mailhub.services.mail_actions import MailActions

    sd = seed(sessions)
    a_ids = add_msgs(sessions, sd.inbox_a, 3)
    b_ids = add_msgs(sessions, sd.inbox_b, 2)
    actions = MailActions(sessions, clock)
    result = actions.bulk([*a_ids, *b_ids, 99999], "archive")
    assert result.applied == sorted(a_ids)
    assert result.missing == [99999]
    [err] = result.errors
    assert err.account_id == sd.b and "no Archive folder" in (err.error or "")
    assert all(folder_of(sessions, i).role == "archive" for i in a_ids)
    assert all(folder_of(sessions, i).role == "inbox" for i in b_ids)
    assert [o.account_id for o in ops(sessions)] == [sd.a]
    with pytest.raises(ValidationError):
        actions.bulk([], "archive")
    with pytest.raises(ValidationError):
        actions.bulk(a_ids, "explode")


def test_bulk_state_and_delete(sessions: sessionmaker[Session], clock: Any) -> None:
    from mailhub.services.mail_actions import MailActions

    sd = seed(sessions)
    a_ids = add_msgs(sessions, sd.inbox_a, 2)
    sent_ids = add_msgs(sessions, sd.sent_a, 1)
    b_ids = add_msgs(sessions, sd.inbox_b, 2, is_read=True)
    actions = MailActions(sessions, clock)

    r = actions.bulk([*a_ids, *sent_ids, *b_ids], "mark_read")
    assert r.applied == sorted([*a_ids, *sent_ids, *b_ids])
    # one op per (account, folder); b's mail was already read: nothing to send for it
    assert sorted((o.account_id, o.payload["folder"]) for o in ops(sessions)) == [
        (sd.a, "INBOX"),
        (sd.a, "Sent"),
    ]
    with sessions() as s:
        assert all(s.get(Message, i).is_read for i in [*a_ids, *sent_ids])  # type: ignore[union-attr]

    r = actions.bulk([*a_ids, *b_ids], "delete")
    [err] = r.errors
    assert err.account_id == sd.b and "Trash" in (err.error or "")
    assert all(folder_of(sessions, i).role == "trash" for i in a_ids)
    # deleting again while the move to Trash is still queued is refused for that account
    r = actions.bulk(a_ids[:1], "delete")
    assert r.errors and "still moving" in (r.errors[0].error or "")
    # a message moved locally ("pending:") changes locally but sends no stale id
    before = len(ops(sessions))
    actions.bulk([a_ids[1]], "flag")
    assert len(ops(sessions)) == before
    with sessions() as s:
        m = s.get(Message, a_ids[1])
        assert m is not None and m.is_flagged
    # once the server copy has synced, deleting from Trash removes it for good
    with sessions() as s, s.begin():
        m = s.get(Message, a_ids[0])
        assert m is not None
        m.remote_id = "7:1"
    r = actions.bulk(a_ids[:1], "delete")
    assert r.errors == []
    last = ops(sessions)[-1]
    assert last.kind == "delete" and last.payload == {"folder": "Trash", "remote_ids": ["7:1"]}
    with sessions() as s:
        assert s.get(Message, a_ids[0]) is None
        assert s.get(Message, a_ids[1]) is not None


# -- JSON API ---------------------------------------------------------------------------------


def test_api_messages_threads_folders(app: Any, browser: TestClient) -> None:
    sessions = app.state.mh.sessions
    sd = seed(sessions)
    a_ids = add_msgs(sessions, sd.inbox_a, 3)
    b_ids = add_msgs(sessions, sd.inbox_b, 2, has_attachments=True)
    with sessions() as s, s.begin():
        root = s.get(Message, a_ids[2])
        reply = s.get(Message, a_ids[0])
        assert root is not None and reply is not None
        reply.references = root.message_id_header
        reply.in_reply_to = root.message_id_header

    r = browser.get("/api/v1/messages")
    assert r.status_code == 200
    body = r.json()
    assert {m["id"] for m in body["items"]} == set(a_ids + b_ids)
    assert body["items"][0]["account_color"] in {"#ff0000", "#00aa00"}
    r = browser.get(f"/api/v1/messages?accounts={sd.b}&has_attachment=true&limit=1")
    # factory dates go back in time as ids grow: the lowest id is the newest
    assert [m["id"] for m in r.json()["items"]] == [min(b_ids)]
    nxt = r.json()["next_cursor"]
    r = browser.get(f"/api/v1/messages?accounts={sd.b}&has_attachment=true&cursor={nxt}")
    assert [m["id"] for m in r.json()["items"]] == [max(b_ids)]
    assert browser.get("/api/v1/messages?accounts=").json()["code"] == "empty_scope"
    assert browser.get("/api/v1/messages?cursor=@@").status_code == 400
    assert browser.get("/api/v1/messages?limit=500").status_code == 422
    assert browser.get(f"/api/v1/messages?folder_id={sd.gone_a}").status_code == 404

    # active scope from settings is the default
    with sessions() as s, s.begin():
        SettingsRepo(s).set_active_scope(AccountScope.of(sd.a))
    assert {m["account_id"] for m in browser.get("/api/v1/messages").json()["items"]} == {sd.a}
    assert {
        m["account_id"] for m in browser.get("/api/v1/messages?accounts=all").json()["items"]
    } == {sd.a, sd.b}

    one = browser.get(f"/api/v1/messages/{a_ids[1]}").json()
    assert one["account_name"] == "Work" and one["folder_role"] == "inbox"
    assert browser.get(f"/api/v1/messages/{a_ids[1]}?accounts={sd.b}").status_code == 404
    assert browser.get("/api/v1/messages/999999").status_code == 404

    r = browser.patch(f"/api/v1/messages/{a_ids[1]}", json={"read": True, "flagged": True})
    assert r.status_code == 200, r.text
    assert r.json()["is_read"] is True and r.json()["is_flagged"] is True
    assert browser.patch(f"/api/v1/messages/{a_ids[1]}", json={}).status_code == 400
    assert "mail.changed" in app.state.mh.bus.kinds()

    t = browser.get(f"/api/v1/threads/{a_ids[0]}").json()
    assert [m["id"] for m in t["messages"]] == [a_ids[2], a_ids[0]]

    f = browser.get("/api/v1/folders?accounts=all").json()
    assert f["roles"]["inbox"] == 4  # one of a's was marked read
    assert [acc["account_id"] for acc in f["accounts"]] == [sd.a, sd.b, sd.c]
    assert browser.get("/api/v1/folders").json()["roles"]["inbox"] == 2  # active scope: a

    r = browser.post("/api/v1/messages/bulk", json={"ids": [*a_ids, *b_ids], "action": "archive"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["applied"] == sorted(a_ids)
    errs = {x["account_id"]: x["error"] for x in out["accounts"]}
    assert errs[sd.a] is None and "Archive" in errs[sd.b]
    assert (
        browser.post("/api/v1/messages/bulk", json={"ids": [], "action": "flag"}).status_code == 422
    )
    bad = browser.post("/api/v1/messages/bulk", json={"ids": [1], "action": "explode"})
    assert bad.status_code == 422
    assert (
        browser.post("/api/v1/messages/bulk", json={"ids": [99999], "action": "flag"}).status_code
        == 404
    )
    # CSRF still applies to the new endpoints
    del browser.headers["X-CSRF-Token"]
    assert (
        browser.post("/api/v1/messages/bulk", json={"ids": b_ids, "action": "flag"}).status_code
        == 403
    )


# -- HTML (HTMX) ------------------------------------------------------------------------------


def test_inbox_page_and_partials(app: Any, browser: TestClient) -> None:
    sessions = app.state.mh.sessions
    sd = seed(sessions)
    a_ids = add_msgs(sessions, sd.inbox_a, 3, subject="<b>hi</b>")
    flagged = add_msgs(
        sessions,
        sd.inbox_b,
        1,
        is_flagged=True,
        has_attachments=True,
        is_read=True,
        from_addr='"Bob B" <bob@example.com>',
    )

    page = browser.get("/")
    assert page.status_code == 200
    html = page.text
    assert 'id="message-list"' in html and 'id="folders"' in html and 'id="reader"' in html
    assert 'hx-get="/ui/accounts/picker"' in html
    assert "load, scope-changed from:body, sse:mail.changed" in html
    assert "/static/js/inbox.js" in html

    lst = browser.get("/ui/inbox/list?folder=inbox", headers={"HX-Request": "true"}).text
    assert "<html" not in lst
    for i in [*a_ids, *flagged]:
        assert f'data-message-id="{i}"' in lst
        assert f'hx-get="/ui/reader/{i}"' in lst
    assert 'hx-get="/ui/compose/new"' in lst and 'hx-target="#reader"' in lst
    assert "background-color: #ff0000" in lst and "background-color: #00aa00" in lst
    assert 'title="Work"' in lst and 'title="Home"' in lst
    assert "&lt;b&gt;hi&lt;/b&gt;" in lst and "<b>hi</b>" not in lst  # autoescaped
    assert "Bob B" in lst and 'aria-label="Flagged"' in lst and 'aria-label="Has attachment"' in lst
    assert lst.count('class="tags"') == 4
    assert lst.count("msg-row unread") == 3
    assert 'aria-selected="false"' in lst
    # reload triggers without "load" (outerHTML swap would loop otherwise)
    assert (
        'hx-trigger="scope-changed from:body, sse:mail.changed, '
        'tags-changed from:body, sse:tags.changed"' in lst
    )
    # flagged filter
    only = browser.get("/ui/inbox/list?folder=inbox&flagged=1").text
    assert f'data-message-id="{flagged[0]}"' in only and f'data-message-id="{a_ids[0]}"' not in only
    assert 'aria-pressed="true"' in only

    # paging: "Load more" returns only rows
    add_msgs(sessions, sd.inbox_a, 60)
    first = browser.get("/ui/inbox/list?folder=inbox").text
    assert first.count('class="msg-row') == 50 and "Load more" in first
    import re

    more_url = re.search(r'class="load-more" hx-get="([^"]+)"', first)
    assert more_url is not None
    more = browser.get(more_url.group(1).replace("&amp;", "&")).text
    assert 'id="message-list"' not in more and more.count('class="msg-row') == 14

    # folders: unified roles with counts, account trees collapsed
    f = browser.get("/ui/inbox/folders").text
    assert "Inbox" in f and "<details" in f and "open" not in f.split("<details", 1)[1][:30]
    assert f'hx-get="/ui/inbox/list?folder_id={sd.archive_a}"' in f
    assert "Old/Stuff" not in f

    # scope saved in settings drives the list
    with sessions() as s, s.begin():
        SettingsRepo(s).set_active_scope(AccountScope.of(sd.b))
    lst = browser.get("/ui/inbox/list").text
    assert f'data-message-id="{flagged[0]}"' in lst and f'data-message-id="{a_ids[0]}"' not in lst

    # unknown folder role is a validation error; a vanished folder falls back to the inbox
    assert browser.get("/ui/inbox/list?folder=nope").status_code == 400
    assert browser.get(f"/ui/inbox/list?folder_id={sd.gone_a}").status_code == 200


def test_ui_bulk_form(app: Any, browser: TestClient) -> None:
    sessions = app.state.mh.sessions
    sd = seed(sessions)
    a_ids = add_msgs(sessions, sd.inbox_a, 2)
    b_ids = add_msgs(sessions, sd.inbox_b, 1)
    form = [("folder", "inbox"), ("action", "archive")] + [("ids", str(i)) for i in a_ids + b_ids]
    r = browser.post(
        "/ui/inbox/bulk",
        content=urlencode(form),
        headers={"HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 200
    assert 'id="message-list"' in r.text
    assert "Archive: 2 messages." in r.text
    assert "no Archive folder" in r.text and 'role="alert"' in r.text
    for i in a_ids:
        assert f'data-message-id="{i}"' not in r.text
    assert f'data-message-id="{b_ids[0]}"' in r.text
    r = browser.post(
        "/ui/inbox/bulk",
        content="folder=inbox&action=flag",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert "Select at least one message" in r.text
    # without the CSRF header the form is refused
    del browser.headers["X-CSRF-Token"]
    r = browser.post(
        "/ui/inbox/bulk",
        content=urlencode(form),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 403
