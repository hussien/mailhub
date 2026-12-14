"""Attachments JSON API (Sprint 4, group A).

* T-FLT-01 (extended): with 3 accounts and A + B picked, the attachments list, one row and the
  file content only ever show A and B.
* Filters (type, sender, name, inline images), paging, validation.
* Download headers (nosniff, sandboxing CSP, no-store, safe Content-Disposition) and the
  ``inline=1`` rules: PDF and raster images only; SVG, HTML and everything else is 415.
* Outlook on the web copies: listed read-only, content is 400.
* Migration 0011 backfills rows from bodies cached before the sprint.
* Body downloads write the rows: one real GreenMail round trip with a PDF whose downloaded
  bytes are identical, and ``prefetch`` (service and API).
"""

from __future__ import annotations

from datetime import timedelta
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.testclient import TestClient

from mailhub.config import Settings
from mailhub.domain.scope import AccountScope
from mailhub.services.attachments import AttachmentService
from mailhub.services.reader import ReaderService
from mailhub.storage.db import alembic_config, make_engine, make_sessionmaker, migrate
from mailhub.storage.models import AccountKind, Attachment, Message, MessageBody
from tests.fixtures.corpus import PDF_MIN, PNG_1PX
from tests.fixtures.factories import AccountFactory, FolderFactory, MessageFactory, bind
from tests.greenmail import GreenMail
from tests.integration.conftest import Hub
from tests.integration.test_s1_accounts import add

pytestmark = pytest.mark.integration

SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
HTML = b"<html><body><script>alert(1)</script></body></html>"
# (filename, content_type, bytes)
FILES: list[tuple[str, str, bytes]] = [
    ("report.pdf", "application/pdf", PDF_MIN),
    ("photo.png", "image/png", PNG_1PX),
    ("drawing.svg", "image/svg+xml", SVG),
    ("page.html", "text/html", HTML),
    ("notes.txt", "text/plain", b"plain notes\n"),
    ("../../etc/evil\r\nX-Evil: 1.pdf", "application/pdf", PDF_MIN),
]


def raw_with(files: list[tuple[str, str, bytes]], subject: str = "files") -> bytes:
    m = EmailMessage()
    m["From"] = "Alice <alice@example.com>"
    m["To"] = "me@local.test"
    m["Subject"] = subject
    m["Message-ID"] = make_msgid(domain="test.local")
    m.set_content("see attached")
    for name, ctype, data in files:
        main, sub = ctype.split("/")
        # The email library refuses CR/LF in a header; the stored row keeps the raw name.
        m.add_attachment(data, maintype=main, subtype=sub, filename=name.replace("\r\n", " "))
    return m.as_bytes()


class FakeServer:
    def __init__(self) -> None:
        self.raws: dict[str, bytes] = {}
        self.calls: list[str] = []

    async def fetch_raw(self, account_id: int, folder: str, remote_id: str) -> bytes:
        self.calls.append(remote_id)
        return self.raws[remote_id]


def attach(s: Session, m: Message, index: int, name: str, ctype: str, size: int, **kw: Any) -> int:
    a = Attachment(
        message_id=m.id,
        account_id=m.account_id,
        part_index=index,
        filename=name,
        content_type=ctype,
        size=size,
        **kw,
    )
    s.add(a)
    s.flush()
    return int(a.id)


def seed_three(app: Any) -> tuple[list[int], dict[str, int]]:
    """Accounts A, B, C; each has a PDF and a PNG; A's PDF comes from Bob. Plus one inline
    image in A (hidden by default)."""
    accounts, ids = [], {}
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        for i, letter in enumerate("abc"):
            acct = AccountFactory(email=f"{letter}@example.org", color=f"#00000{i}")
            folder = FolderFactory(account=acct)
            m = MessageFactory(
                folder=folder,
                subject=f"invoice {letter}",
                from_addr="bob@example.com" if letter == "a" else "carol@example.com",
                has_attachments=True,
            )
            ids[f"{letter}.pdf"] = attach(s, m, 0, f"invoice-{letter}.pdf", "application/pdf", 10)
            ids[f"{letter}.png"] = attach(s, m, 1, f"photo-{letter}.png", "image/png", 10)
            if letter == "a":
                ids["a.inline"] = attach(
                    s, m, 2, "logo.png", "image/png", 5, inline=True, content_id="<logo@x>"
                )
            accounts.append(int(acct.id))
    return accounts, ids


