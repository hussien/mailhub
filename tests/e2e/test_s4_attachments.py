"""Sprint 4 attachments in the browser (group B): T-ATT-01 (PDF, JPEG, PNG, GIF, WebP and code
preview in-app; code escaped and highlighted), T-ATT-04 (an SVG with <script> and an HTML file
with JS never run: shown as source, served only as a sandboxed, nosniff download), the
attachments page with its type chips, and the screenshots for the sprint review.

Images are made by the browser itself (canvas), the PDF by ``tests/fixtures/pdf.py``; all data
is generic."""

from __future__ import annotations

import base64
import os
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from pathlib import Path

import pytest
from sqlalchemy import select

from mailhub.storage.models import Message
from tests.e2e.conftest import TOKEN, LiveApp
from tests.e2e.test_s2_inbox import _add_account, _wait_for_messages
from tests.fixtures.pdf import make_pdf
from tests.greenmail import GreenMail

pytestmark = pytest.mark.e2e

GIF_1PX = base64.b64decode("R0lGODlhAQABAIAAAP8AAAAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw==")
CODE = (
    b"def greet(name):\n    # say hello\n"
    b'    return "<b>hi</b> " + name  # </pre><script>x()</script>\n'
)
EVIL_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40">'
    b"<script>window.parent.pwned = 1; alert('svg')</script>"
    b'<rect width="40" height="40" fill="red" onload="alert(2)"/></svg>'
)
EVIL_HTML = (
    b"<!doctype html><html><body onload=\"alert('body')\">"
    b"<script>window.parent.pwned = 1; alert('html')</script><p>Hello</p></body></html>"
)
PDF_PAGES = [
    ["Quarterly summary", "Page one of a sample document.", "Generic test data only."],
    ["Appendix", "Page two."],
]


def browser_image(page, mime: str) -> bytes:  # type: ignore[no-untyped-def]
    """A small picture encoded by the browser (JPEG, PNG or WebP)."""
    data_url = page.evaluate(
        """(mime) => {
            const c = document.createElement('canvas'); c.width = 64; c.height = 40;
            const g = c.getContext('2d');
            g.fillStyle = '#2563eb'; g.fillRect(0, 0, 64, 40);
            g.fillStyle = '#f59e0b'; g.fillRect(8, 8, 24, 24);
            return c.toDataURL(mime);
        }""",
        mime,
    )
    assert data_url.startswith(f"data:{mime};base64,"), data_url[:40]
    return base64.b64decode(data_url.split(",", 1)[1])


def raw_mail(
    subject: str,
    sender: str,
    when: datetime,
    files: list[tuple[str, str, bytes]],
    body: str = "Files attached.",
) -> bytes:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = "me@local.test"
    m["Subject"] = subject
    m["Date"] = format_datetime(when)
    m["Message-ID"] = make_msgid(domain="e2e.test")
    m.set_content(body)
    for name, ctype, data in files:
        main, sub = ctype.split("/")
        m.add_attachment(data, maintype=main, subtype=sub, filename=name)
    return m.as_bytes()


def message_id(live: LiveApp, subject: str) -> int:
    with live.app.state.mh.sessions() as s:
        return int(s.scalars(select(Message.id).where(Message.subject == subject)).one())


def open_in_reader(page, live: LiveApp, subject: str) -> None:  # type: ignore[no-untyped-def]
    """Open the message from the inbox; the reader fetches its body (and attachment rows)."""
    page.goto(f"{live.base_url}/")
    page.locator("#message-list .msg-row", has_text=subject).locator(".msg-open").click()
    page.locator("#reader .reader-subject", has_text=subject).wait_for()
    page.locator("#reader [data-att-links]").wait_for()


def open_viewer(page, name: str):  # type: ignore[no-untyped-def]
    page.locator("[data-att-view]", has_text=name).first.click()
    dialog = page.locator("#att-dialog[open]")
    dialog.locator("#att-viewer-title", has_text=name).wait_for()
    return dialog


def close_viewer(page) -> None:  # type: ignore[no-untyped-def]
    page.locator("#att-dialog [data-att-close]").click()
    page.locator("#att-dialog[open]").wait_for(state="detached")


def wait_pdf_ready(dialog) -> None:  # type: ignore[no-untyped-def]
    dialog.locator("[data-pdf-viewer][data-pdf-state='ready']").wait_for(timeout=20_000)


