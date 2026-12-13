"""Sprint 2 compose tests: T-MAIL-04 (send from the chosen account), T-MAIL-06 (draft edited in
two tabs), idempotent send (server side of T-OUT-04), compose pages, signatures (T-ACC-03)."""

from __future__ import annotations

import base64
import re
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from mailhub.domain.errors import ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.services.compose import ComposeService, DraftChanges, DraftConflict
from mailhub.storage.models import (
    Account,
    AccountKind,
    Folder,
    Message,
    MessageBody,
    PendingOperation,
)
from mailhub.storage.models import Draft as DraftRow
from mailhub.storage.repos import SettingsRepo
from tests.conftest import TOKEN, _client
from tests.fixtures.mail import make_raw
from tests.fixtures.send import api_send, send_confirmed, set_undo_seconds
from tests.greenmail import GreenMail
from tests.integration.conftest import Hub
from tests.integration.test_s1_accounts import add

pytestmark = pytest.mark.integration
NOW = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)


# -- helpers ---------------------------------------------------------------------------------


def compose(hub: Hub) -> ComposeService:
    async def fetch_raw(account_id: int, folder: str, remote_id: str) -> bytes:
        return await hub.worker(account_id)._provider().fetch_body(folder, remote_id)

    return ComposeService(hub.sessions, hub.clock, hub.actions, fetch_raw)


def ops(sessions: sessionmaker[Session]) -> list[PendingOperation]:
    with sessions() as s:
        return list(s.scalars(select(PendingOperation).order_by(PendingOperation.id)).all())


def parsed(raw: bytes) -> EmailMessage:
    m = message_from_bytes(raw, policy=policy.default)
    assert isinstance(m, EmailMessage)
    return m


@pytest.fixture
def mh(app: FastAPI) -> Any:
    return app.state.mh


@pytest.fixture
def seed(mh: Any) -> Iterator[Any]:
    """Two accounts (A with a signature, B) and one message received on B."""
    with mh.sessions() as s, s.begin():
        a = Account(
            kind=AccountKind.IMAP,
            email="me@a.test",
            display_name="Me at A",
            color="#ff0000",
            signature_html='<p onclick="x()">Ada <b>Lovelace</b></p><script>alert(1)</script>',
            secret_ref="ra",
            created_at=NOW,
        )
        b = Account(
            kind=AccountKind.IMAP,
            email="me.too@b.test",
            display_name="me.too@b.test",
            color="javascript:evil",  # never reaches a style attribute
            secret_ref="rb",
            created_at=NOW,
        )
        s.add_all([a, b])
        s.flush()
        fb = Folder(account_id=b.id, remote_id="INBOX", name="Inbox", role="inbox")
        s.add(fb)
        s.flush()
        m = Message(
            account_id=b.id,
            folder_id=fb.id,
            remote_id="1:1",
            message_id_header="<orig@ext.test>",
            references="<root@ext.test>",
            subject="Plan",
            from_addr="Carol <carol@ext.test>",
            to_addrs="Me <me@a.test>, ME.TOO@b.test, Dan <dan@ext.test>",
            cc_addrs="Erin <erin@ext.test>",
            date=NOW,
            preview="Shall we meet <b>Tuesday</b>?",
            has_attachments=True,
        )
        s.add(m)
        s.flush()
        ids = {"a": a.id, "b": b.id, "msg": m.id}
    yield ids


# -- T-MAIL-04 -------------------------------------------------------------------------------