def listed(browser: TestClient, **params: Any) -> list[dict[str, Any]]:
    r = browser.get("/api/v1/attachments", params=params)
    assert r.status_code == 200, r.text
    items: list[dict[str, Any]] = r.json()["items"]
    return items


def test_t_flt_01_attachments_respect_scope(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    (a, b, c), ids = seed_three(app)
    assert browser.put("/api/v1/scope", json={"account_ids": [a, b]}).status_code == 200
    items = listed(browser)  # no accounts=: the saved scope
    assert {i["account_id"] for i in items} == {a, b}
    assert len(items) == 4
    # Explicit accounts= wins.
    assert {i["account_id"] for i in listed(browser, accounts=str(c))} == {c}
    assert {i["account_id"] for i in listed(browser, accounts="all")} == {a, b, c}
    assert {i["account_id"] for i in listed(browser, accounts=f"{a},{b}")} == {a, b}
    # One row and the content outside the scope are not found.
    assert browser.get(f"/api/v1/attachments/{ids['c.pdf']}").status_code == 404
    assert browser.get(f"/api/v1/attachments/{ids['c.pdf']}/content").status_code == 404
    one = browser.get(f"/api/v1/attachments/{ids['a.pdf']}").json()
    assert one["account_id"] == a and one["kind"] == "pdf" and one["read_only"] is False
    assert (
        browser.get(f"/api/v1/attachments/{ids['c.pdf']}", params={"accounts": c}).status_code
        == 200
    )
    assert browser.get("/api/v1/attachments", params={"accounts": ""}).status_code == 400


def test_s4_att_api_filters_and_paging(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    (a, _, _), ids = seed_three(app)
    every = listed(browser, accounts="all")
    assert ids["a.inline"] not in {i["id"] for i in every}  # inline body images left out
    assert len(every) == 6
    with_inline = listed(browser, accounts="all", include_inline="true")
    assert ids["a.inline"] in {i["id"] for i in with_inline}
    pdfs = listed(browser, accounts="all", type="pdf")
    assert {i["filename"] for i in pdfs} == {"invoice-a.pdf", "invoice-b.pdf", "invoice-c.pdf"}
    images = listed(browser, accounts="all", type="image")
    assert {i["kind"] for i in images} == {"image"} and len(images) == 3
    bob = listed(browser, accounts="all", sender="BOB@")
    assert {i["account_id"] for i in bob} == {a} and len(bob) == 2
    named = listed(browser, accounts="all", name="Invoice-B")
    assert [i["id"] for i in named] == [ids["b.pdf"]]
    first = listed(browser, accounts="all", limit=4)
    rest = listed(browser, accounts="all", limit=4, offset=4)
    assert len(first) == 4 and len(rest) == 2
    assert not {i["id"] for i in first} & {i["id"] for i in rest}
    r = browser.get("/api/v1/attachments", params={"type": "nonsense-type"})
    assert r.status_code == 400
    assert browser.get("/api/v1/attachments", params={"limit": 0}).status_code == 422
    assert browser.get("/api/v1/attachments/999999").status_code == 404


def _seed_files(app: Any, server: FakeServer, files: list[tuple[str, str, bytes]]) -> list[int]:
    raw = raw_with(files)
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        m = MessageFactory(folder=FolderFactory(account=AccountFactory()), has_attachments=True)
        server.raws[m.remote_id] = raw
        return [
            attach(s, m, i, name, ctype, len(data)) for i, (name, ctype, data) in enumerate(files)
        ]


SECURITY = {
    "x-content-type-options": "nosniff",
    "content-security-policy": "default-src 'none'; sandbox",
    "cache-control": "private, no-store",
}


def test_t_att_04_download_headers_and_inline_rules(
    app,  # type: ignore[no-untyped-def]
    browser: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = FakeServer()
    svc: AttachmentService = app.state.mh.attachments
    monkeypatch.setattr(svc, "_fetch_raw", server.fetch_raw)
    att = _seed_files(app, server, FILES)
    pdf, png, svg, html, txt, evil = att

    for (name, _ctype, data), att_id in zip(FILES, att, strict=True):
        r = browser.get(f"/api/v1/attachments/{att_id}/content", params={"accounts": "all"})
        assert r.status_code == 200, (name, r.text)
        assert r.content == data
        assert r.headers["content-type"] == "application/octet-stream"
        for k, v in SECURITY.items():
            assert r.headers[k] == v
        cd = r.headers["content-disposition"]
        assert cd.startswith("attachment;")
    cd = browser.get(f"/api/v1/attachments/{evil}/content", params={"accounts": "all"}).headers[
        "content-disposition"
    ]
    assert "\r" not in cd and "\n" not in cd and "/" not in cd.split("filename*=")[0]
    assert "X-Evil:" not in cd

    def inline(att_id: int) -> Any:
        return browser.get(
            f"/api/v1/attachments/{att_id}/content", params={"accounts": "all", "inline": "1"}
        )

    r = inline(pdf)
    assert r.status_code == 200 and r.content == PDF_MIN
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"].startswith("inline;")
    r = inline(png)
    assert r.status_code == 200 and r.content == PNG_1PX
    assert r.headers["content-type"] == "image/png"
    for k, v in SECURITY.items():
        assert r.headers[k] == v
    # SVG and HTML are never served inline (no script can run); plain text neither.
    for att_id in (svg, html, txt):
        r = inline(att_id)
        assert r.status_code == 415
        assert "svg" not in r.headers["content-type"] and "html" not in r.headers["content-type"]
        assert r.headers["x-content-type-options"] == "nosniff"
    # Served from the cache the second time.
    calls = len(server.calls)
    assert inline(pdf).status_code == 200
    assert len(server.calls) == calls


def test_s4_att_api_outlook_web_copy_is_read_only(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        acct = AccountFactory(kind=AccountKind.WEB)
        m = MessageFactory(folder=FolderFactory(account=acct), has_attachments=True)
        att_id = attach(s, m, 0, "deck.pdf", "application/pdf", 99, remote_ref="AAMk-1")
    one = browser.get(f"/api/v1/attachments/{att_id}", params={"accounts": "all"}).json()
    assert one["read_only"] is True
    for params in ({"accounts": "all"}, {"accounts": "all", "inline": "1"}):
        r = browser.get(f"/api/v1/attachments/{att_id}/content", params=params)
        assert r.status_code == 400
        assert "Outlook" in r.text


def test_s4_att_migration_backfills_rows(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    engine = make_engine(settings.db_url)
    try:
        migrate(engine)
        sessions = make_sessionmaker(engine)
        with sessions() as s, s.begin():
            bind(s)
            m = MessageFactory(has_attachments=True)
            s.add(
                MessageBody(
                    message_id=m.id,
                    text="t",
                    html="",
                    attachments=[
                        {"filename": "a.pdf", "content_type": "application/pdf", "size": 12},
                        {
                            "filename": "logo.png",
                            "content_type": "image/png",
                            "size": 3,
                            "content_id": "<l@x>",
                            "inline": True,
                        },
                    ],
                    fetched_at=m.date,
                )
            )
            message_id, account_id = int(m.id), int(m.account_id)
        cfg = alembic_config(str(engine.url))
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "0010")
        migrate(engine)
        with sessions() as s:
            rows = s.scalars(select(Attachment).order_by(Attachment.part_index)).all()
            got = [
                (r.message_id, r.account_id, r.part_index, r.filename, r.size, r.inline)
                for r in rows
            ]
        assert got == [
            (message_id, account_id, 0, "a.pdf", 12, False),
            (message_id, account_id, 1, "logo.png", 3, True),
        ]
    finally:
        engine.dispose()


async def test_t_flt_01_greenmail_pdf_round_trip_and_prefetch(
    hub: Hub, greenmail: GreenMail, tmp_path: Path
) -> None:
    """A real IMAP round trip: sync lists the message, ``prefetch`` downloads its body (which
    writes the attachment rows), and the downloaded PDF is byte for byte the one sent."""
    pdf = PDF_MIN + b"%" + bytes(range(256)) * 40 + b"\n%%EOF\n"  # binary, base64 on the wire
    box = greenmail.new_mailbox()
    greenmail.append(
        box, raw_with([("Invoice March.pdf", "application/pdf", pdf)]), when=hub.clock.now()
    )
    greenmail.append(box, raw_with([], "no files"), when=hub.clock.now() - timedelta(hours=1))
    acct = await add(hub, box)
    await hub.sync(acct)
    assert len(hub.messages(acct)) == 2

    async def fetch_raw(account_id: int, folder: str, remote_id: str) -> bytes:
        return await hub.worker(account_id).fetch_body(folder, remote_id)

    reader = ReaderService(hub.sessions, hub.clock, hub.actions, fetch_raw, hub.bus)
    svc = AttachmentService(
        hub.sessions,
        hub.clock,
        fetch_raw,
        tmp_path / "cache",
        cache_bytes=1024 * 1024,
        store_body=reader.store_body,
    )
    scope = AccountScope.of(acct)
    assert svc.find(scope) == []
    assert svc.pending_count(scope) == 1  # only the message with an attachment
    assert svc.pending_count(AccountScope.of(acct + 1000)) == 0
    assert await svc.prefetch(scope) == 1
    assert svc.pending_count(scope) == 0
    assert await svc.prefetch(scope) == 0
    [row] = svc.find(scope)
    assert row.filename == "Invoice March.pdf" and row.kind.value == "pdf"
    c = await svc.content(row.id, scope)
    assert c.path.read_bytes() == pdf and c.size == len(pdf)
    assert c.filename == "Invoice March.pdf" and c.content_type == "application/pdf"


def test_s4_att_api_prefetch(app, browser: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    server = FakeServer()
    svc: AttachmentService = app.state.mh.attachments
    monkeypatch.setattr(svc, "_fetch_raw", server.fetch_raw)
    clock = app.state.mh.clock
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        acct = AccountFactory()
        other = AccountFactory()
        web = AccountFactory(kind=AccountKind.WEB)
        folder = FolderFactory(account=acct)
        for i in range(3):
            m = MessageFactory(
                folder=folder, has_attachments=True, date=clock.now() - timedelta(hours=i)
            )
            server.raws[m.remote_id] = raw_with([(f"f{i}.pdf", "application/pdf", PDF_MIN)])
        MessageFactory(folder=folder, has_attachments=False)
        MessageFactory(folder=FolderFactory(account=other), has_attachments=True)
        MessageFactory(folder=FolderFactory(account=web), has_attachments=True)
        a, w = int(acct.id), int(web.id)
    assert browser.get("/api/v1/attachments", params={"accounts": a}).json()["pending"] == 3
    assert browser.get("/api/v1/attachments", params={"accounts": w}).json()["pending"] == 0

    r = browser.post("/api/v1/attachments/prefetch", params={"accounts": a, "limit": 2})
    assert r.status_code == 200, r.text
    assert r.json() == {"downloaded": 2, "pending": 1}
    # Newest first: f0 and f1 are listed, f2 is not yet.
    names = {i["filename"] for i in listed(browser, accounts=a)}
    assert names == {"f0.pdf", "f1.pdf"}
    r = browser.post("/api/v1/attachments/prefetch", params={"accounts": f"{a},{w}"})
    assert r.json() == {"downloaded": 1, "pending": 0}
    assert len(server.calls) == 3  # the other account was out of scope, the web one skipped
    # The CSRF guard applies to the POST.
    del browser.headers["X-CSRF-Token"]
    assert browser.post("/api/v1/attachments/prefetch").status_code == 403
