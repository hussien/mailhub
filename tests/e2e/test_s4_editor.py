"""Sprint 4: the rich mail editor and the auto-sized reader, in the browser.

Editor: bold, a list, a link, a 2x2 table, an RTL Arabic paragraph and a pasted image; the
draft keeps the formatting when reopened, and the recipient (GreenMail) gets a
multipart/alternative message whose HTML has those elements and the image as a cid: part.
Viewer: a long HTML message sizes the frame to its content (no inner scrollbar) and a wide
table scrolls inside the frame, not the page.
"""

from __future__ import annotations

import base64
import os
import struct
import time
import zlib
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from sqlalchemy import select

from mailhub.storage.models import Draft, DraftImage, Message
from tests.e2e.conftest import LiveApp, put_sending
from tests.e2e.test_s2_compose import add_account, open_compose, wait_for
from tests.fixtures.mail import make_raw
from tests.greenmail import GreenMail

pytestmark = pytest.mark.e2e
SHOTS = Path(os.environ.get("MAILHUB_SHOTS", "/tmp/s4-ed-shots"))
ARABIC = "مرحبا بالعالم"


def _png(width: int, height: int) -> bytes:
    """A small gradient PNG (so the screenshot shows a real picture)."""
    rows = b"".join(
        b"\x00" + bytes(c for x in range(width) for c in (40 + x * 3 % 200, 120, 200 - y * 2))
        for y in range(height)
    )

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


PNG = _png(64, 40)


def _shot(page: Any, name: str, selector: str | None = None) -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    target = page.locator(selector) if selector else page
    target.screenshot(path=str(SHOTS / name))


def _draft(live_app: LiveApp, draft_id: int) -> Draft:
    with live_app.app.state.mh.sessions() as s:
        d = s.get(Draft, draft_id)
        assert d is not None
        s.expunge(d)
        return d


def _paste_png(page: Any) -> None:
    page.evaluate(
        """(b64) => {
          const bin = atob(b64);
          const bytes = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
          const dt = new DataTransfer();
          dt.items.add(new File([bytes], "dot.png", {type: "image/png"}));
          const ev = new ClipboardEvent("paste", {clipboardData: dt, bubbles: true,
                                                  cancelable: true});
          document.getElementById("compose-body").dispatchEvent(ev);
        }""",
        base64.b64encode(PNG).decode(),
    )


