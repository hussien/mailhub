"""Sprint 4 rich editor, server side: HTML drafts (sanitized on every save and before sending),
multipart/alternative sending with inline cid: images (T-MAIL-07), RTL, HTML reply quoting
and signatures, the image upload routes, and the unchanged conflict (T-MAIL-06) and
idempotent send (T-OUT-04) rules for HTML drafts."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import select
from starlette.testclient import TestClient

from mailhub.domain.errors import NotFound, ValidationError
from mailhub.services.compose import ComposeService, DraftChanges, DraftFields
from mailhub.storage.models import Account, AccountKind, DraftImage, Folder, Message, MessageBody
from mailhub.storage.models import Draft as DraftRow
from tests.fixtures.send import api_send, send_confirmed
from tests.greenmail import GreenMail
from tests.integration.conftest import Hub
from tests.integration.test_s1_accounts import add
from tests.integration.test_s2_compose import compose, ops, parsed

pytestmark = pytest.mark.integration
NOW = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
ARABIC = "مرحبا بالعالم"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAEAQMAAACTPww9AAAAA1BMVEX/AAAZ4gk3AAAAC0lEQVQI12NgwAUAABAAAU"
    "nDdQkAAAAASUVORK5CYII="
)
GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,"
GIF_B64 = base64.b64encode(GIF).decode()
HOSTILE = (
    '<div onclick="alert(1)">Hi <b>there</b></div><script>alert(2)</script>'
    '<a href="javascript:alert(3)">bad</a><a href="https://ok.test">good</a>'
    '<iframe src="https://evil.test"></iframe><img src="https://tracker.test/p.gif">'
    '<form action="https://evil.test"><input name="pw"></form>'
    '<div style="background:url(https://evil.test/x); color: red">styled</div>'
)


def _hostile_gone(html: str) -> None:
    for bad in (
        "onclick",
        "<script",
        "alert(",
        "javascript:",
        "<iframe",
        "evil.test",
        "tracker.test",
        "<form",
        "<input",
        "url(",
    ):
        assert bad not in html, bad


async def _deliver(hub: Hub, greenmail: GreenMail, account_id: int, rcpt: Any) -> EmailMessage:
    hub.clock.advance(timedelta(seconds=11))  # past the undo window (10 s by default)
    await hub.sync(account_id)
    (raw,) = greenmail.fetch_all(rcpt)
    return parsed(raw)


# -- sending -----------------------------------------------------------------------------------


async def test_t_mail_07_html_draft_sent_as_alternative_with_inline_image(
    hub: Hub, greenmail: GreenMail
) -> None:
    box, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, box)
    svc = compose(hub)
    d = svc.new_draft(a)
    assert d.body_html is not None  # new drafts are HTML
    cid = svc.add_image(d.id, "image/png", PNG, "dot.png")
    assert svc.add_image(d.id, "image/png", PNG) == cid  # same bytes, same part
    html = (
        f"<div><b>Bold</b> and <i>italic</i></div><ul><li>one</li></ul>"
        f'<div dir="rtl">{ARABIC}</div><div dir="auto">שלום</div>'
        f'<table border="1"><tr><td>a</td><td>b</td></tr></table>'
        f'<div><img src="cid:{cid}" alt="dot"></div>'
    )
    d = svc.update(d.id, d.version, DraftChanges(to=[rcpt.email], subject="Rich", body_html=html))
    assert d.body_html is not None and f'src="cid:{cid}"' in d.body_html
    assert "Bold and italic" in d.body_text and "- one" in d.body_text and ARABIC in d.body_text
    result = send_confirmed(svc, d.id)

    m = await _deliver(hub, greenmail, a, rcpt)
    assert m["Message-ID"] == result.message_id
    assert m.get_content_type() == "multipart/alternative"
    text_part, related = m.get_payload()  # type: ignore[misc]
    assert text_part.get_content_type() == "text/plain"
    assert ARABIC in text_part.get_content() and "a | b" in text_part.get_content()
    assert related.get_content_type() == "multipart/related"
    html_part, image = related.get_payload()
    sent = html_part.get_content()
    assert sent.startswith("<!DOCTYPE html>")
    assert f'<div dir="rtl">{ARABIC}</div>' in sent
    assert '<div dir="rtl">שלום</div>' in sent  # dir="auto" made explicit for old clients
    assert "<b>Bold</b>" in sent and "<table" in sent and f'src="cid:{cid}"' in sent
    assert image["Content-ID"] == f"<{cid}>"
    assert image.get_content_type() == "image/png" and image.get_content() == PNG


async def test_s4_editor_unreferenced_images_are_not_sent_and_text_only_stays_plain(
    hub: Hub, greenmail: GreenMail
) -> None:
    box, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, box)
    svc = compose(hub)
    d = svc.new_draft(a)
    svc.add_image(d.id, "image/gif", GIF)  # pasted, then deleted from the text
    d = svc.update(d.id, 1, DraftChanges(to=[rcpt.email], body_html="<div>no images</div>"))
    send_confirmed(svc, d.id)
    m = await _deliver(hub, greenmail, a, rcpt)
    assert m.get_content_type() == "multipart/alternative"
    assert [p.get_content_type() for p in m.get_payload()] == ["text/plain", "text/html"]  # type: ignore[union-attr]

    rcpt2 = greenmail.new_mailbox()
    d2 = svc.new_draft(a)
    d2 = svc.update(d2.id, 1, DraftChanges(to=[rcpt2.email], body_text="just text"))
    assert d2.body_html is None  # plain-text mode
    send_confirmed(svc, d2.id)
    m2 = await _deliver(hub, greenmail, a, rcpt2)
    assert m2.get_content_type() == "text/plain" and m2.get_content().strip() == "just text"


async def test_t_sec_04_hostile_html_cleaned_before_storage_and_before_sending(
    hub: Hub, greenmail: GreenMail
) -> None:
    box, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    a = await add(hub, box)
    svc = compose(hub)
    d = svc.new_draft(a)
    d = svc.update(d.id, 1, DraftChanges(to=[rcpt.email], body_html=HOSTILE))
    assert d.body_html is not None
    _hostile_gone(d.body_html)
    assert "<b>there</b>" in d.body_html and 'href="https://ok.test"' in d.body_html
    assert "color: red" in d.body_html
    # Even if hostile HTML reached the row some other way, sending cleans it again.
    with hub.sessions() as s, s.begin():
        row = s.get(DraftRow, d.id)
        assert row is not None
        row.body_html = HOSTILE + '<img src="cid:not-ours@x">'
    send_confirmed(svc, d.id)
    m = await _deliver(hub, greenmail, a, rcpt)
    html_part = m.get_body(("html",))
    assert html_part is not None
    sent = html_part.get_content()
    _hostile_gone(sent)
    assert "not-ours" not in sent and "<b>there</b>" in sent


# -- replies: HTML quote, inline images of the original, signatures --------------------------


async def test_t_mail_04_reply_quotes_original_html_with_its_inline_image(
    hub: Hub, greenmail: GreenMail
) -> None:
    b_box, ext = greenmail.new_mailbox(), greenmail.new_mailbox()
    b = await add(hub, b_box)
    orig = EmailMessage()
    orig["From"] = f"Carol <{ext.email}>"
    orig["To"] = b_box.email
    orig["Subject"] = "Chart"
    orig["Message-ID"] = make_msgid(domain="ext.test")
    orig.set_content("See the chart")
    orig.add_alternative(
        '<p>See the <b>chart</b></p><img src="cid:chart@ext"><img src="https://tracker.test/t.gif">'
        f'<p dir="rtl">{ARABIC}</p><script>alert(1)</script>',
        subtype="html",
    )
    html_part = orig.get_payload()[1]  # type: ignore[index]
    html_part.add_related(PNG, "image", "png", cid="<chart@ext>")
    greenmail.append(b_box, orig.as_bytes(), when=hub.clock.now())
    await hub.sync(b)
    (msg,) = hub.messages(b)
    svc = compose(hub)

    reply = await svc.reply_draft(msg.id, "reply")
    assert reply.body_html is not None
    assert "wrote:</div><blockquote" in reply.body_html
    assert "<b>chart</b>" in reply.body_html and f'<p dir="rtl">{ARABIC}</p>' in reply.body_html
    assert "tracker.test" not in reply.body_html and "<script" not in reply.body_html
    with hub.sessions() as s:
        (img,) = s.scalars(select(DraftImage).where(DraftImage.draft_id == reply.id)).all()
    assert img.data == PNG and f'src="cid:{img.cid}"' in reply.body_html
    assert "> See the chart" in reply.body_text
    assert "wrote:\n> See the chart" in reply.body_text

    fwd = await svc.reply_draft(msg.id, "forward")
    assert fwd.body_html is not None
    assert "---------- Forwarded message ----------" in fwd.body_html
    assert "<b>chart</b>" in fwd.body_html and "<blockquote" not in fwd.body_html


def _seed_two_accounts(app: FastAPI) -> dict[str, int]:
    mh = app.state.mh
    with mh.sessions() as s, s.begin():
        a = Account(
            kind=AccountKind.IMAP,
            email="me@a.test",
            display_name="Me at A",
            signature_html="Ada Lovelace\nAnalyst",
            secret_ref="ra",
            created_at=NOW,
        )
        b = Account(
            kind=AccountKind.IMAP,
            email="me@b.test",
            display_name="B",
            signature_html="<b>Bob</b>",
            secret_ref="rb",
            created_at=NOW,
        )
        s.add_all([a, b])
        s.flush()
        f = Folder(account_id=a.id, remote_id="INBOX", name="Inbox", role="inbox")
        s.add(f)
        s.flush()
        m = Message(
            account_id=a.id,
            folder_id=f.id,
            remote_id="1:1",
            message_id_header="<o@ext.test>",
            subject="Plan",
            from_addr="Carol <carol@ext.test>",
            to_addrs="me@a.test",
            date=NOW,
            preview="preview",
        )
        s.add(m)
        s.flush()
        s.add(
            MessageBody(
                message_id=m.id,
                text="",
                html='<div>Cached <i>html</i></div><img src="cid:logo@ext">',
                attachments=[
                    {
                        "filename": "logo.gif",
                        "content_type": "image/gif",
                        "content_id": "<logo@ext>",
                        "inline": True,
                        "data": base64.b64encode(GIF).decode(),
                    },
                    {"filename": "big.pdf", "inline": False},
                ],
                fetched_at=NOW,
            )
        )
        return {"a": a.id, "b": b.id, "msg": m.id}


def test_t_acc_03_html_signature_inserted_and_swapped(app: FastAPI, browser: TestClient) -> None:
    ids = _seed_two_accounts(app)
    d = browser.post("/api/v1/drafts", json={"account_id": ids["a"]}).json()
    sig_a = '<div class="mh-signature" dir="auto">-- <br>Ada Lovelace<br>Analyst</div>'
    assert sig_a in d["body_html"]
    assert d["body_text"] == "\n\n-- \nAda Lovelace\nAnalyst"
    typed = '<div dir="auto">Hello</div>' + d["body_html"]
    d = browser.patch(
        f"/api/v1/drafts/{d['id']}",
        json={"version": 1, "account_id": ids["b"], "body_html": typed},
    ).json()
    assert "Ada" not in d["body_html"] and "<b>Bob</b>" in d["body_html"]
    assert d["body_html"].startswith('<div dir="auto">Hello</div>')
    assert d["body_text"].startswith("Hello") and d["body_text"].endswith("-- \nBob")
    # The form route does the same, and the page shows the HTML in the editor field.
    page = browser.get(f"/ui/compose/draft/{d['id']}", headers={"HX-Request": "true"}).text
    assert 'id="compose-body"' in page and 'name="body_html"' in page
    assert "&lt;b&gt;Bob&lt;/b&gt;" in page  # escaped into the hidden field, never live markup
    assert 'aria-pressed="false"' in page.split('data-ed="plain"')[1][:80]


def test_s4_editor_reply_from_cached_html_copies_inline_images(
    app: FastAPI, browser: TestClient
) -> None:
    ids = _seed_two_accounts(app)
    r = browser.post("/api/v1/drafts", json={"mode": "forward", "reply_to_message_id": ids["msg"]})
    d = r.json()
    assert "Cached <i>html</i>" in d["body_html"]
    assert "Attachments of the original message (not included): big.pdf" in d["body_html"]
    with app.state.mh.sessions() as s:
        (img,) = s.scalars(select(DraftImage).where(DraftImage.draft_id == d["id"])).all()
    assert img.content_type == "image/gif" and f'src="cid:{img.cid}"' in d["body_html"]
    got = browser.get(f"/ui/compose/{d['id']}/images/{img.cid}")
    assert got.status_code == 200 and got.content == GIF
    assert got.headers["content-type"] == "image/gif"
    assert got.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'none'" in got.headers["content-security-policy"]


# -- the editor's routes --------------------------------------------------------------------


def test_s4_editor_image_upload_route(app: FastAPI, browser: TestClient) -> None:
    ids = _seed_two_accounts(app)
    html = browser.get(f"/ui/compose/new?account_id={ids['a']}", headers={"HX-Request": "true"})
    draft_id = int(html.text.split('data-draft-id="')[1].split('"')[0])
    url = f"/ui/compose/{draft_id}/images"

    r = browser.post(url, content=PNG, headers={"Content-Type": "image/png", "X-Filename": "a.png"})
    assert r.status_code == 201
    cid = r.json()["cid"]
    assert r.json()["url"] == f"/ui/compose/{draft_id}/images/{cid}"
    assert browser.get(r.json()["url"]).content == PNG

    bad = browser.post(
        url, content=b"<svg onload=alert(1)>", headers={"Content-Type": "image/svg+xml"}
    )
    assert bad.status_code == 400
    liar = browser.post(url, content=b"<html>not a png", headers={"Content-Type": "image/png"})
    assert liar.status_code == 400 and "not the image" in liar.json()["message"]
    big = browser.post(
        url,
        content=b"\x89PNG\r\n\x1a\n" + b"0" * (5 * 1024 * 1024),
        headers={"Content-Type": "image/png"},
    )
    assert big.status_code == 400
    webp = browser.post(
        url, content=b"RIFF\x00\x00\x00\x00WAVE", headers={"Content-Type": "image/webp"}
    )
    assert webp.status_code == 400
    assert browser.get(f"/ui/compose/{draft_id}/images/nope@x").status_code == 404
    assert (
        browser.post(
            "/ui/compose/9999/images", content=PNG, headers={"Content-Type": "image/png"}
        ).status_code
        == 404
    )

    # A data: image in posted HTML becomes a draft image too (the editor normally uploads).
    form = {
        "version": "1",
        "to": "x@ext.test",
        "subject": "s",
        "body_html": f'<div>pic</div><img src="data:image/gif;base64,{GIF_B64}">',
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    saved = browser.post(f"/ui/compose/{draft_id}/save", data=form, headers=headers).json()
    assert "data:" not in saved["body_html"] and 'src="cid:' in saved["body_html"]
    # The same save again (a retry) changes nothing: the image id is stable.
    again = browser.post(f"/ui/compose/{draft_id}/save", data=form, headers=headers)
    assert again.status_code == 200 and again.json()["version"] == saved["version"]

    # Plain mode: the form sends body_text only, and the draft becomes plain text.
    plain = {"version": str(saved["version"]), "body_text": "plain now"}
    d = browser.post(f"/ui/compose/{draft_id}/save", data=plain, headers=headers).json()
    assert d["body_html"] is None and d["body_text"] == "plain now"
    page = browser.get(f"/ui/compose/draft/{draft_id}", headers={"HX-Request": "true"}).text
    assert 'aria-pressed="true"' in page.split('data-ed="plain"')[1][:80]
    assert "&lt;div dir=&#34;auto&#34;&gt;plain now&lt;/div&gt;" in page

    api_send(browser, draft_id)
    late = browser.post(url, content=GIF, headers={"Content-Type": "image/gif"})
    assert late.status_code == 400 and "already sent" in late.json()["message"]


def test_s4_editor_image_limits(app: FastAPI) -> None:
    ids = _seed_two_accounts(app)
    mh = app.state.mh
    svc = ComposeService(mh.sessions, mh.clock, mh.actions)
    d = svc.new_draft(ids["a"])
    import mailhub.services.compose as mod

    old = mod.MAX_DRAFT_IMAGES
    mod.MAX_DRAFT_IMAGES = 1
    try:
        svc.add_image(d.id, "image/png", PNG)
        with pytest.raises(ValidationError, match="as many images"):
            svc.add_image(d.id, "image/gif", GIF)
    finally:
        mod.MAX_DRAFT_IMAGES = old
    with pytest.raises(NotFound):
        svc.add_image(9999, "image/png", PNG)
    with pytest.raises(NotFound):
        svc.image(d.id, "missing@x")
    # Created through the API with HTML: sanitized straight away.
    created = svc._insert(DraftFields(account_id=ids["a"], body_html=HOSTILE), original=None)
    assert created.body_html is not None
    _hostile_gone(created.body_html)
    created = svc._insert(DraftFields(account_id=ids["a"], body_text="t"), original=None)
    assert created.body_html is None and created.body_text == "t"


# -- T-MAIL-06 and T-OUT-04 with HTML drafts ----------------------------------------------------


def test_t_mail_06_html_draft_conflict_and_idempotent_resave(
    app: FastAPI, browser: TestClient
) -> None:
    ids = _seed_two_accounts(app)
    d = browser.post("/api/v1/drafts", json={"account_id": ids["b"]}).json()
    url = f"/api/v1/drafts/{d['id']}"
    one = {"version": 1, "body_html": "<div onclick='x()'>tab <b>one</b></div>"}
    r1 = browser.patch(url, json=one)
    assert r1.status_code == 200 and r1.json()["version"] == 2
    assert r1.json()["body_html"] == "<div>tab <b>one</b></div>"
    again = browser.patch(url, json=one)  # same save retried with the old version
    assert again.status_code == 200 and again.json()["version"] == 2
    r2 = browser.patch(url, json={"version": 1, "body_html": "<div>tab two</div>"})
    assert r2.status_code == 409
    assert r2.json()["current"]["body_html"] == "<div>tab <b>one</b></div>"
    assert r2.json()["current"]["body_text"] == "tab one"


def test_t_out_04_html_draft_send_twice_queues_one_message(
    app: FastAPI, browser: TestClient
) -> None:
    ids = _seed_two_accounts(app)
    d = browser.post(
        "/api/v1/drafts",
        json={
            "account_id": ids["b"],
            "to": ["dan@ext.test"],
            "body_html": f'<div dir="rtl">{ARABIC}</div>',
        },
    ).json()
    first = api_send(browser, d["id"])
    again = browser.post(f"/api/v1/drafts/{d['id']}/send")
    assert first.json() == again.json()
    (op,) = ops(app.state.mh.sessions)
    m = message_from_bytes(base64.b64decode(op.payload["raw"]), policy=policy.default)
    assert isinstance(m, EmailMessage)
    html_part = m.get_body(("html",))
    assert html_part is not None and f'<div dir="rtl">{ARABIC}</div>' in html_part.get_content()