async def test_t_mail_04_reply_defaults_to_receiving_account_and_honours_switch(
    hub: Hub, greenmail: GreenMail
) -> None:
    a_box, b_box, ext = greenmail.new_mailbox(), greenmail.new_mailbox(), greenmail.new_mailbox()
    a, b = await add(hub, a_box), await add(hub, b_box)
    raw = make_raw("Budget", to=b_box.email, sender=ext.email, body="Numbers attached?")
    greenmail.append(b_box, raw, when=hub.clock.now())
    await hub.sync(b)
    (orig,) = hub.messages(b)
    svc = compose(hub)
    set_undo_seconds(hub.sessions, 0)

    draft = await svc.reply_draft(orig.id, "reply")
    assert draft.account_id == b  # default From: the account that received it
    assert draft.to == [ext.email] and draft.subject == "Re: Budget"
    assert "> Numbers attached?" in draft.body_text  # full body fetched for quoting

    draft = svc.update(draft.id, draft.version, DraftChanges(account_id=a))
    assert draft.account_id == a
    result = send_confirmed(svc, draft.id)
    assert result.account_id == a
    (op,) = ops(hub.sessions)
    assert op.account_id == a

    await hub.sync(b)  # B's outbox has nothing: never sent through another account
    assert greenmail.count(ext) == 0
    await hub.sync(a)
    (delivered,) = greenmail.fetch_all(ext)
    m = parsed(delivered)
    assert parseaddr(str(m["From"]))[1] == a_box.email
    assert m["Message-ID"] == result.message_id
    assert m["In-Reply-To"] == orig.message_id_header
    assert greenmail.count(a_box, "Sent") == 1
    assert greenmail.count(b_box, "Sent") == 0


async def test_t_mail_04_reply_to_header_is_honoured(hub: Hub, greenmail: GreenMail) -> None:
    b_box = greenmail.new_mailbox()
    b = await add(hub, b_box)
    msg = EmailMessage()
    msg["From"] = "Carol <carol@ext.test>"
    msg["To"] = b_box.email
    msg["Reply-To"] = "Team <team@lists.test>"
    msg["Subject"] = "Lists"
    msg["Message-ID"] = "<rt@ext.test>"
    msg.set_content("body")
    msg.add_attachment(b"%PDF", "application", "pdf", filename="spec.pdf")
    greenmail.append(b_box, msg.as_bytes(), when=hub.clock.now())
    await hub.sync(b)
    (orig,) = hub.messages(b)
    svc = compose(hub)
    assert (await svc.reply_draft(orig.id, "reply")).to == ["Team <team@lists.test>"]
    fwd = await svc.reply_draft(orig.id, "forward")
    assert fwd.to == [] and fwd.subject == "Fwd: Lists"
    assert "Attachments of the original message (not included): spec.pdf" in fwd.body_text


async def test_t_mail_04_offline_reply_falls_back_to_from_and_preview(hub: Hub) -> None:
    async def offline(*_: Any) -> bytes:
        raise OSError("network down")

    with hub.sessions() as s, s.begin():
        acct = Account(kind=AccountKind.IMAP, email="me@a.test", secret_ref="x", created_at=NOW)
        s.add(acct)
        s.flush()
        f = Folder(account_id=acct.id, remote_id="INBOX", name="Inbox", role="inbox")
        s.add(f)
        s.flush()
        m = Message(
            account_id=acct.id,
            folder_id=f.id,
            remote_id="1:9",
            message_id_header="<o@x>",
            subject="Hi",
            from_addr="carol@ext.test",
            to_addrs="me@a.test",
            date=NOW,
            preview="short preview",
        )
        s.add(m)
        s.flush()
        mid = m.id
    svc = ComposeService(hub.sessions, hub.clock, hub.actions, offline)
    d = await svc.reply_draft(mid, "reply")
    assert d.to == ["carol@ext.test"] and "> short preview" in d.body_text


# -- T-MAIL-06 -------------------------------------------------------------------------------