def test_s4_editor_formatting_rtl_table_image_reopen_and_send(
    page: Any, live_app: LiveApp, greenmail: GreenMail
) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    add_account(page, live_app, sender)
    put_sending(live_app, undo_seconds=0)  # this test waits for delivery
    page.goto(live_app.base_url + "/")
    draft_id = open_compose(page)
    page.fill("#compose-to", rcpt.email)
    page.fill("#compose-subject", "Rich mail")

    body = page.locator("#compose-body")
    body.click()
    page.keyboard.press("Control+Home")
    page.keyboard.press("Control+b")
    page.keyboard.type("Bold start")
    page.keyboard.press("Control+b")
    assert page.get_attribute("[data-ed=bold]", "aria-pressed") == "false"
    page.keyboard.type(" plain")
    page.keyboard.press("Enter")
    page.click("[data-ed=ul]")
    assert page.get_attribute("[data-ed=ul]", "aria-pressed") == "true"
    page.keyboard.type("first item")
    page.keyboard.press("Enter")
    page.keyboard.type("second item")
    page.keyboard.press("Enter")
    page.keyboard.press("Enter")  # an empty item ends the list
    page.keyboard.type("Visit ")
    # Link: Ctrl+K opens the link box; with nothing selected the address becomes the text.
    page.keyboard.press("Control+k")
    page.locator(".ed-link-url").fill("javascript:alert(1)")
    page.keyboard.press("Enter")
    assert "http(s)" in page.inner_text(".ed-link-error")
    page.locator(".ed-link-url").fill("example.org/docs")
    page.keyboard.press("Enter")
    assert body.locator('a[href="https://example.org/docs"]').count() == 1
    page.keyboard.press("End")
    page.keyboard.press("Enter")

    # A 2x2 table.
    page.click("[data-ed=table]")
    page.locator(".ed-table-rows").fill("2")
    page.locator(".ed-table-cols").fill("2")
    page.click("[data-ed-table=insert]")
    assert body.locator("table tr").count() == 2
    assert body.locator("table tr:first-child td").count() == 2
    body.locator("table td").first.click()
    page.keyboard.type("cell one")
    page.locator(".ed-table-tools").wait_for(state="visible")

    # An Arabic paragraph, switched to right-to-left.
    body.locator("table + div").click()
    page.click("[data-ed=rtl]")
    assert page.get_attribute("[data-ed=rtl]", "aria-pressed") == "true"
    page.keyboard.type(ARABIC)
    assert body.locator(f'div[dir="rtl"]:has-text("{ARABIC}")').count() == 1

    # Paste an image: uploaded, shown from the draft, stored as cid: in the HTML.
    page.keyboard.press("Enter")
    page.click("[data-ed=ltr]")
    _paste_png(page)
    page.wait_for_function("() => document.querySelector('#compose-body img[src*=\"/images/\"]')")
    _shot(page, "s4-editor.png", "#compose")

    # Autosave (on blur) stores sanitized HTML with every element.
    page.locator("#compose-subject").focus()
    wait_for(lambda: "cid:" in (_draft(live_app, draft_id).body_html or ""))
    d = _draft(live_app, draft_id)
    html = d.body_html or ""
    for needle in (
        "<b>Bold start</b>",
        "<ul",
        "<li",
        'href="https://example.org/docs"',
        "<table",
        "cell one",
        'dir="rtl"',
        ARABIC,
        'src="cid:',
    ):
        assert needle in html, needle
    assert "- first item" in d.body_text and ARABIC in d.body_text
    with live_app.app.state.mh.sessions() as s:
        (img,) = s.scalars(select(DraftImage).where(DraftImage.draft_id == draft_id)).all()
        assert img.data == PNG and img.content_type == "image/png"

    # Reopening the draft restores the formatting.
    page.reload()
    open_compose(page, f"/ui/compose/draft/{draft_id}")
    body = page.locator("#compose-body")
    body.locator("table").wait_for()
    assert body.locator("b", has_text="Bold start").count() == 1
    assert body.locator("ul li").count() == 2
    assert body.locator(f'div[dir="rtl"]:has-text("{ARABIC}")').count() == 1
    assert (
        body.locator(f'img[src="/ui/compose/{draft_id}/images/{quote(img.cid, safe="")}"]').count()
        == 1
    )
    assert body.locator("img").evaluate("i => i.complete && i.naturalWidth === 64")

    page.click("#compose-send")
    page.locator("#compose-sent").wait_for()
    try:
        wait_for(lambda: greenmail.count(rcpt) >= 1, timeout=5)
    except AssertionError:
        greenmail.deliver(sender.email, make_raw("wake up", to=sender.email))
        wait_for(lambda: greenmail.count(rcpt) >= 1)
    (raw,) = greenmail.fetch_all(rcpt)
    msg = message_from_bytes(raw, policy=policy.default)
    assert isinstance(msg, EmailMessage)
    assert msg.get_content_type() == "multipart/alternative"
    plain, related = msg.get_payload()  # type: ignore[misc]
    assert plain.get_content_type() == "text/plain"
    assert "Bold start plain" in plain.get_content() and ARABIC in plain.get_content()
    assert related.get_content_type() == "multipart/related"
    html_part, image = related.get_payload()
    sent_html = html_part.get_content()
    for needle in (
        "<b>Bold start</b>",
        "<ul",
        'href="https://example.org/docs"',
        "<table",
        'dir="rtl"',
        ARABIC,
        f'src="cid:{img.cid}"',
    ):
        assert needle in sent_html, needle
    assert "/ui/compose/" not in sent_html
    assert image.get_content_type() == "image/png"
    assert image["Content-ID"] == f"<{img.cid}>"
    assert image.get_content() == PNG


