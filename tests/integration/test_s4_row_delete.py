"""The delete icon on each inbox row (T-MAIL-20 and up): only that row changes, with Undo.

Deleting moves the message to Trash through the outbox, like the bulk Delete. Undo takes the
move out of the outbox while it is still waiting; once it reached the server and the Trash copy
is synced, Undo moves the message back. In Trash, the icon deletes for good after a confirm.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from mailhub.storage.models import Message, OperationStatus, PendingOperation
from mailhub.sync.apply import PENDING_PREFIX
from tests.conftest import TOKEN
from tests.fixtures.factories import AccountFactory, FolderFactory, MessageFactory, bind

pytestmark = pytest.mark.integration


def _mailbox(app: Any, *, trash: bool = True) -> dict[str, int]:
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        a = AccountFactory(display_name="Work")
        inbox = FolderFactory(account=a)
        ids = {"account": a.id, "inbox": inbox.id}
        if trash:
            ids["trash"] = FolderFactory(
                account=a, remote_id="Trash", name="Trash", role="trash"
            ).id
        ids["m1"] = MessageFactory(folder=inbox, subject="Budget <draft>").id
        ids["m2"] = MessageFactory(folder=inbox, subject="Keep me").id
        return ids


def _msg(app: Any, mid: int) -> Message | None:
    with app.state.mh.sessions() as s:
        m = s.get(Message, mid)
        if m is not None:
            s.expunge(m)
        return m


def _ops(app: Any) -> list[PendingOperation]:
    with app.state.mh.sessions() as s:
        out = list(s.scalars(select(PendingOperation).order_by(PendingOperation.id)))
        s.expunge_all()
        return out


def test_t_mail_20_each_row_has_a_delete_icon(app: Any, browser: TestClient) -> None:
    ids = _mailbox(app)
    html = browser.get("/ui/inbox/list").text
    for mid in (ids["m1"], ids["m2"]):
        assert f'hx-post="/ui/inbox/messages/{mid}/delete"' in html
    button = re.search(r"<button[^>]*data-row-delete[^>]*>", html)
    assert button is not None
    assert 'hx-target="closest .msg-row"' in button.group(0)
    assert 'hx-swap="outerHTML"' in button.group(0)
    assert "hx-confirm" not in button.group(0)  # to Trash: Undo instead of a question
    assert 'aria-label="Delete: Budget &lt;draft&gt;"' in html


def test_t_mail_21_delete_replaces_only_the_row_and_undo_takes_it_back(
    app: Any, browser: TestClient
) -> None:
    ids = _mailbox(app)
    r = browser.post(f"/ui/inbox/messages/{ids['m1']}/delete")
    assert r.status_code == 200
    html = r.text
    assert 'class="deleted-row"' in html and "Moved to Trash" in html
    assert "Budget &lt;draft&gt;" in html and "<draft>" not in html
    assert "HX-Trigger" not in r.headers  # the list is not told to reload
    assert 'hx-swap="delete"' in html and "delay:10s" in html
    undo = re.search(r"<button[^>]*data-undo-delete[^>]*>", html)
    assert undo is not None and f'"folder_id": {ids["inbox"]}' in undo.group(0)
    m = _msg(app, ids["m1"])
    assert m is not None and m.folder_id == ids["trash"]
    assert m.remote_id.startswith(PENDING_PREFIX)
    [op] = _ops(app)
    assert op.kind == "move" and op.payload["target"] == "Trash"
    # Undo while the move waits in the outbox: nothing reaches the server.
    r = browser.post(
        f"/ui/inbox/messages/{ids['m1']}/undo-delete", data={"folder_id": str(ids["inbox"])}
    )
    assert r.status_code == 200
    assert f'data-message-id="{ids["m1"]}"' in r.text and "data-row-delete" in r.text
    m = _msg(app, ids["m1"])
    assert m is not None and m.folder_id == ids["inbox"] and not m.remote_id.startswith("pending")
    assert _ops(app) == []
    # The other message was never touched.
    assert "Keep me" in browser.get("/ui/inbox/list").text


def test_t_mail_22_undo_after_the_server_moved_it(app: Any, browser: TestClient) -> None:
    ids = _mailbox(app)
    browser.post(f"/ui/inbox/messages/{ids['m1']}/delete")
    # While the move is on the wire, Undo asks to try again.
    with app.state.mh.sessions() as s, s.begin():
        op = s.scalars(select(PendingOperation)).one()
        op.status = OperationStatus.IN_FLIGHT
    r = browser.post(
        f"/ui/inbox/messages/{ids['m1']}/undo-delete", data={"folder_id": str(ids["inbox"])}
    )
    assert "Try Undo again" in r.text and "reaching the server" in r.text
    # The server did it and the Trash copy was synced: Undo is a move back.
    with app.state.mh.sessions() as s, s.begin():
        s.scalars(select(PendingOperation)).one().status = OperationStatus.DONE
        m = s.get(Message, ids["m1"])
        assert m is not None
        m.remote_id = "77"
    r = browser.post(
        f"/ui/inbox/messages/{ids['m1']}/undo-delete", data={"folder_id": str(ids["inbox"])}
    )
    assert f'data-message-id="{ids["m1"]}"' in r.text
    back = [o for o in _ops(app) if o.status is OperationStatus.QUEUED]
    assert [(o.kind, o.payload["folder"], o.payload["target"]) for o in back] == [
        ("move", "Trash", "INBOX")
    ]


def test_t_mail_23_in_trash_it_asks_and_deletes_for_good(app: Any, browser: TestClient) -> None:
    ids = _mailbox(app)
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        trash_msg = MessageFactory(folder_id=ids["trash"], account_id=ids["account"], subject="Old")
        mid = trash_msg.id
    html = browser.get(f"/ui/inbox/list?folder_id={ids['trash']}").text
    button = re.search(rf'<button[^>]*hx-post="/ui/inbox/messages/{mid}/delete"[^>]*>', html)
    assert button is not None and "hx-confirm" in button.group(0) and "for good" in button.group(0)
    r = browser.post(f"/ui/inbox/messages/{mid}/delete")
    assert "Deleted for good" in r.text and "data-undo-delete" not in r.text
    assert _msg(app, mid) is None


def test_t_mail_24_errors_stay_on_the_row(app: Any, browser: TestClient) -> None:
    ids = _mailbox(app, trash=False)
    r = browser.post(f"/ui/inbox/messages/{ids['m1']}/delete")
    assert r.status_code == 200
    assert f'data-message-id="{ids["m1"]}"' in r.text
    assert 'class="row-error" role="alert">this account has no Trash folder' in r.text
    # Outside the selected accounts, or gone: not found.
    assert browser.post("/ui/inbox/messages/99999/delete").status_code == 404


def test_t_mail_25_read_only_outlook_rows_have_no_delete_icon(
    app: Any, browser: TestClient
) -> None:
    data = {"web_preset": "m365", "web_email": "me@concordia.ca", "web_name": "Concordia"}
    browser.post("/ui/accounts/web/add", data=data)
    wid = app.state.mh.web.list()[0].id
    api = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50124))
    api.headers["Authorization"] = f"Bearer {TOKEN}"
    r = api.post(
        f"/api/v1/web-accounts/{wid}/collected",
        json={
            "folder": "inbox",
            "messages": [{"remote_id": "i1", "subject": "Outlook", "date": "2026-01-01T08:00:00Z"}],
        },
    )
    assert r.status_code == 200
    html = browser.get("/ui/inbox/list").text
    assert "Outlook" in html and "data-row-delete" not in html
    with app.state.mh.sessions() as s:
        mid = s.scalar(select(Message.id).where(Message.account_id == wid))
    # Even when asked directly, the copy stays (its row comes back unchanged).
    r = browser.post(f"/ui/inbox/messages/{mid}/delete")
    assert f'data-message-id="{mid}"' in r.text and "deleted-row" not in r.text
    assert _msg(app, mid) is not None