def test_t_mail_06_stale_version_conflicts_and_keeps_both_copies(
    browser: TestClient, seed: Any
) -> None:
    r = browser.post("/api/v1/drafts", json={"account_id": seed["a"], "subject": "v1"})
    assert r.status_code == 201
    d = r.json()
    assert d["version"] == 1

    # Tab 1 saves first.
    r1 = browser.patch(
        f"/api/v1/drafts/{d['id']}", json={"version": 1, "body_text": "tab one text"}
    )
    assert r1.status_code == 200 and r1.json()["version"] == 2

    # Tab 2 still holds version 1: conflict, with the server copy, and nothing overwritten.
    r2 = browser.patch(
        f"/api/v1/drafts/{d['id']}",
        json={"version": 1, "body_text": "tab two text", "subject": "two"},
    )
    assert r2.status_code == 409
    body = r2.json()
    assert body["code"] == "conflict"
    assert body["current"]["body_text"] == "tab one text"
    assert body["current"]["version"] == 2
    server = browser.get(f"/api/v1/drafts/{d['id']}").json()
    assert server["body_text"] == "tab one text" and server["subject"] == "v1"

    # Tab 2 chooses "keep mine": it saves on top of the version it was shown.
    r3 = browser.patch(
        f"/api/v1/drafts/{d['id']}", json={"version": 2, "body_text": "tab two text"}
    )
    assert r3.status_code == 200 and r3.json()["version"] == 3
    # Tab 1 now is stale in turn and gets tab two's text back, not a silent overwrite.
    r4 = browser.patch(f"/api/v1/drafts/{d['id']}", json={"version": 2, "body_text": "again"})
    assert r4.status_code == 409 and r4.json()["current"]["body_text"] == "tab two text"


def test_t_mail_06_ui_save_route_conflict_and_idempotent_resave(
    browser: TestClient, seed: Any
) -> None:
    html = browser.get("/ui/compose/new", headers={"HX-Request": "true"}).text
    draft_id = int(html.split('data-draft-id="')[1].split('"')[0])
    form = {"version": "1", "to": "x@ext.test", "subject": "s", "body_text": "one"}
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    r = browser.post(f"/ui/compose/{draft_id}/save", data=form, headers=headers)
    assert r.status_code == 200 and r.json()["version"] == 2
    # The same save repeated (e.g. a retry) with the old version changes nothing: no conflict.
    r = browser.post(f"/ui/compose/{draft_id}/save", data=form, headers=headers)
    assert r.status_code == 200 and r.json()["version"] == 2
    other = {**form, "body_text": "other tab"}
    r = browser.post(f"/ui/compose/{draft_id}/save", data=other, headers=headers)
    assert r.status_code == 409 and r.json()["current"]["body_text"] == "one"

    # The send button posts the whole form; a stale form shows the conflict notice instead.
    r = browser.post(
        f"/ui/compose/{draft_id}/send", data=other, headers={**headers, "HX-Request": "true"}
    )
    assert r.status_code == 200
    assert r.headers["HX-Retarget"] == "#compose-conflict"
    assert "Keep mine" in r.text and "Take theirs" in r.text
    assert browser.get(f"/api/v1/drafts/{draft_id}").json()["sent"] is False


def test_t_mail_06_service_conflict_after_send_and_unknown(mh: Any, seed: Any) -> None:
    svc = ComposeService(mh.sessions, mh.clock, mh.actions)
    d = svc.new_draft(seed["a"])
    d = svc.update(d.id, 1, DraftChanges(to=["dan@ext.test"]))
    send_confirmed(svc, d.id)
    with pytest.raises(DraftConflict, match="already sent") as exc:
        svc.update(d.id, d.version, DraftChanges(body_text="late edit"))
    assert exc.value.current.sent
    with pytest.raises(Exception, match="draft not found"):
        svc.update(999, 1, DraftChanges(subject="x"))


# -- sending: idempotency, validation ---------------------------------------------------------