@pytest.fixture
def files(page) -> list[tuple[str, str, bytes]]:  # type: ignore[no-untyped-def]
    return [
        ("summary.pdf", "application/pdf", make_pdf(PDF_PAGES)),
        ("photo.jpg", "image/jpeg", browser_image(page, "image/jpeg")),
        ("chart.png", "image/png", browser_image(page, "image/png")),
        ("dot.gif", "image/gif", GIF_1PX),
        ("banner.webp", "image/webp", browser_image(page, "image/webp")),
        ("greet.py", "text/x-python", CODE),
    ]


@pytest.fixture
def mail(live_app: LiveApp, greenmail: GreenMail, files) -> dict[str, int]:  # type: ignore[no-untyped-def]
    now = datetime.now(UTC).replace(microsecond=0)
    work, home = greenmail.new_mailbox(), greenmail.new_mailbox()
    greenmail.append(
        work, raw_mail("Sample files", "Pat Lee <pat@example.com>", now - timedelta(hours=1), files)
    )
    greenmail.append(
        home,
        raw_mail(
            "Unsafe files",
            "Sam Roe <sam@example.net>",
            now - timedelta(hours=2),
            [("logo.svg", "image/svg+xml", EVIL_SVG), ("page.html", "text/html", EVIL_HTML)],
        ),
    )
    ids = {
        "work": _add_account(live_app, work, "Work", "#e11d48"),
        "home": _add_account(live_app, home, "Home", "#16a34a"),
    }
    _wait_for_messages(live_app, 2)
    return ids


def test_t_att_01_supported_types_preview_in_app(page, live_app: LiveApp, mail) -> None:  # type: ignore[no-untyped-def]
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    open_in_reader(page, live_app, "Sample files")
    links = page.locator("#reader [data-att-links] [data-att-view]")
    assert links.count() == 6
    assert page.locator("#reader [data-att-links] a.att-download").count() == 6

    # PDF: PDF.js draws each page on a canvas, with the page count and zoom.
    dialog = open_viewer(page, "summary.pdf")
    wait_pdf_ready(dialog)
    assert dialog.locator("[data-pdf-count]").inner_text() == "2 pages"
    assert dialog.locator("canvas.att-pdf-page").count() == 2
    assert dialog.locator("embed, object, iframe").count() == 0  # never the browser plug-in
    inked = dialog.locator("canvas.att-pdf-page").first.evaluate(
        """c => { const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
                  for (let i = 0; i < d.length; i += 4) if (d[i] < 200 && d[i+3] > 0) return true;
                  return false; }"""
    )
    assert inked, "the PDF page was not drawn"
    before = dialog.locator("[data-pdf-scale]").inner_text()
    width = dialog.locator("canvas.att-pdf-page").first.evaluate("c => c.clientWidth")
    dialog.locator("[data-pdf-zoom='in']").click()
    page.wait_for_function(
        f"document.querySelector('#att-dialog [data-pdf-scale]').textContent !== '{before}'"
    )
    wait_pdf_ready(dialog)
    assert dialog.locator("canvas.att-pdf-page").first.evaluate("c => c.clientWidth") > width
    assert dialog.locator("[data-att-download]").get_attribute("download") is not None
    close_viewer(page)

    # Raster images: decoded by the browser in an <img> from the inline content route.
    for name in ("photo.jpg", "chart.png", "dot.gif", "banner.webp"):
        dialog = open_viewer(page, name)
        img = dialog.locator("img[data-att-image]")
        assert "?inline=1" in (img.get_attribute("src") or "")
        page.wait_for_function(
            "(() => { const i = document.querySelector('#att-dialog img[data-att-image]');"
            " return i && i.complete && i.naturalWidth > 0; })()"
        )
        assert dialog.locator("[data-image-error]").is_hidden()
        close_viewer(page)

    # Code: highlighted by Pygments on the server, the markup in it shown as text.
    dialog = open_viewer(page, "greet.py")
    code = dialog.locator("pre.att-code")
    assert code.get_attribute("data-language") == "python"
    assert code.locator("span.k", has_text="def").count() == 1
    assert code.locator("span.c1").count() >= 1
    text = code.inner_text()
    assert '"<b>hi</b> "' in text and "</pre><script>x()</script>" in text
    assert code.locator("b, script").count() == 0
    close_viewer(page)
    assert errors == []