LONG_HTML = (
    "<html><body>"
    + "".join(f"<p>Paragraph {i}: {'lorem ipsum dolor sit amet ' * 6}</p>" for i in range(60))
    + "<table border='1'><tr>"
    + "".join(
        f"<td style='white-space:nowrap'>wide-column-{i}-xxxxxxxxxxxxxxxx</td>" for i in range(30)
    )
    + "</tr></table><p dir='auto'>"
    + ARABIC
    + "</p><blockquote>quoted earlier message</blockquote></body></html>"
)


def test_s4_viewer_frame_auto_sizes_and_wide_table_scrolls_inside(
    page: Any, live_app: LiveApp, greenmail: GreenMail
) -> None:
    box = greenmail.new_mailbox()
    m = EmailMessage()
    m["From"] = "Writer <writer@ext.test>"
    m["To"] = box.email
    m["Subject"] = "Long newsletter"
    m["Message-ID"] = make_msgid(domain="ext.test")
    m.set_content("text version")
    m.add_alternative(LONG_HTML, subtype="html")
    greenmail.deliver(box.email, m.as_bytes())
    add_account(page, live_app, box)

    def synced() -> int | None:
        with live_app.app.state.mh.sessions() as s:
            mid: int | None = s.scalar(
                select(Message.id).where(Message.subject == "Long newsletter")
            )
            return mid

    message_id = wait_for(synced)
    page.goto(live_app.base_url + "/")
    page.wait_for_function("() => window.htmx !== undefined")
    page.evaluate(f"() => htmx.ajax('GET', '/ui/reader/{message_id}', '#reader')")
    frame_el = page.locator("#reader iframe.reader-frame")
    frame_el.wait_for()
    page.wait_for_function(
        "() => { const f = document.querySelector('#reader iframe.reader-frame');"
        " return f && f.classList.contains('is-sized') && f.offsetHeight > 1000 }"
    )
    frame = frame_el.element_handle().content_frame()
    assert frame is not None
    # No inner vertical scrollbar: the frame is as tall as its document.
    dims = frame.evaluate(
        "() => { const s = document.querySelector('.mh-scroll');"
        " const d = document.documentElement;"
        " return {sh: d.scrollHeight, ch: d.clientHeight, sw: s.scrollWidth, cw: s.clientWidth,"
        " dw: d.scrollWidth, dcw: d.clientWidth} }"
    )
    assert dims["sh"] <= dims["ch"] + 1, dims
    # The wide table scrolls inside the frame's own scroller, not the document or the page.
    assert dims["sw"] > dims["cw"], dims
    assert dims["dw"] <= dims["dcw"] + 1, dims
    page_overflow = page.evaluate(
        "() => { const r = document.getElementById('reader');"
        " return r.scrollWidth - r.clientWidth }"
    )
    assert page_overflow <= 1
    # Quoted text is folded until asked for; opening it grows the frame.
    assert frame.locator("details.mh-quoted summary").inner_text() == "Show quoted text"
    before = frame_el.evaluate("f => f.offsetHeight")
    frame.click("details.mh-quoted summary")
    page.wait_for_function(
        f"() => document.querySelector('#reader iframe.reader-frame').offsetHeight > {before}"
    )
    assert frame.locator("p[dir=auto]").inner_text() == ARABIC
    page.locator("#reader").evaluate("r => r.scrollTop = 0")
    _shot(page, "s4-viewer.png")
    page.locator("#reader").evaluate("r => r.scrollTop = r.scrollHeight")
    _shot(page, "s4-viewer-end.png")

    # A narrower window re-measures (taller frame), and nothing ran inside the frame.
    height = frame_el.evaluate("f => f.offsetHeight")
    page.set_viewport_size({"width": 900, "height": 700})
    page.wait_for_function(
        f"() => document.querySelector('#reader iframe.reader-frame').offsetHeight > {height}"
    )
    time.sleep(0.2)