def test_t_out_04_send_twice_queues_one_operation(browser: TestClient, mh: Any, seed: Any) -> None:
    d = browser.post(
        "/api/v1/drafts",
        json={"account_id": seed["b"], "to": ["Dan <dan@ext.test>"], "subject": "once"},
    ).json()
    first = api_send(browser, d["id"])
    again = browser.post(f"/api/v1/drafts/{d['id']}/send")  # retry after a timeout
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json()
    assert first.json()["account_id"] == seed["b"]
    rows = ops(mh.sessions)
    assert len(rows) == 1 and rows[0].account_id == seed["b"]
    assert rows[0].idempotency_key == f"send:{first.json()['message_id']}"
    assert (
        browser.get(f"/api/v1/drafts/{d['id']}").json()["sent_message_id"]
        == (first.json()["message_id"])
    )


def test_t_out_04_concurrent_sends_queue_one_operation(mh: Any, seed: Any) -> None:
    svc = ComposeService(mh.sessions, mh.clock, mh.actions)
    d = svc.new_draft(seed["a"])
    svc.update(d.id, 1, DraftChanges(to=["dan@ext.test"]))
    results: list[str] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def go() -> None:
        try:
            barrier.wait()
            results.append(send_confirmed(svc, d.id).message_id)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    assert len(set(results)) == 1 and len(results) == 4
    assert len(ops(mh.sessions)) == 1


def test_send_validation_releases_the_draft(browser: TestClient, mh: Any, seed: Any) -> None:
    d = browser.post("/api/v1/drafts", json={"account_id": seed["a"]}).json()
    r = browser.post(f"/api/v1/drafts/{d['id']}/send")
    assert r.status_code == 400 and r.json()["code"] == "validation"
    browser.patch(f"/api/v1/drafts/{d['id']}", json={"version": 1, "to": ["bob", "ok@x.test"]})
    r = browser.post(f"/api/v1/drafts/{d['id']}/send")
    assert r.status_code == 400 and "bob" in r.json()["message"]
    assert browser.get(f"/api/v1/drafts/{d['id']}").json()["sent"] is False
    assert ops(mh.sessions) == []


def test_send_failure_after_reservation_releases_it(mh: Any, seed: Any) -> None:
    class Broken:
        def send(self, *_: Any, **__: Any) -> str:
            raise ValidationError("smtp config missing")

    svc = ComposeService(mh.sessions, mh.clock, Broken())  # type: ignore[arg-type]
    d = svc.new_draft(seed["a"])
    svc.update(d.id, 1, DraftChanges(to=["dan@ext.test"]))
    with pytest.raises(ValidationError):
        send_confirmed(svc, d.id)
    assert svc.get(d.id).sent_message_id is None


def test_send_threading_headers_and_bcc(mh: Any, seed: Any) -> None:
    svc = ComposeService(mh.sessions, mh.clock, mh.actions)
    d = svc.new_draft(seed["a"])
    with mh.sessions() as s, s.begin():  # a reply draft, as the compose page would create it
        row = s.get(DraftRow, d.id)
        assert row is not None
        row.mode, row.reply_to_message_id = "reply", seed["msg"]
        row.to_addrs, row.bcc_addrs = ["carol@ext.test"], ["hidden@ext.test"]
    send_confirmed(svc, d.id)
    (op,) = ops(mh.sessions)
    m = parsed(base64.b64decode(op.payload["raw"]))
    assert m["In-Reply-To"] == "<orig@ext.test>"
    assert m["References"] == "<root@ext.test> <orig@ext.test>"
    assert m["From"] == "Me at A <me@a.test>"
    assert "Bcc" not in m and "hidden@ext.test" in str(op.payload["rcpts"])
    assert op.payload["from"] == "me@a.test"


# -- drafts API ------------------------------------------------------------------------------


