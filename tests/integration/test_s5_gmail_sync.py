"""Gmail API adapter against the fake Gmail: token expiry mid-sync (T-SYNC-04), stale history
(T-SYNC-07), no refetching of unchanged mail, labels as folders, and the outbox actions
(archive, move to a label, delete to Trash, undo) with their optimistic local changes."""

from __future__ import annotations

import email
import json
from datetime import timedelta
from email.utils import make_msgid

import pytest
from sqlalchemy import select

from mailhub.domain.errors import Rejected
from mailhub.providers.base import MailOperation, OutgoingMessage
from mailhub.providers.google.gmail import GmailProvider
from mailhub.storage.models import Account, AccountKind, Folder, Message, MessageTag, Tag
from tests.contract.backends import Remote
from tests.contract.gmail_backend import GmailBackend
from tests.fixtures.mail import make_raw
from tests.integration.conftest import Hub

pytestmark = pytest.mark.integration


async def _account(
    hub: Hub, page_size: int = 500, concurrency: int = 8
) -> tuple[GmailBackend, Remote]:
    backend = GmailBackend()
    r = await backend.new_account(hub)

    def build(account: Account, secret: str) -> GmailProvider:
        p = backend.build(account, secret, page_size=page_size, concurrency=concurrency)
        assert isinstance(p, GmailProvider)
        return p

    hub.builders[AccountKind.GMAIL] = build
    return backend, r


def _provider(hub: Hub, r: Remote) -> GmailProvider:
    p = hub.worker(r.account_id)._provider()
    assert isinstance(p, GmailProvider)
    return p


def _rows(hub: Hub, r: Remote, role: str | None = "inbox") -> dict[str, Message]:
    with hub.sessions() as s:
        q = (
            select(Message)
            .join(Folder, Folder.id == Message.folder_id)
            .where(Message.account_id == r.account_id)
        )
        q = q.where(Folder.role == role) if role else q.where(Folder.role.is_(None))
        return {m.message_id_header: m for m in s.scalars(q).all()}


def _fill(backend: GmailBackend, hub: Hub, r: Remote, n: int) -> list[str]:
    now = hub.clock.now()
    mids = []
    for i in range(n):
        mid = make_msgid(domain="g.test")
        when = now - timedelta(minutes=i + 1)
        backend.add(r, make_raw(f"msg {i}", date=when, msgid=mid), when=when)
        mids.append(mid)
    return mids


async def test_gmail_folders_from_labels(hub: Hub) -> None:
    backend, r = await _account(hub)
    backend.google.add_label(r.handle, "Work/Grants")
    await hub.sync(r.account_id)
    with hub.sessions() as s:
        folders = {
            f.name: f.role
            for f in s.scalars(select(Folder).where(Folder.account_id == r.account_id))
        }
    assert folders == {
        "Inbox": "inbox",
        "Sent": "sent",
        "Drafts": "drafts",
        "Trash": "trash",
        "Spam": "junk",
        "Archive": "archive",
        "Work/Grants": None,
    }


async def test_t_sync_04_token_expires_on_page_3(hub: Hub) -> None:
    """The access token stops working at the first request of page 3 of the initial sync: it
    is refreshed once, that request is retried, and every message arrives exactly once."""
    backend, r = await _account(hub, page_size=4, concurrency=1)
    mids = _fill(backend, hub, r, 14)
    p = _provider(hub, r)
    await p.list_folders()
    # Calls so far: labels. Initial pass of INBOX: profile, then per page 1 list + 4 gets.
    # Page 3's list request is call 1 (labels) + 1 (profile) + 2 * 5 + 1 = 13.
    backend.google.expire_tokens_after(13 - backend.google.gmail_calls)
    refreshes = backend.google.refreshes
    await hub.sync(r.account_id)
    rows = _rows(hub, r)
    assert sorted(rows) == sorted(mids)
    assert len(hub.messages(r.account_id)) == 14
    assert backend.google.refreshes - refreshes == 1
    assert p.api.refreshes == 1
    assert hub.account(r.account_id).state.value == "idle"  # type: ignore[union-attr]


