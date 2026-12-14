"""Attachments pages (Sprint 4, group B): the list across the account scope and the viewer.

Rows: T-ATT-02 (corrupt PDF: a clear message + Download, and the server keeps answering),
T-FLT-01 extended to the attachments page (only the picked accounts' attachments), escaped and
highlighted text previews, read-only Outlook copies ("This file is with Outlook").

No network: bodies come from a fake worker's ``fetch_body`` (what ``AppState.attachments``
calls through ``mh.sync.worker``), attachment rows are seeded like ``replace_attachments``.
"""

from __future__ import annotations

import re
from datetime import timedelta
from email.message import EmailMessage
from typing import Any

import pytest
from starlette.testclient import TestClient

from mailhub.storage.models import AccountKind, Attachment
from tests.fixtures.corpus import PDF_MIN, PNG_1PX
from tests.fixtures.factories import BASE_TIME, AccountFactory, FolderFactory, MessageFactory, bind

pytestmark = pytest.mark.integration

HX = {"HX-Request": "true"}
EVIL_TEXT = b'<script>alert("x")</script>\nprint("a & b")\n'
EVIL_PY = b'def run():\n    return "<img src=x onerror=alert(1)>"  # </pre>\n'
GARBAGE_PDF = b"\x00\x01this is not a pdf at all" * 40
TRUNCATED_PDF = b"%PDF-1.7\n1 0 obj<</Type/Catalog/Pa"


class FakeWorker:
    """Answers ``fetch_body`` with a prepared raw message per remote id."""

    def __init__(self, bodies: dict[str, bytes]) -> None:
        self.bodies = bodies
        self.calls = 0

    async def fetch_body(self, folder: str, remote_id: str) -> bytes:
        self.calls += 1
        return self.bodies[remote_id]

    async def close(self) -> None:
        pass


def raw_with(files: list[tuple[str, str, bytes]]) -> bytes:
    m = EmailMessage()
    m["From"] = "Sender <sender@example.com>"
    m["To"] = "me@example.org"
    m["Subject"] = "files"
    m.set_content("see attached")
    for name, ctype, data in files:
        main, sub = ctype.split("/")
        m.add_attachment(data, maintype=main, subtype=sub, filename=name)
    return m.as_bytes()


def seed(
    app: Any,
    files: list[tuple[str, str, bytes]],
    *,
    name: str = "Work",
    color: str = "#e11d48",
    kind: AccountKind = AccountKind.IMAP,
    sender: str = "Sender <sender@example.com>",
    subject: str = "files",
    minutes_ago: int = 0,
    config: dict[str, str] | None = None,
) -> tuple[int, int, list[int]]:
    """One account with one message carrying ``files``. Returns (account, message, attachments)."""
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        acct = AccountFactory(display_name=name, color=color, kind=kind, config=config or {})
        folder = FolderFactory(account=acct)
        m = MessageFactory(
            folder=folder,
            subject=subject,
            from_addr=sender,
            has_attachments=True,
            date=BASE_TIME - timedelta(minutes=minutes_ago),
        )
        ids = []
        for i, (fname, ctype, data) in enumerate(files):
            a = Attachment(
                message_id=m.id,
                account_id=acct.id,
                part_index=i,
                filename=fname,
                content_type=ctype,
                size=len(data),
                inline=False,
            )
            s.add(a)
            s.flush()
            ids.append(a.id)
        acct_id, mid, remote = int(acct.id), int(m.id), m.remote_id
    if kind is not AccountKind.WEB:
        app.state.mh.sync.workers[acct_id] = FakeWorker({remote: raw_with(files)})
    return acct_id, mid, ids


def test_t_att_02_corrupt_pdf_fallback_and_server_keeps_answering(
    app: Any, browser: TestClient
) -> None:
    _, _, (garbage, truncated, good) = seed(
        app,
        [
            ("broken.pdf", "application/pdf", GARBAGE_PDF),
            ("cut.pdf", "application/pdf", TRUNCATED_PDF),
            ("fine.pdf", "application/pdf", PDF_MIN),
        ],
    )
    # Garbage (no %PDF- header): the server says so at once, with a Download button.
    r = browser.get(f"/ui/attachments/{garbage}")
    assert r.status_code == 200
    assert "data-att-corrupt" in r.text and "This PDF could not be shown." in r.text
    assert f'href="/api/v1/attachments/{garbage}/content" download' in r.text
    assert "data-pdf-viewer" not in r.text
    # Truncated with a header: PDF.js gets it, and its own failure path (data-pdf-error, with
    # a Download link) is in the page for when it cannot parse the file.
    r = browser.get(f"/ui/attachments/{truncated}", headers=HX)
    assert r.status_code == 200 and "<html" not in r.text
    assert f'data-pdf-url="/api/v1/attachments/{truncated}/content?inline=1"' in r.text
    assert "data-pdf-error" in r.text and "Download" in r.text
    # The server keeps answering: the download of the broken file, then other pages.
    d = browser.get(f"/api/v1/attachments/{garbage}/content")
    assert d.status_code == 200 and d.content == GARBAGE_PDF
    assert d.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in d.headers["content-disposition"]
    assert browser.get(f"/ui/attachments/{good}").status_code == 200
    assert browser.get("/ui/attachments").status_code == 200
    assert browser.get("/healthz").status_code == 200