def test_drafts_api_create_reply_list_delete(browser: TestClient, seed: Any) -> None:
    r = browser.post(
        "/api/v1/drafts", json={"mode": "reply_all", "reply_to_message_id": seed["msg"]}
    )
    assert r.status_code == 201
    d = r.json()
    assert d["account_id"] == seed["b"]
    assert d["to"] == ["Carol <carol@ext.test>", "Dan <dan@ext.test>"]
    assert d["cc"] == ["Erin <erin@ext.test>"]
    assert d["subject"] == "Re: Plan"
    assert [x["id"] for x in browser.get("/api/v1/drafts").json()] == [d["id"]]
    assert browser.get(f"/api/v1/drafts?accounts={seed['a']}").json() == []
    assert browser.delete(f"/api/v1/drafts/{d['id']}").status_code == 204
    assert browser.get(f"/api/v1/drafts/{d['id']}").status_code == 404

    bad = browser.post("/api/v1/drafts", json={"mode": "reply"})
    assert bad.status_code == 400
    bad = browser.post("/api/v1/drafts", json={"reply_to_message_id": seed["msg"]})
    assert bad.status_code == 400
    assert browser.post("/api/v1/drafts", json={"mode": "bogus"}).status_code == 422
    assert browser.post("/api/v1/drafts", json={"account_id": 999}).status_code == 404
    r = browser.patch(f"/api/v1/drafts/{d['id']}", json={"version": 1, "subject": "x"})
    assert r.status_code == 404


def test_drafts_api_needs_csrf(app: FastAPI, seed: Any) -> None:
    c = _client(app)
    c.get(f"/auth/launch?token={TOKEN}", follow_redirects=False)
    assert c.post("/api/v1/drafts", json={}).status_code == 403


def test_no_accounts_means_no_new_draft(browser: TestClient) -> None:
    r = browser.get("/ui/compose/new", headers={"HX-Request": "true"})
    assert r.status_code == 400 and "add an account" in r.json()["message"]


# -- compose pages ---------------------------------------------------------------------------


def test_t_mail_04_new_message_defaults_to_first_account_in_active_scope(
    browser: TestClient, mh: Any, seed: Any
) -> None:
    html = browser.get("/ui/compose/new", headers={"HX-Request": "true"}).text
    assert f'<option value="{seed["a"]}" data-color="#ff0000" selected>' in html
    with mh.sessions() as s, s.begin():
        SettingsRepo(s).set_active_scope(AccountScope.of(seed["b"]))
    html = browser.get("/ui/compose/new", headers={"HX-Request": "true"}).text
    assert f'<option value="{seed["b"]}" data-color="#999999" selected>' in html
    assert "javascript:evil" not in html
    assert "<html" not in html  # HTMX partial only


def test_t_acc_03_signature_applied_to_new_drafts(browser: TestClient, seed: Any) -> None:
    html = browser.get(
        f"/ui/compose/new?account_id={seed['a']}", headers={"HX-Request": "true"}
    ).text
    assert "\n\n\n-- \nAda Lovelace</textarea>" in html  # extra leading newline for <textarea>
    assert "alert(1)" not in html and "onclick" not in html
    d = browser.post("/api/v1/drafts", json={"account_id": seed["a"]}).json()
    assert d["body_text"] == "\n\n-- \nAda Lovelace"
    # Switching From to B (no signature) removes A's signature; back to A puts it back.
    d = browser.patch(
        f"/api/v1/drafts/{d['id']}",
        json={"version": 1, "account_id": seed["b"], "body_text": "Hi!" + d["body_text"]},
    ).json()
    assert d["body_text"] == "Hi!" and d["account_id"] == seed["b"]
    b_only = browser.post("/api/v1/drafts", json={"account_id": seed["b"]}).json()
    assert b_only["body_text"] == ""