def test_t_att_04_svg_and_html_never_run(page, live_app: LiveApp, mail) -> None:  # type: ignore[no-untyped-def]
    dialogs: list[str] = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
    open_in_reader(page, live_app, "Unsafe files")
    for name, marker in (("logo.svg", "<script>window.parent.pwned"), ("page.html", "onload=")):
        dialog = open_viewer(page, name)
        code = dialog.locator("pre.att-code")
        assert marker in code.inner_text()  # the source, as text
        assert dialog.locator("svg script, script, iframe, object, embed").count() == 0
        close_viewer(page)

    ids = [
        int(i)
        for i in page.locator("#reader [data-att-links] li").evaluate_all(
            "els => els.map(e => e.dataset.attachmentId)"
        )
    ]
    for att in ids:
        url = f"{live_app.base_url}/api/v1/attachments/{att}/content"
        r = page.request.get(url)
        assert r.status == 200
        h = r.headers
        assert h["content-disposition"].startswith("attachment")
        assert h["x-content-type-options"] == "nosniff"
        assert "sandbox" in h["content-security-policy"]
        assert "default-src 'none'" in h["content-security-policy"]
        assert not h["content-type"].startswith(("text/html", "image/svg"))
        inline = page.request.get(url + "?inline=1")
        # Group A's inline route refuses these kinds (415); a plain download is safe too.
        assert inline.status == 415 or inline.headers["content-disposition"].startswith(
            "attachment"
        )
        # Opened directly, the browser downloads it: nothing renders, nothing runs.
        with page.expect_download() as dl:
            page.evaluate(
                "u => { const a = document.createElement('a'); a.href = u; a.click(); }", url
            )
        assert dl.value.suggested_filename in ("logo.svg", "page.html")

    page.wait_for_timeout(300)
    assert dialogs == []
    assert page.evaluate("window.pwned") is None


def test_s4_attachments_page_lists_filters_and_opens(page, live_app: LiveApp, mail) -> None:  # type: ignore[no-untyped-def]
    open_in_reader(page, live_app, "Sample files")
    open_in_reader(page, live_app, "Unsafe files")
    page.locator(".topbar a", has_text="Attachments").click()
    page.wait_for_url("**/ui/attachments")
    rows = page.locator("#att-list .att-row")
    rows.first.wait_for()
    assert rows.count() == 8
    first = rows.first
    assert first.locator(".acct-chip").inner_text() == "Work"  # newest message first
    assert (
        page.locator(".att-row", has_text="logo.svg").locator(".acct-chip").inner_text() == "Home"
    )

    page.locator(".att-chips label", has_text="Images").click()
    # JPEG, PNG, GIF, WebP and the SVG (an image type, though only ever shown as source).
    page.wait_for_function("document.querySelectorAll('#att-list .att-row').length === 5")
    page.locator(".att-chips label", has_text="PDF").click()
    page.wait_for_function("document.querySelectorAll('#att-list .att-row').length === 1")
    page.locator(".att-chips label", has_text="All").click()
    page.wait_for_function("document.querySelectorAll('#att-list .att-row').length === 8")
    page.locator('#att-filters input[name="sender"]').fill("sam@")
    page.wait_for_function("document.querySelectorAll('#att-list .att-row').length === 2")
    page.locator('#att-filters input[name="sender"]').fill("")
    page.locator('#att-filters input[name="name"]').fill("summ")
    page.wait_for_function("document.querySelectorAll('#att-list .att-row').length === 1")

    dialog = open_viewer(page, "summary.pdf")
    wait_pdf_ready(dialog)
    page.keyboard.press("Escape")
    page.locator("#att-dialog[open]").wait_for(state="detached")

    # The full-page viewer (a new tab, a bookmark).
    att = page.locator(".att-row").first.get_attribute("data-attachment-id")
    page.goto(f"{live_app.base_url}/ui/attachments/{att}")
    page.locator("[data-pdf-viewer][data-pdf-state='ready']").wait_for(timeout=20_000)
    assert page.locator("[data-att-close]").count() == 0


SCREENS = os.environ.get("MAILHUB_SCREENSHOTS_DIR")


@pytest.mark.skipif(not SCREENS, reason="set MAILHUB_SCREENSHOTS_DIR to save the screenshots")
def test_s4_attachments_screenshots(browser, live_app: LiveApp, mail) -> None:  # type: ignore[no-untyped-def]
    out = Path(SCREENS or ".")
    out.mkdir(parents=True, exist_ok=True)
    context = browser.new_context(device_scale_factor=2, viewport={"width": 1280, "height": 800})
    page = context.new_page()
    page.set_default_timeout(15_000)
    page.goto(f"{live_app.base_url}/auth/launch?token={TOKEN}")
    open_in_reader(page, live_app, "Unsafe files")
    open_in_reader(page, live_app, "Sample files")
    dialog = open_viewer(page, "summary.pdf")
    wait_pdf_ready(dialog)
    page.screenshot(path=str(out / "attachments-viewer.png"))
    close_viewer(page)
    page.goto(f"{live_app.base_url}/ui/attachments")
    page.locator("#att-list .att-row").first.wait_for()
    page.screenshot(path=str(out / "attachments-page.png"))
    context.close()
