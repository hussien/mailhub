"""Sprint 3 tags: T-TAG-01, T-TAG-03, T-TAG-04, T-FLT-01 (tags), TAG-2 per-row tagging, escaping,
bulk tagging, and keeping tags when rows are removed and seen again (storage/tagkeep.py).
T-TAG-05 (UIDVALIDITY with GreenMail) is in test_s3_tags_sync.py; T-TAG-02 (E2E) in tests/e2e.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from mailhub.clock import FakeClock
from mailhub.domain.errors import Conflict, NotFound, ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.domain.tags import PALETTE_COLORS
from mailhub.services.mail import MailService, MessageFilters
from mailhub.services.mail_actions import MailActions
from mailhub.services.tags import TagService
from mailhub.storage.models import Folder, Message, MessageBody, MessageTag, Tag, TagRetained
from mailhub.storage.tagkeep import RETAIN_FOR, restore_tags, retain_tags
from tests.fixtures.factories import AccountFactory, FolderFactory, MessageFactory, bind

pytestmark = pytest.mark.integration
HX = {"HX-Request": "true"}
EVIL = "<img src=x onerror=alert(1)>"


@dataclass
class World:
    a: int
    b: int
    c: int
    inbox: dict[int, int]  # account -> inbox folder id
    msgs: dict[int, list[int]]  # account -> message ids (inbox, newest first)


def seed(sessions: sessionmaker[Session], per_account: int = 4) -> World:
    with sessions() as s, s.begin():
        bind(s)
        inbox: dict[int, int] = {}
        msgs: dict[int, list[int]] = {}
        accts = []
        for name, color in (("A", "#ff0000"), ("B", "#00aa00"), ("C", "#0000ff")):
            acct = AccountFactory(display_name=f"Acct {name}", color=color)
            f = FolderFactory(account=acct)
            FolderFactory(account=acct, remote_id="Trash", name="Trash", role="trash")
            inbox[acct.id] = f.id
            msgs[acct.id] = [
                MessageFactory(folder=f, subject=f"{name} mail {i}").id for i in range(per_account)
            ]
            accts.append(acct.id)
        return World(*accts, inbox=inbox, msgs=msgs)


def tags_svc(app: Any) -> TagService:
    mh = app.state.mh
    return TagService(mh.sessions, mh.clock, mh.bus)


def message_tags(sessions: sessionmaker[Session]) -> set[tuple[int, int]]:
    with sessions() as s:
        return {(m, t) for m, t in s.execute(select(MessageTag.message_id, MessageTag.tag_id))}


def with_body(sessions: sessionmaker[Session], message_id: int) -> None:
    with sessions() as s, s.begin():
        m = s.get(Message, message_id)
        assert m is not None
        s.add(
            MessageBody(message_id=m.id, text="hello", html="", attachments=[], fetched_at=m.date)
        )
        m.body_fetched = True


# -- T-TAG-01 ---------------------------------------------------------------------------------


def test_t_tag_01_create_rename_recolor_and_duplicates_api(app: Any, browser: TestClient) -> None:
    w = seed(app.state.mh.sessions)
    r = browser.post("/api/v1/tags", json={"name": "  Urgent  "})
    assert r.status_code == 201, r.text
    tag = r.json()
    assert tag["name"] == "Urgent" and tag["color"] == PALETTE_COLORS[0]
    assert tag["count"] == 0 and tag["usage"] == 0 and tag["text_color"] in ("#ffffff", "#000000")
    tid = tag["id"]

    for dup in ["urgent", "URGENT", " Urgent", "urgent  "]:
        r = browser.post("/api/v1/tags", json={"name": dup})
        assert r.status_code == 409, dup
        assert r.json()["code"] == "conflict"
    other = browser.post("/api/v1/tags", json={"name": "Later", "color": "#ABCDEF"}).json()
    assert other["color"] == "#abcdef"
    assert browser.patch(f"/api/v1/tags/{other['id']}", json={"name": "ur gent"}).status_code == 200
    assert browser.patch(f"/api/v1/tags/{other['id']}", json={"name": "URGENT"}).status_code == 409

    assert browser.post("/api/v1/tags", json={"name": "   "}).status_code == 400
    assert browser.post("/api/v1/tags", json={"name": "x" * 51}).status_code == 400
    assert browser.post("/api/v1/tags", json={"name": "a\x07b"}).status_code == 400
    assert browser.post("/api/v1/tags", json={"name": "ok", "color": "red"}).status_code == 400
    assert browser.patch(f"/api/v1/tags/{tid}", json={}).status_code == 400
    assert browser.patch("/api/v1/tags/9999", json={"name": "z"}).status_code == 404

    # Rename (case change of itself is fine), then recolour through the whole palette.
    r = browser.patch(f"/api/v1/tags/{tid}", json={"name": "urgent!"})
    assert r.json()["name"] == "urgent!"
    for color in PALETTE_COLORS:
        r = browser.patch(f"/api/v1/tags/{tid}", json={"color": color})
        assert r.status_code == 200 and r.json()["color"] == color
    assert len(PALETTE_COLORS) >= 12
    palette = browser.get("/api/v1/tags/palette").json()
    assert [p["color"] for p in palette] == list(PALETTE_COLORS)
    final = PALETTE_COLORS[7]
    browser.patch(f"/api/v1/tags/{tid}", json={"name": "Urgent", "color": final})

    # Changes persist and show everywhere: tag list, message API, inbox rows, reader.
    target = w.msgs[w.a][1]
    r = browser.put(f"/api/v1/messages/{target}/tags/{tid}")
    assert r.status_code == 200
    assert r.json()["tags"] == [{"id": tid, "name": "Urgent", "color": final}]
    listed = {t["id"]: t for t in browser.get("/api/v1/tags?accounts=all").json()}
    assert listed[tid]["name"] == "Urgent" and listed[tid]["color"] == final
    assert listed[tid]["count"] == 1 and listed[tid]["usage"] == 1
    assert browser.get(f"/api/v1/tags/{tid}").json()["usage"] == 1

    items = {m["id"]: m for m in browser.get("/api/v1/messages?accounts=all").json()["items"]}
    assert items[target]["tags"] == [{"id": tid, "name": "Urgent", "color": final}]
    assert all(m["tags"] == [] for i, m in items.items() if i != target)
    assert browser.get(f"/api/v1/messages/{target}").json()["tags"][0]["name"] == "Urgent"

    lst = browser.get("/ui/inbox/list?folder=inbox", headers=HX).text
    row = _row(lst, target)
    assert 'aria-label="Tag: Urgent"' in row and f"--tag-color: {final}" in row
    assert lst.count('class="tag-chip"') == 1

    with_body(app.state.mh.sessions, target)
    reader = browser.get(f"/ui/reader/{target}", headers=HX).text
    header = reader.split('class="reader-actions"')[0]
    assert 'aria-label="Tag: Urgent"' in header and f"--tag-color: {final}" in header
    assert "reader-tag-menu" in reader

    # Remove it again from the message.
    assert browser.delete(f"/api/v1/messages/{target}/tags/{tid}").status_code == 204
    assert browser.get(f"/api/v1/messages/{target}").json()["tags"] == []
    assert browser.put(f"/api/v1/messages/99999/tags/{tid}").status_code == 404
    assert browser.put(f"/api/v1/messages/{target}/tags/99999").status_code == 404
    assert browser.delete(f"/api/v1/messages/99999/tags/{tid}").status_code == 404


def _row(html: str, message_id: int) -> str:
    m = re.search(rf'data-message-id="{message_id}".*?</div>\s*</div>', html, re.S)
    assert m, f"row {message_id} not found"
    return m.group(0)


def test_t_tag_01_service_rules(app: Any) -> None:
    svc = tags_svc(app)
    t = svc.create("Invoice")
    t2 = svc.create("Receipt")
    assert t2.color == PALETTE_COLORS[1]  # first unused colour
    with pytest.raises(Conflict):
        svc.create(" invoice ")
    with pytest.raises(Conflict):
        svc.rename(t2.id, "INVOICE")
    assert svc.rename(t.id, "invoice").name == "invoice"
    assert svc.recolor(t.id, "#00FF00").color == "#00ff00"
    with pytest.raises(ValidationError):
        svc.recolor(t.id, "green")
    with pytest.raises(ValidationError):
        svc.update(t.id)
    with pytest.raises(NotFound):
        svc.get(12345)
    assert svc.find("  INVOICE ") is not None and svc.find("nothing") is None
    assert svc.create_or_get("Invoice").id == t.id
    assert [x.name for x in svc.list_tags()] == ["invoice", "Receipt"]
    with pytest.raises(ValidationError):
        svc.bulk([1], "explode", t.id)
    with pytest.raises(ValidationError):
        svc.bulk([1], "tag", None)
    with pytest.raises(ValidationError):
        svc.tag_messages([], t.id)
    with pytest.raises(ValidationError):
        svc.tag_messages(list(range(1, 5003)), t.id)
    assert "tags.changed" in app.state.mh.bus.kinds()


def test_t_tag_01_management_page(app: Any, browser: TestClient) -> None:
    page = browser.get("/ui/tags")
    assert page.status_code == 200 and "<html" in page.text and 'id="tag-manager"' in page.text
    assert page.text.count('name="color"') >= 12  # the palette on the create form

    r = browser.post("/ui/tags", data={"name": "Work", "color": PALETTE_COLORS[3]}, headers=HX)
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "tags-changed"
    assert "Created tag" in r.text and 'aria-label="Tag: Work"' in r.text
    dup = browser.post("/ui/tags", data={"name": "work"}, headers=HX)
    assert "already exists" in dup.text and 'role="alert"' in dup.text
    assert "HX-Trigger" not in dup.headers
    tid = tags_svc(app).find("Work").id  # type: ignore[union-attr]

    r = browser.post(
        f"/ui/tags/{tid}", data={"name": "Office", "color": PALETTE_COLORS[9]}, headers=HX
    )
    assert "Saved tag" in r.text and 'aria-label="Tag: Office"' in r.text
    assert f"--tag-color: {PALETTE_COLORS[9]}" in r.text
    bad = browser.post(f"/ui/tags/{tid}", data={"name": "Office", "color": "#zzzzzz"}, headers=HX)
    assert "colour must look like" in bad.text

    confirm = browser.get(f"/ui/tags/{tid}/delete", headers=HX).text
    assert "not used on any message" in confirm
    gone = browser.post(f"/ui/tags/{tid}/delete", data={"confirm": "0"}, headers=HX).text
    assert "Deleted tag" in gone and "No tags yet" in gone
    assert "no longer exists" in browser.get(f"/ui/tags/{tid}/delete", headers=HX).text
    assert "no longer exists" in browser.post(f"/ui/tags/{tid}/delete", headers=HX).text
    assert browser.get("/ui/tags/manager", headers=HX).status_code == 200


# -- TAG-2: one message row, never the whole thread; aggregate in the conversation -------------


def test_t_tag_02_tagging_a_reply_tags_only_that_reply(app: Any, browser: TestClient) -> None:
    sessions = app.state.mh.sessions
    with sessions() as s, s.begin():
        bind(s)
        f = FolderFactory(account=AccountFactory())
        thread = [
            MessageFactory(folder=f, subject="Plan", thread_key="<root@x>", is_read=True).id
            for _ in range(4)
        ]
    for mid in thread:
        with_body(sessions, mid)
    reply3 = sorted(thread, key=lambda i: -i)[2]  # factory dates: higher id = older
    tid = tags_svc(app).create("Urgent").id

    r = browser.post(f"/ui/tags/message/{reply3}/add/{tid}", headers=HX)
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "tags-changed"
    assert message_tags(sessions) == {(reply3, tid)}
    header = r.text.split('class="reader-actions"')[0]
    assert 'aria-label="Tag: Urgent"' in header
    assert 'aria-pressed="true"' in r.text  # the toggle in the Tag menu

    other = next(i for i in thread if i != reply3)
    view = browser.get(f"/ui/reader/{other}", headers=HX).text
    assert 'aria-label="Tag: Urgent"' not in view.split('class="reader-actions"')[0]
    assert 'aria-label="Tag in this conversation: Urgent"' in view  # aggregate, lighter chip
    assert "tag-chip-aggregate" in view
    item = re.search(rf'data-thread-message="{reply3}">(.*?)</span>\s*</li>', view, re.S)
    assert item and 'aria-label="Tag: Urgent"' in item.group(1)

    got = browser.get(f"/api/v1/messages?accounts=all&tags={tid}").json()["items"]
    assert [m["id"] for m in got] == [reply3]
    lst = browser.get(f"/ui/inbox/list?folder=inbox&tags={tid}", headers=HX).text
    assert re.findall(r'data-message-id="(\d+)"', lst) == [str(reply3)]
    assert 'aria-label="Remove tag filter Urgent"' in lst

    # Remove again; create-by-name reuses the existing tag; bad names are reported.
    browser.post(f"/ui/tags/message/{reply3}/remove/{tid}", headers=HX)
    assert message_tags(sessions) == set()
    r = browser.post(f"/ui/tags/message/{other}/new", data={"name": " urgent "}, headers=HX)
    assert message_tags(sessions) == {(other, tid)}
    r = browser.post(f"/ui/tags/message/{other}/new", data={"name": "  "}, headers=HX)
    assert 'role="alert"' in r.text and "must not be empty" in r.text
    assert "HX-Trigger" not in r.headers
    assert browser.post(f"/ui/tags/message/99999/add/{tid}", headers=HX).status_code == 404


# -- T-TAG-03 / T-FLT-01 -----------------------------------------------------------------------


def test_t_tag_03_tag_filter_respects_scope_and_combines(app: Any, browser: TestClient) -> None:
    sessions = app.state.mh.sessions
    w = seed(sessions)
    svc = tags_svc(app)
    invoice, paid = svc.create("Invoice").id, svc.create("Paid").id
    a1, a2 = w.msgs[w.a][:2]
    c1, c2 = w.msgs[w.c][:2]
    b1 = w.msgs[w.b][0]
    svc.tag_messages([a1, a2, c1, c2], invoice)
    svc.tag_messages([a1, c2, b1], paid)

    with sessions() as s:
        mail = MailService(s)

        def ids(scope: AccountScope, *tags: int) -> set[int]:
            page = mail.list_messages(scope, filters=MessageFilters(tag_ids=frozenset(tags)))
            return {r.id for r in page.items}

        assert ids(AccountScope.of(w.a), invoice) == {a1, a2}
        assert ids(AccountScope.of(w.a, w.c), invoice) == {a1, a2, c1, c2}
        assert ids(AccountScope.all(), invoice) == {a1, a2, c1, c2}
        assert ids(AccountScope.of(w.a, w.c), invoice, paid) == {a1, c2}  # ALL selected tags
        assert ids(AccountScope.of(w.a), invoice, paid) == {a1}
        assert ids(AccountScope.of(w.b), invoice) == set()
        assert ids(AccountScope.of(w.b), paid) == {b1}
        assert ids(AccountScope.all(), invoice, 9999) == set()  # unknown tag: nothing matches
        assert {r.id for r in mail.list_messages(AccountScope.of(w.a)).items} == set(w.msgs[w.a])

    def api(accounts: str, tags: str) -> set[int]:
        r = browser.get(f"/api/v1/messages?accounts={accounts}&tags={tags}")
        assert r.status_code == 200, r.text
        return {m["id"] for m in r.json()["items"]}

    assert api(f"{w.a}", f"{invoice}") == {a1, a2}
    assert api(f"{w.a},{w.c}", f"{invoice}") == {a1, a2, c1, c2}
    assert api(f"{w.a},{w.c}", f"{invoice},{paid}") == {a1, c2}
    assert browser.get("/api/v1/messages?tags=x").status_code == 400

    # The inbox UI uses the saved scope.
    browser.put("/api/v1/scope", json={"account_ids": [w.a, w.c]})
    lst = browser.get(f"/ui/inbox/list?tags={paid},{invoice}", headers=HX).text
    assert {int(x) for x in re.findall(r'data-message-id="(\d+)"', lst)} == {a1, c2}
    assert f'data-tags="{min(paid, invoice)},{max(paid, invoice)}"' in lst


def test_t_flt_01_tags_respect_scope(app: Any, browser: TestClient) -> None:
    w = seed(app.state.mh.sessions)
    svc = tags_svc(app)
    invoice = svc.create("Invoice").id
    svc.tag_messages([*w.msgs[w.a][:2], *w.msgs[w.b][:3], w.msgs[w.c][0]], invoice)

    def count(accounts: str | None) -> tuple[int, int]:
        q = "" if accounts is None else f"?accounts={accounts}"
        t = browser.get(f"/api/v1/tags{q}").json()[0]
        return t["count"], t["usage"]

    assert count(f"{w.a}") == (2, 6)
    assert count(f"{w.a},{w.c}") == (3, 6)
    assert count("all") == (6, 6)
    assert browser.get(f"/api/v1/tags/{invoice}?accounts={w.b}").json()["count"] == 3

    browser.put("/api/v1/scope", json={"account_ids": [w.b]})
    assert count(None) == (3, 6)  # saved scope
    side = browser.get("/ui/tags/sidebar", headers=HX).text
    assert re.search(r'data-tag-filter="\d+".*?<span class="count">3</span>', side, re.S)
    assert "Show messages tagged Invoice (3)" in side
    items = browser.get(f"/api/v1/messages?tags={invoice}").json()["items"]
    assert {m["account_id"] for m in items} == {w.b}
    assert {m["id"] for m in items} == set(w.msgs[w.b][:3])
    # Tagging through another scope never leaks: the list shows B's only.
    lst = browser.get(f"/ui/inbox/list?tags={invoice}", headers=HX).text
    assert {int(x) for x in re.findall(r'data-message-id="(\d+)"', lst)} == set(w.msgs[w.b][:3])
    # Tagging a message outside the saved scope from the UI is refused.
    out_of_scope = w.msgs[w.a][3]
    assert (
        browser.post(f"/ui/tags/message/{out_of_scope}/add/{invoice}", headers=HX).status_code
        == 404
    )


# -- T-TAG-04 ---------------------------------------------------------------------------------


def _snapshot(sessions: sessionmaker[Session]) -> list[tuple[Any, ...]]:
    with sessions() as s:
        return [
            (m.id, m.folder_id, m.account_id, m.remote_id, m.is_read, m.is_flagged, m.subject)
            for m in s.scalars(select(Message).order_by(Message.id))
        ]


def test_t_tag_04_delete_warns_with_usage_then_removes_everywhere(
    app: Any, browser: TestClient
) -> None:
    sessions = app.state.mh.sessions
    with sessions() as s, s.begin():
        bind(s)
        f = FolderFactory(account=AccountFactory())
        ids = [
            MessageFactory(folder=f, is_read=i % 2 == 0, is_flagged=i % 3 == 0).id
            for i in range(60)
        ]
    svc = tags_svc(app)
    doomed, keep = svc.create("Old project").id, svc.create("Keep").id
    tagged = ids[:50]
    r = browser.post(
        "/api/v1/messages/bulk", json={"ids": tagged, "action": "tag", "tag_id": doomed}
    )
    assert r.status_code == 200 and len(r.json()["applied"]) == 50
    assert r.json()["accounts"][0]["operations"] == []  # local only: no outbox
    svc.tag_messages(ids[40:55], keep)
    before = _snapshot(sessions)

    assert browser.get(f"/api/v1/tags/{doomed}").json()["usage"] == 50
    assert svc.usage(doomed) == 50
    r = browser.delete(f"/api/v1/tags/{doomed}")
    assert r.status_code == 409 and "50 messages" in r.json()["message"]
    assert browser.delete(f"/api/v1/tags/{doomed}?confirm=49").status_code == 409
    ui = browser.get(f"/ui/tags/{doomed}/delete", headers=HX).text
    assert "is used on 50 messages" in ui and 'name="confirm" value="50"' in ui
    # The usage changed after the warning: the UI warns again instead of deleting.
    stale = browser.post(f"/ui/tags/{doomed}/delete", data={"confirm": "12"}, headers=HX).text
    assert "used on 50 messages" in stale and 'name="confirm" value="50"' in stale
    assert svc.usage(doomed) == 50

    r = browser.delete(f"/api/v1/tags/{doomed}?confirm=50")
    assert r.status_code == 200
    assert r.json() == {"id": doomed, "name": "Old project", "removed_from": 50}
    assert browser.get(f"/api/v1/tags/{doomed}").status_code == 404
    assert all(t != doomed for _, t in message_tags(sessions))
    assert {m for m, t in message_tags(sessions) if t == keep} == set(ids[40:55])
    assert _snapshot(sessions) == before  # same ids, folders, flags, count
    items = browser.get("/api/v1/messages?accounts=all&limit=200").json()["items"]
    assert len(items) == 60 and all(t["id"] != doomed for m in items for t in m["tags"])
    assert browser.delete(f"/api/v1/tags/{doomed}").status_code == 404
    # A tag in use on nothing deletes without confirmation.
    unused = svc.create("Unused").id
    assert browser.delete(f"/api/v1/tags/{unused}").json()["removed_from"] == 0


# -- escaping ------------------------------------------------------------------------------------


def test_tag_names_are_escaped_everywhere(app: Any, browser: TestClient) -> None:
    sessions = app.state.mh.sessions
    w = seed(sessions)
    mid = w.msgs[w.a][0]
    with_body(sessions, mid)
    tid = browser.post("/api/v1/tags", json={"name": EVIL}).json()["id"]
    browser.put(f"/api/v1/messages/{mid}/tags/{tid}")
    escaped = "&lt;img src=x onerror=alert(1)&gt;"
    pages = {
        "list": browser.get(f"/ui/inbox/list?tags={tid}", headers=HX).text,
        "sidebar": browser.get("/ui/tags/sidebar", headers=HX).text,
        "manager": browser.get("/ui/tags").text,
        "reader": browser.get(f"/ui/reader/{mid}", headers=HX).text,
        "confirm": browser.get(f"/ui/tags/{tid}/delete", headers=HX).text,
    }
    for name, html in pages.items():
        assert "<img src=x" not in html, name
        assert escaped in html, name
    assert browser.get(f"/api/v1/messages/{mid}").json()["tags"][0]["name"] == EVIL


# -- bulk tagging ---------------------------------------------------------------------------------


def test_bulk_tag_and_untag_api_and_inbox_toolbar(app: Any, browser: TestClient) -> None:
    sessions = app.state.mh.sessions
    w = seed(sessions)
    tid = tags_svc(app).create("Read later").id
    picked = [w.msgs[w.a][0], w.msgs[w.c][1], 99999]
    r = browser.post("/api/v1/messages/bulk", json={"ids": picked, "action": "tag", "tag_id": tid})
    body = r.json()
    assert body["applied"] == sorted(picked[:2]) and body["missing"] == [99999]
    assert [a["account_id"] for a in body["accounts"]] == [w.a, w.c]
    assert (
        browser.post("/api/v1/messages/bulk", json={"ids": [1], "action": "tag"}).status_code == 400
    )
    r = browser.post(
        "/api/v1/messages/bulk", json={"ids": picked[:1], "action": "untag", "tag_id": tid}
    )
    assert r.json()["applied"] == picked[:1]
    assert message_tags(sessions) == {(picked[1], tid)}

    lst = browser.get("/ui/inbox/list", headers=HX).text
    assert 'value="tag"' in lst and 'value="untag"' in lst and 'name="new_tag"' in lst
    assert f'<option value="{tid}">Read later</option>' in lst

    form = {
        "folder": "inbox",
        "ids": [str(i) for i in w.msgs[w.b]],
        "action": "tag",
        "new_tag": "Bills",
    }
    r = browser.post("/ui/inbox/bulk", data=form, headers=HX)
    assert r.headers["HX-Trigger"] == "tag-counts-changed"
    assert "Tagged 4 messages “Bills”." in r.text
    bills = tags_svc(app).find("bills")
    assert bills is not None
    for m in w.msgs[w.b]:
        assert 'aria-label="Tag: Bills"' in _row(r.text, m)

    form = {"ids": [str(w.msgs[w.b][0])], "action": "untag", "tag_id": str(bills.id)}
    r = browser.post("/ui/inbox/bulk", data=form, headers=HX)
    assert "Removed “Bills” from 1 message." in r.text
    r = browser.post("/ui/inbox/bulk", data={"ids": ["1"], "action": "tag"}, headers=HX)
    assert "Choose a tag first." in r.text
    r = browser.post(
        "/ui/inbox/bulk", data={"ids": ["1"], "action": "tag", "tag_id": "x"}, headers=HX
    )
    assert "Choose a tag first." in r.text
    r = browser.post(
        "/ui/inbox/bulk", data={"ids": ["99999"], "action": "tag", "tag_id": str(tid)}, headers=HX
    )
    assert "1 selected messages no longer exist." in r.text


def test_list_tags_without_n_plus_one(app: Any) -> None:
    sessions = app.state.mh.sessions
    w = seed(sessions, per_account=40)
    svc = tags_svc(app)
    for n in range(5):
        t = svc.create(f"t{n}").id
        svc.tag_messages([m for ms in w.msgs.values() for m in ms][n::3], t)
    engine = sessions.kw["bind"]
    statements: list[str] = []

    def count(*args: Any) -> None:
        statements.append(str(args[2]))

    with sessions() as s:
        event.listen(engine, "before_cursor_execute", count)
        try:
            page = MailService(s).list_messages(AccountScope.all(), limit=100)
        finally:
            event.remove(engine, "before_cursor_execute", count)
    assert len(page.items) == 100 and sum(len(r.tags) for r in page.items) > 50
    assert len(statements) <= 3, statements


def test_home_deep_link_and_bad_params(app: Any, browser: TestClient) -> None:
    tid = tags_svc(app).create("Deep").id
    assert f"tags={tid}" in browser.get(f"/?tags={tid}").text
    assert browser.get("/?tags=nope").status_code == 200  # falls back to the plain inbox
    assert 'id="tag-sidebar"' in browser.get("/").text


# -- keeping tags when rows are removed and come back (TAG-4, storage/tagkeep.py) -----------------


def test_tagkeep_parks_and_restores_by_message_id(sessions: sessionmaker[Session]) -> None:
    clock = FakeClock()
    now = clock.now()
    with sessions() as s, s.begin():
        bind(s)
        acct, other = AccountFactory(), AccountFactory()
        f = FolderFactory(account=acct)
        fo = FolderFactory(account=other)
        tag = Tag(name="Keep", name_key="keep", color="#b91c1c", created_at=now)
        s.add(tag)
        s.flush()
        m = MessageFactory(folder=f, message_id_header="<same@x>")
        twin_other_account = MessageFactory(folder=fo, message_id_header="<same@x>")
        s.add(MessageTag(message_id=m.id, tag_id=tag.id, created_at=now))
        s.flush()
        assert retain_tags(s, [m.id], now) == 1
        s.delete(m)
        s.flush()
        parked = s.scalars(select(TagRetained)).all()
        assert [(p.account_id, p.message_id_header) for p in parked] == [(acct.id, "<same@x>")]
        assert retain_tags(s, [], now) == 0
        assert retain_tags(s, [twin_other_account.id], now) == 0  # untagged: nothing to keep

        # The same message comes back twice (two folders): only the first copy gets the tag,
        # the other account's copy never does.
        back1 = MessageFactory(folder=f, message_id_header="<same@x>")
        back2 = MessageFactory(folder=f, message_id_header="<same@x>")
        assert restore_tags(s, [back2, back1], now) == 1
        tags = {(a, b) for a, b in s.execute(select(MessageTag.message_id, MessageTag.tag_id))}
        assert tags == {(back1.id, tag.id)}
        assert s.scalar(select(func.count()).select_from(TagRetained)) == 0
        assert restore_tags(s, [back1], now) == 0
        assert restore_tags(s, [], now) == 0

        # Deleting one copy while another live copy exists moves the tag to that copy.
        assert retain_tags(s, [back1.id], now) == 1
        s.delete(back1)
        s.flush()
        tags = {(a, b) for a, b in s.execute(select(MessageTag.message_id, MessageTag.tag_id))}
        assert tags == {(back2.id, tag.id)}
        assert s.scalar(select(func.count()).select_from(TagRetained)) == 0

        # Parked tags expire.
        retain_tags(s, [back2.id], now)
        assert s.scalar(select(func.count()).select_from(TagRetained)) == 1
        retain_tags(s, [], now + RETAIN_FOR + timedelta(days=1))
        assert s.scalar(select(func.count()).select_from(TagRetained)) == 0


def test_tag_survives_delete_for_good_then_seen_again(
    sessions: sessionmaker[Session], clock: FakeClock
) -> None:
    with sessions() as s, s.begin():
        bind(s)
        acct = AccountFactory()
        FolderFactory(account=acct)
        trash = FolderFactory(account=acct, remote_id="Trash", name="Trash", role="trash")
        m = MessageFactory(folder=trash, message_id_header="<gone@x>", remote_id="7:1")
        mid, trash_id, account_id = m.id, trash.id, acct.id
    svc = TagService(sessions, clock)
    tid = svc.create("Proof").id
    svc.tag_messages([mid], tid)
    MailActions(sessions, clock).bulk([mid], "delete")  # in Trash: deleted for good
    with sessions() as s, s.begin():
        assert s.get(Message, mid) is None
        bind(s)
        again = MessageFactory(
            folder=s.get(Folder, trash_id), message_id_header="<gone@x>", account_id=account_id
        )
        restore_tags(s, [again], clock.now())
        new_id = again.id
    assert svc.tags_for([new_id])[new_id][0].name == "Proof"