async def test_gmail_unchanged_messages_are_never_refetched(hub: Hub) -> None:
    backend, r = await _account(hub)
    mids = _fill(backend, hub, r, 6)
    await hub.sync(r.account_id)
    gets_before = [c for c in backend.google.calls if c[1].count("/messages/") == 1]
    assert len(gets_before) == 6
    backend.google.calls.clear()
    assert await hub.sync(r.account_id) is False
    assert not [c for c in backend.google.calls if "/messages/" in c[1]]

    backend.set_flags(r, mids[0], seen=True)  # a flag change: no message get
    backend.google.calls.clear()
    assert await hub.sync(r.account_id) is True
    assert not [c for c in backend.google.calls if "/messages/" in c[1]]
    assert _rows(hub, r)[mids[0]].is_read is True

    new = make_msgid(domain="g.test")
    backend.add(r, make_raw("fresh", msgid=new), when=hub.clock.now())
    backend.google.calls.clear()
    await hub.sync(r.account_id)
    gets = [c for c in backend.google.calls if c[1].count("/messages/") == 1]
    assert len(gets) == 1  # only the new message


async def test_t_sync_07_stale_history_resyncs_and_keeps_rows(hub: Hub) -> None:
    backend, r = await _account(hub)
    mids = _fill(backend, hub, r, 4)
    await hub.sync(r.account_id)
    keep = _rows(hub, r)[mids[0]]
    now = hub.clock.now()
    with hub.sessions() as s, s.begin():
        tag = Tag(name="Grants", name_key="grants", color="#123456", created_at=now)
        s.add(tag)
        s.flush()
        s.add(MessageTag(message_id=keep.id, tag_id=tag.id, created_at=now))

    # Gmail forgets the history; meanwhile mail changed.
    backend.google.expire_history(r.handle)
    backend.delete(r, mids[1])
    backend.set_flags(r, mids[2], flagged=True)
    new = make_msgid(domain="g.test")
    backend.add(r, make_raw("after expiry", msgid=new), when=hub.clock.now())
    backend.google.calls.clear()

    assert await hub.sync(r.account_id) is True
    rows = _rows(hub, r)
    assert set(rows) == {mids[0], mids[2], mids[3], new}
    assert rows[mids[0]].id == keep.id  # kept by remote id: same row, tag still there
    assert rows[mids[2]].is_flagged is True
    with hub.sessions() as s:
        tagged = s.scalars(select(MessageTag.message_id)).all()
        assert tagged == [keep.id]
        inbox = s.scalar(
            select(Folder).where(Folder.account_id == r.account_id, Folder.role == "inbox")
        )
        assert inbox is not None and inbox.cursor is not None
        assert inbox.cursor["history_id"] == str(backend.google.user(r.handle).history_id)
    # The next pass is incremental again (no 404, no listing).
    backend.google.calls.clear()
    assert await hub.sync(r.account_id) is False
    assert not [c for c in backend.google.calls if c[1].endswith("/messages")]


