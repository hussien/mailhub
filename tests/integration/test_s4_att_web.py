"""Attachments of Outlook on the web copies, server side (T-WEB-53..56, T-FLT-01 extended).

The desktop window posts what Outlook's own page listed for an item (names, sizes, types and
Outlook's attachment ids, never bytes); these tests post batches like it does and check the
``attachment`` rows, ``has_attachments``, the scope, replacement and re-ingest.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from mailhub.domain.errors import ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.services.attachments import AttachmentFilter
from mailhub.storage.models import Attachment, Message, MessageBody
from tests.integration.test_s4_web_mail import _api, _mail_account, _web, conv, item, post, rows

pytestmark = pytest.mark.integration

PDF = {
    "name": "invoice-march.pdf",
    "size": 52000,
    "content_type": "application/pdf",
    "inline": False,
    "content_id": None,
    "ref": "AAMkATT1=",
}
LOGO = {
    "name": "image001.png",
    "size": 900,
    "content_type": "image/png",
    "inline": True,
    "content_id": "image001.png@01DB",
    "ref": "AAMkATT2=",
}
SHEET = {
    "name": "budget.xlsx",
    "size": 8000,
    "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "ref": "AAMkATT3=",
}


def atts(app: Any, message_id: int) -> list[Attachment]:
    with app.state.mh.sessions() as s:
        out = list(
            s.scalars(
                select(Attachment)
                .where(Attachment.message_id == message_id)
                .order_by(Attachment.part_index)
            )
        )
        s.expunge_all()
        return out


def body_list(app: Any, message_id: int) -> list[dict[str, Any]]:
    with app.state.mh.sessions() as s:
        b = s.get(MessageBody, message_id)
        return list(b.attachments) if b else []


def test_t_web_53_attachment_rows_written_for_a_copy(app: Any, browser: TestClient) -> None:
    wid = _web(browser, app)
    api = _api(app)
    post(
        api,
        wid,
        [
            item(
                "i1",
                "c1",
                "Invoice March",
                "2026-03-01T10:00:00Z",
                "<p>see attached</p>",
                attachments=[PDF, LOGO, {"name": 7}],  # a bad entry is left out
            ),
            item("i2", "c2", "Logo only", "2026-03-02T10:00:00Z", "<p>x</p>", attachments=[LOGO]),
            item("i3", "c3", "Unknown", "2026-03-03T10:00:00Z", "<p>y</p>"),
        ],
    )
    i1, i2, i3 = rows(app, wid)
    got = atts(app, i1.id)
    assert [(a.part_index, a.filename, a.remote_ref, a.inline) for a in got] == [
        (0, "invoice-march.pdf", "AAMkATT1=", False),
        (1, "image001.png", "AAMkATT2=", True),
    ]
    assert got[0].account_id == wid and got[0].size == 52000
    assert got[1].content_id == "image001.png@01DB"
    assert i1.has_attachments and not i2.has_attachments and not i3.has_attachments
    assert atts(app, i3.id) == []
    # The cached body lists them too (the reader and search's attachment type read it).
    assert [a["filename"] for a in body_list(app, i1.id)] == ["invoice-march.pdf", "image001.png"]
    # Read-only for the viewer: the bytes stay with Outlook.
    svc = app.state.mh.attachments
    row = svc.get(got[0].id, AccountScope.all())
    assert row.read_only and row.kind.value == "pdf"
    with pytest.raises(ValidationError, match="with Outlook"):
        asyncio.run(svc.content(got[0].id, AccountScope.all()))
    # Search: the file name, has:attachment and the attachment type find the copy.
    found = browser.get("/api/v1/search", params={"q": "invoice", "accounts": "all"}).json()
    assert i1.id in [h["id"] for h in found["items"]]
    for params, want in (
        ({"attachment_type": "pdf"}, [i1.id]),
        ({"attachment_type": "image"}, []),  # an inline image is not an attachment
        ({"has_attachment": "true"}, [i1.id]),
    ):
        r = browser.get("/api/v1/search", params={"accounts": str(wid), **params})
        assert r.status_code == 200, r.text
        assert [h["id"] for h in r.json()["items"]] == want, params


def test_t_flt_01_web_copy_attachments_follow_the_scope(app: Any, browser: TestClient) -> None:
    wid = _web(browser, app)
    other = _web(browser, app, "me@mcgill.ca")
    gmail = _mail_account(app)
    api = _api(app)
    post(api, wid, [item("i1", "c1", "A", "2026-03-01T10:00:00Z", "<p/>", attachments=[PDF])])
    post(api, other, [item("j1", "d1", "B", "2026-03-01T11:00:00Z", "<p/>", attachments=[SHEET])])
    svc = app.state.mh.attachments
    assert [r.filename for r in svc.find(AccountScope.of(wid))] == ["invoice-march.pdf"]
    assert [r.filename for r in svc.find(AccountScope.of(other, gmail))] == ["budget.xlsx"]
    assert {r.filename for r in svc.find(AccountScope.all())} == {
        "invoice-march.pdf",
        "budget.xlsx",
    }
    assert [r.filename for r in svc.find(AccountScope.all(), AttachmentFilter(type="pdf"))] == [
        "invoice-march.pdf"
    ]
    j1 = rows(app, other)[0]
    assert svc.for_message(j1.id, AccountScope.of(wid)) == []


def test_t_web_54_newer_batch_replaces_and_reingest_is_stable(
    app: Any, browser: TestClient
) -> None:
    wid = _web(browser, app)
    api = _api(app)
    msg = item("i1", "c1", "Invoice", "2026-03-01T10:00:00Z", "<p/>", attachments=[PDF, SHEET])
    assert post(api, wid, [msg])["inserted"] == 1
    m = rows(app, wid)[0]
    first = [a.id for a in atts(app, m.id)]
    # The same list again: nothing changes (same rows).
    again = post(api, wid, [msg])
    assert again["updated"] == 0
    assert [a.id for a in atts(app, m.id)] == first
    # A listing without attachments ("not known") leaves them as they are.
    listing = dict(msg)
    del listing["attachments"]
    del listing["body"]
    post(api, wid, [listing])
    assert len(atts(app, m.id)) == 2
    # A newer list replaces them, in its order.
    got = post(api, wid, [dict(msg, attachments=[SHEET, LOGO])])
    assert got["updated"] == 1
    assert [(a.part_index, a.filename) for a in atts(app, m.id)] == [
        (0, "budget.xlsx"),
        (1, "image001.png"),
    ]
    assert [a["filename"] for a in body_list(app, m.id)] == ["budget.xlsx", "image001.png"]
    found = browser.get("/api/v1/search", params={"q": "budget", "accounts": "all"}).json()
    assert [h["id"] for h in found["items"]] == [m.id]
    # Only inline left: no longer "has attachments".
    post(api, wid, [dict(msg, attachments=[LOGO])])
    assert not rows(app, wid)[0].has_attachments
    # Without its body too (an attachment list on its own updates the copy).
    no_body = dict(msg, attachments=[PDF])
    del no_body["body"]
    assert post(api, wid, [no_body])["updated"] == 1
    assert rows(app, wid)[0].has_attachments
    assert [a.filename for a in atts(app, m.id)] == ["invoice-march.pdf"]


def test_t_web_55_rows_follow_the_copy_and_go_with_it(app: Any, browser: TestClient) -> None:
    wid = _web(browser, app)
    api = _api(app)
    # A conversation row that came with an attachment list (from a page that showed one).
    post(api, wid, [conv("c1", "Invoice", "2026-03-01T10:00:00Z", attachments=[PDF])])
    placeholder = rows(app, wid)[0]
    assert placeholder.has_attachments and len(atts(app, placeholder.id)) == 1
    # Its message arrives without a list: the rows move to it.
    post(api, wid, [item("i1", "c1", "Invoice", "2026-03-01T10:00:00Z", "<p>text</p>")])
    (m,) = rows(app, wid)
    assert m.remote_id == "i1" and m.has_attachments
    moved = atts(app, m.id)
    assert [(a.filename, a.remote_ref, a.part_index) for a in moved] == [
        ("invoice-march.pdf", "AAMkATT1=", 0)
    ]
    assert atts(app, placeholder.id) == []
    assert app.state.mh.web_mail.replacement(placeholder.id) == m.id
    # A conversation row replaced by messages with their own lists: theirs win.
    post(api, wid, [conv("c2", "Budget", "2026-03-02T10:00:00Z", attachments=[PDF])])
    c2 = next(r for r in rows(app, wid) if r.remote_id == "conv:c2")
    post(
        api,
        wid,
        [item("j1", "c2", "Budget", "2026-03-02T10:00:00Z", "<p/>", attachments=[SHEET])],
    )
    j1 = next(r for r in rows(app, wid) if r.remote_id == "j1")
    assert [a.filename for a in atts(app, j1.id)] == ["budget.xlsx"]
    assert atts(app, c2.id) == []
    # A listing that no longer has a message removes it and its attachment rows.
    post(
        api,
        wid,
        [conv("c2", "Budget", "2026-03-02T10:00:00Z")],
        listing={"oldest": "2026-01-01T00:00:00Z"},
    )
    assert atts(app, m.id) == []
    with app.state.mh.sessions() as s:
        assert s.get(Message, m.id) is None
        left = s.scalars(select(Attachment).where(Attachment.account_id == wid)).all()
        assert [a.filename for a in left] == ["budget.xlsx"]


def test_t_web_56_switch_off_removes_attachment_rows(app: Any, browser: TestClient) -> None:
    wid = _web(browser, app)
    api = _api(app)
    post(api, wid, [item("i1", "c1", "A", "2026-03-01T10:00:00Z", "<p/>", attachments=[PDF])])
    app.state.mh.web_mail.set_enabled(wid, False)
    with app.state.mh.sessions() as s:
        assert s.scalars(select(Attachment).where(Attachment.account_id == wid)).all() == []


def test_t_srch_04_attachment_type_finds_copies_listed_without_text(
    app: Any, browser: TestClient
) -> None:
    """A conversation row whose files are known but whose text is not collected yet has no
    cached body: the attachment type filter reads the attachment table for it."""
    wid = _web(browser, app)
    post(
        _api(app),
        wid,
        [conv("c9", "Budget", "2026-03-04T10:00:00Z", attachments=[SHEET])],
    )
    (row,) = rows(app, wid)
    assert body_list(app, row.id) == []
    for params, want in (
        ({"attachment_type": "spreadsheet"}, [row.id]),
        ({"attachment_type": "pdf"}, []),  # its files are known: no "might have" guess
    ):
        r = browser.get("/api/v1/search", params={"accounts": str(wid), **params})
        assert r.status_code == 200, r.text
        assert [h["id"] for h in r.json()["items"]] == want, params