def test_t_flt_01_attachments_page_respects_scope(app: Any, browser: TestClient) -> None:
    a, _, _ = seed(app, [("alpha-plan.pdf", "application/pdf", PDF_MIN)], name="Alpha")
    b, _, _ = seed(
        app, [("bravo-sheet.xlsx", "application/vnd.ms-excel", b"x")], name="Bravo", minutes_ago=5
    )
    c, _, (c_att,) = seed(app, [("charlie-notes.txt", "text/plain", b"hi")], name="Charlie")
    assert browser.put("/api/v1/scope", json={"account_ids": [a, b]}).status_code == 200

    page = browser.get("/ui/attachments").text
    assert "alpha-plan.pdf" in page and "bravo-sheet.xlsx" in page
    assert "charlie-notes.txt" not in page and "Charlie" not in page.split('id="att-list"')[1]
    assert page.index("alpha-plan.pdf") < page.index("bravo-sheet.xlsx")  # newest first
    assert 'href="/ui/attachments"' in page  # the top bar link
    for label in ("All", "PDF", "Images", "Documents", "Spreadsheets", "Presentations", "Archives"):
        assert f"> {label}</label>" in page
    assert "--acct: #e11d48" in page

    # Filters: type chip, file name, sender; the fragment for HTMX.
    frag = browser.get("/ui/attachments/list", params={"type": "pdf"}).text
    assert "alpha-plan.pdf" in frag and "bravo-sheet.xlsx" not in frag and "<html" not in frag
    frag = browser.get("/ui/attachments/list", params={"name": "SHEET"}).text
    assert "bravo-sheet.xlsx" in frag and "alpha-plan.pdf" not in frag
    frag = browser.get("/ui/attachments/list", params={"sender": "nobody@"}).text
    assert "No attachments match these filters." in frag

    # Outside the scope: the viewer and the content answer 404.
    assert browser.get(f"/ui/attachments/{c_att}").status_code == 404
    assert browser.get(f"/api/v1/attachments/{c_att}/content").status_code == 404
    assert browser.put("/api/v1/scope", json={"account_ids": [c]}).status_code == 200
    assert browser.get(f"/ui/attachments/{c_att}").status_code == 200


def test_s4_att_pages_text_preview_escaped_and_highlighted(app: Any, browser: TestClient) -> None:
    _, mid, (txt, py, svg, html, png, blob) = seed(
        app,
        [
            ("notes.txt", "text/plain", EVIL_TEXT),
            ("tool.py", "text/x-python", EVIL_PY),
            ("logo.svg", "image/svg+xml", b'<svg><script>alert("svg")</script></svg>'),
            ("page.html", "text/html", b"<html><body onload=alert(1)><script>x()</script>"),
            ("dot.png", "image/png", PNG_1PX),
            ("data.bin", "application/octet-stream", b"\x00\x01\x02"),
        ],
    )
    r = browser.get(f"/ui/attachments/{txt}", headers=HX).text
    assert "<script>alert" not in r
    assert "&lt;script&gt;" in r and "&amp;" in r
    r = browser.get(f"/ui/attachments/{py}").text
    assert '<pre class="att-code hl" data-language="python"' in r
    assert '<span class="k">def</span>' in r  # highlighted by Pygments
    assert "<img src=x" not in r and "&lt;img src=x onerror=alert(1)&gt;" in r
    assert "</pre>\n" not in r.split("att-code")[1].split("</code>")[0]
    for att, marker in (
        (svg, "&lt;script&gt;alert("),
        (html, "onload=alert(1)&gt;&lt;script&gt;x()"),
    ):
        page = browser.get(f"/ui/attachments/{att}").text
        body = page.split("att-viewer-body")[1]
        assert "att-mode-text" in page and "<script>" not in body and "<svg>" not in body
        assert marker in re.sub(r"</?span[^>]*>", "", body)  # the source, as text
    r = browser.get(f"/ui/attachments/{png}").text
    assert f'<img src="/api/v1/attachments/{png}/content?inline=1"' in r
    r = browser.get(f"/ui/attachments/{blob}").text
    assert "No preview for this type of file." in r and "data-att-no-preview" in r
    assert f'href="/api/v1/attachments/{blob}/content" download' in r

    # Reader pane links: every listed attachment opens the viewer and can be downloaded.
    links = browser.get(f"/ui/attachments/message/{mid}", headers=HX).text
    assert links.count("data-att-view") == 6 and links.count("data-attachment-id") == 6
    assert f'href="/ui/attachments/{txt}"' in links
    assert f'href="/api/v1/attachments/{txt}/content" download' in links
    # No rows for a message (body not cached): 204 keeps the reader's own list.
    assert browser.get("/ui/attachments/message/999999", headers=HX).status_code == 204


def test_s4_att_pages_big_text_is_cut(app: Any, browser: TestClient) -> None:
    big = b"line of text\n" * 60_000  # ~780 KB
    _, _, (att,) = seed(app, [("big.log", "text/plain", big)])
    r = browser.get(f"/ui/attachments/{att}").text
    assert "Showing the first 512 KB" in r
    assert len(r) < 2_000_000


def test_s4_att_pages_read_only_outlook_copy(app: Any, browser: TestClient) -> None:
    _, _, (att,) = seed(
        app,
        [("budget.xlsx", "application/vnd.ms-excel", b"")],
        name="Outlook",
        kind=AccountKind.WEB,
        config={"web_url": "https://outlook.office.com/mail/"},
    )
    page = browser.get("/ui/attachments").text
    assert "budget.xlsx" in page and "read-only" in page
    assert f'href="/api/v1/attachments/{att}/content"' not in page  # no download offered
    r = browser.get(f"/ui/attachments/{att}", headers=HX)
    assert r.status_code == 200
    assert "This file is with Outlook." in r.text and "data-att-with-outlook" in r.text
    assert "data-att-download" not in r.text
    assert "data-att-outlook" in r.text and 'href="https://outlook.office.com/' in r.text
    assert browser.get(f"/api/v1/attachments/{att}/content").status_code == 400