async def test_gmail_archive_move_delete_through_the_outbox(hub: Hub) -> None:
    backend, r = await _account(hub)
    label = backend.google.add_label(r.handle, "Projects")
    a, b, c = _fill(backend, hub, r, 3)
    await hub.sync(r.account_id)
    rows = _rows(hub, r)
    with hub.sessions() as s:
        folders = {
            (f.role or f.name): f.id
            for f in s.scalars(select(Folder).where(Folder.account_id == r.account_id))
        }

    # Archive: the row moves at once; Gmail loses the INBOX label; the server copy in the
    # virtual Archive folder takes over the moved row (same id).
    res = hub.actions.bulk([rows[a].id], "archive")
    assert res.accounts[0].error is None
    hub.actions.move([rows[b].id], folders["Projects"])
    hub.actions.bulk([rows[c].id], "delete")
    await hub.sync(r.account_id)  # replays the outbox
    g = backend.google
    assert g.find(r.handle, a).labels.isdisjoint({"INBOX"})
    assert {label} <= g.find(r.handle, b).labels and "INBOX" not in g.find(r.handle, b).labels
    assert "TRASH" in g.find(r.handle, c).labels
    await hub.sync(r.account_id)  # syncs the server copies
    assert _rows(hub, r) == {}
    assert _rows(hub, r, "archive")[a].id == rows[a].id
    assert _rows(hub, r, None)[b].id == rows[b].id
    trashed = _rows(hub, r, "trash")[c]
    assert trashed.id == rows[c].id and not trashed.remote_id.startswith("pending:")
    # Like Gmail's All Mail, Archive also shows labelled mail that is not in the Inbox.
    assert set(_rows(hub, r, "archive")) == {a, b}
    assert len(hub.messages(r.account_id)) == 4

    # Undo the delete: out of Trash, back into the Inbox.
    hub.actions.undo_delete(trashed.id, folders["inbox"])
    await hub.sync(r.account_id)
    await hub.sync(r.account_id)
    assert "TRASH" not in g.find(r.handle, c).labels and "INBOX" in g.find(r.handle, c).labels
    assert _rows(hub, r)[c].id == rows[c].id

    # Moving an archived message back to the Inbox adds the label again.
    hub.actions.move([rows[a].id], folders["inbox"])
    await hub.sync(r.account_id)
    await hub.sync(r.account_id)
    assert "INBOX" in g.find(r.handle, a).labels
    assert set(_rows(hub, r)) == {a, c}
    assert set(_rows(hub, r, "archive")) == {b}


async def test_gmail_delete_for_good_is_refused_clearly(hub: Hub) -> None:
    backend, r = await _account(hub)
    [a] = _fill(backend, hub, r, 1)
    await hub.sync(r.account_id)
    p = _provider(hub, r)
    rid = _rows(hub, r)[a].remote_id
    await p.apply(MailOperation("move", "INBOX", (rid,), target="TRASH"))
    with pytest.raises(Rejected, match="30 days"):
        await p.apply(MailOperation("delete", "TRASH", (rid,)))


async def test_gmail_send_keeps_bcc_and_spam_and_labels(hub: Hub) -> None:
    backend, r = await _account(hub)
    p = _provider(hub, r)
    mid = make_msgid(domain="g.test")
    raw = make_raw("hello", sender=r.email, to="to@x.test", msgid=mid)
    await p.send(OutgoingMessage(raw, r.email, ("to@x.test", "hidden@x.test"), mid))
    [sent] = backend.sent(r)
    parsed = email.message_from_bytes(sent)
    assert parsed["Bcc"] == "hidden@x.test" and parsed["To"] == "to@x.test"
    assert await p.sent_contains(mid) is True
    assert await p.sent_contains(make_msgid(domain="g.test")) is False


async def test_gmail_watch_hints_when_history_moves(hub: Hub) -> None:
    backend, r = await _account(hub)
    sleeps: list[float] = []

    async def sleeper(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            backend.add(r, make_raw("ping"), when=hub.clock.now())

    p = GmailProvider(
        _provider(hub, r).api._tokens,
        transport=backend.router.transport,
        sleeper=sleeper,
    )
    from mailhub.providers.base import RemoteFolder

    gen = p.watch(RemoteFolder("INBOX", "Inbox", "inbox"))
    hint = await gen.__anext__()
    assert hint.folder == "INBOX" and sleeps == [60.0, 60.0]
    await gen.aclose()
    await p.close()


async def test_gmail_raw_body_and_rate_limit(hub: Hub) -> None:
    backend, r = await _account(hub)
    [a] = _fill(backend, hub, r, 1)
    await hub.sync(r.account_id)
    p = _provider(hub, r)
    rid = _rows(hub, r)[a].remote_id
    body = await p.fetch_body("INBOX", rid)
    assert a.encode() in body
    backend.google.fail_next(429)
    from mailhub.domain.errors import RateLimited

    with pytest.raises(RateLimited) as exc:
        await p.fetch_body("INBOX", rid)
    assert exc.value.retry_after == 1.0
    # The token store is never written into the account's config.
    acc = hub.account(r.account_id)
    assert acc is not None and "refresh_token" not in json.dumps(acc.config)