def test_compose_reply_pages(browser: TestClient, mh: Any, seed: Any) -> None:
    hx = {"HX-Request": "true"}
    html = browser.get(f"/ui/compose/{seed['msg']}?mode=reply", headers=hx).text
    assert 'value="Carol &lt;carol@ext.test&gt;"' in html
    assert 'value="Re: Plan"' in html
    assert "&gt; Shall we meet &lt;b&gt;Tuesday&lt;/b&gt;?" in html  # preview fallback, escaped
    assert "Ada Lovelace" not in html  # B has no signature
    assert 'hx-disabled-elt="this"' in html

    html = browser.get(f"/ui/compose/{seed['msg']}?mode=reply_all", headers=hx).text
    assert 'value="Carol &lt;carol@ext.test&gt;, Dan &lt;dan@ext.test&gt;"' in html
    assert 'value="Erin &lt;erin@ext.test&gt;"' in html
    assert "me@a.test&gt;," not in html.split('name="to"')[1].split(">")[0]

    # Forward with a cached body lists the attachments by name.
    with mh.sessions() as s, s.begin():
        s.add(
            MessageBody(
                message_id=seed["msg"],
                text="Full body\nline 2",
                attachments=[
                    {"filename": "budget.xlsx", "inline": False},
                    {"filename": "logo.png", "inline": True},
                ],
                fetched_at=NOW,
            )
        )
    html = browser.get(f"/ui/compose/{seed['msg']}?mode=forward", headers=hx).text
    assert 'value="Fwd: Plan"' in html and 'name="to" type="text" value=""' in html
    assert "Full body\nline 2" in html
    assert "Attachments of the original message (not included): budget.xlsx<" in html
    assert "logo.png" not in html

    assert browser.get("/ui/compose/99999?mode=reply", headers=hx).status_code == 404
    assert browser.get(f"/ui/compose/{seed['msg']}?mode=bogus", headers=hx).status_code == 422


def test_compose_page_send_and_reopen(browser: TestClient, mh: Any, seed: Any) -> None:
    hx = {"HX-Request": "true"}
    html = browser.get(f"/ui/compose/new?account_id={seed['b']}", headers=hx).text
    draft_id = int(html.split('data-draft-id="')[1].split('"')[0])
    full = browser.get(f"/ui/compose/draft/{draft_id}").text
    assert "<html" in full and 'id="reader"' in full and "compose.js" in full

    form = {
        "version": "1",
        "account_id": str(seed["b"]),
        "to": '"Doe, John" <j@ext.test>; dan@ext.test',
        "cc": "",
        "bcc": "",
        "subject": "Hello",
        "body_text": "Hi\r\nthere",
    }
    headers = {**hx, "Content-Type": "application/x-www-form-urlencoded"}
    # External recipients: the server asks to confirm first and queues nothing.
    ask = browser.post(f"/ui/compose/{draft_id}/send", data=form, headers=headers)
    assert ask.status_code == 200 and ask.headers["HX-Retarget"] == "#send-confirm"
    assert "outside your organization" in ask.text and ops(mh.sessions) == []
    token = re.search(r'"confirm": "([0-9a-f]+)"', ask.text)
    assert token is not None
    form = {**form, "confirm": token.group(1)}
    r1 = browser.post(f"/ui/compose/{draft_id}/send", data=form, headers=headers)
    r2 = browser.post(f"/ui/compose/{draft_id}/send", data=form, headers=headers)
    assert r1.status_code == r2.status_code == 200
    assert "queued for sending from" in r1.text and "me.too@b.test" in r1.text
    assert r1.headers["HX-Trigger"] == "draft-sent"
    assert len(ops(mh.sessions)) == 1
    d = browser.get(f"/api/v1/drafts/{draft_id}").json()
    assert d["to"] == ['"Doe, John" <j@ext.test>', "dan@ext.test"]
    assert d["body_text"] == "Hi\nthere"
    assert "queued for sending" in browser.get(f"/ui/compose/draft/{draft_id}", headers=hx).text

    r = browser.post(f"/ui/compose/{draft_id}/discard", headers=hx)
    assert r.status_code == 200 and "discarded" in r.text
    r = browser.post(
        f"/ui/compose/{draft_id}/save",
        data={"version": "x"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 400
