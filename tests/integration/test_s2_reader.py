"""Reader: body fetch-and-cache, mark-read through the outbox, FTS update, offline state, and
the reader/frame routes with their security headers (Sprint 2, agent D).

The test plan has no row of its own for the body cache; those tests carry ``s2_reader`` in
their names. Rows covered in part: T-SRCH-01 (body and attachment names become searchable),
T-MAIL-07 (inline image and attachments shown), T-SEC-04 (frame isolation headers).
"""

# ruff: noqa: RUF001  (Arabic sample text on purpose)
from __future__ import annotations

import base64
from email.message import EmailMessage
from email.utils import make_msgid

import pytest
from sqlalchemy import select, text
from starlette.testclient import TestClient

from mailhub.domain.scope import AccountScope
from mailhub.services.reader import BodyState, ReaderService
from mailhub.storage.models import Account, Message, MessageBody, PendingOperation
from mailhub.storage.repos import SettingsRepo
from tests.fixtures.corpus import PDF_MIN, PNG_1PX
from tests.fixtures.factories import AccountFactory, FolderFactory, MessageFactory, bind
from tests.fixtures.mail import make_raw
from tests.greenmail import GreenMail
from tests.integration.conftest import Hub
from tests.integration.test_s1_accounts import Spy, add

pytestmark = pytest.mark.integration


def service(hub: Hub) -> ReaderService:
    async def fetch_raw(account_id: int, folder: str, remote_id: str) -> bytes:
        return await hub.worker(account_id).fetch_body(folder, remote_id)

    return ReaderService(hub.sessions, hub.clock, hub.actions, fetch_raw, hub.bus)


def rich_raw(subject: str) -> bytes:
    m = EmailMessage()
    m["From"] = "Alice <alice@example.com>"
    m["To"] = "me@local.test"
    m["Subject"] = subject
    m["Message-ID"] = make_msgid(domain="test.local")
    m.set_content("plain zebracorn text")
    m.add_alternative(
        '<p>Hello <b>zebracorn</b></p><img src="cid:logo123@test"><script>alert(1)</script>',
        subtype="html",
    )
    html_part = m.get_payload()[1]
    html_part.add_related(PNG_1PX, "image", "png", cid="<logo123@test>")
    m.add_attachment(PDF_MIN, maintype="application", subtype="pdf", filename="report-q1.pdf")
    return m.as_bytes()


async def _one_message(hub: Hub, greenmail: GreenMail, raw: bytes) -> tuple[int, int, Spy]:
    box = greenmail.new_mailbox()
    greenmail.append(box, raw, when=hub.clock.now())
    a = await add(hub, box)
    hub.wrap[a] = Spy
    await hub.sync(a)
    [m] = hub.messages(a)
    providers = hub.providers[a]
    spy = providers[-1]
    assert isinstance(spy, Spy)
    return a, m.id, spy


async def test_s2_reader_body_fetched_once_then_cached(hub: Hub, greenmail: GreenMail) -> None:
    _, mid, spy = await _one_message(hub, greenmail, rich_raw("cache me"))
    svc = service(hub)
    assert spy.calls.count("fetch_body") == 0  # sync fetches headers only

    view = await svc.open(mid)
    assert view.state is BodyState.READY
    assert "zebracorn" in view.html and "zebracorn" in view.text
    assert spy.calls.count("fetch_body") == 1
    with hub.sessions() as s:
        m = s.get(Message, mid)
        body = s.get(MessageBody, mid)
        assert m is not None and body is not None
        assert m.body_fetched and m.preview.startswith("plain zebracorn")
        assert m.has_attachments
        assert body.fetched_at == hub.clock.now()

    again = await svc.open(mid)
    assert again.html == view.html
    assert spy.calls.count("fetch_body") == 1  # second open: no provider call


async def test_s2_reader_open_marks_read_through_outbox(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    greenmail.append(box, make_raw("unread one"), when=hub.clock.now())
    a = await add(hub, box)
    await hub.sync(a)
    [m] = hub.messages(a)
    assert not m.is_read

    view = await service(hub).open(m.id)
    assert view.is_read
    assert hub.messages(a)[0].is_read  # optimistic local change
    with hub.sessions() as s:
        ops = s.scalars(select(PendingOperation)).all()
    assert [o.kind for o in ops] == ["mark_read"]
    assert "mail.changed" in hub.bus.kinds()

    await hub.sync(a)  # replays the outbox
    with greenmail.imap(box) as c:
        c.select('"INBOX"', readonly=True)
        _, data = c.uid("SEARCH", "SEEN")
    assert data[0].split(), "server copy should be \\Seen"
    await hub.sync(a)  # the next pass sees the server's \Seen flag
    assert hub.messages(a)[0].is_read

    # Opening a read message queues nothing more.
    await service(hub).open(m.id)
    assert hub.count("SELECT count(*) FROM pending_operation WHERE kind='mark_read'") == 1


async def test_t_srch_01_opened_body_and_attachment_names_searchable(
    hub: Hub, greenmail: GreenMail
) -> None:
    _, mid, _ = await _one_message(hub, greenmail, rich_raw("search me"))

    def hits(query: str) -> list[int]:
        with hub.sessions() as s:
            rows = s.execute(
                text("SELECT rowid FROM message_fts WHERE message_fts MATCH :q"), {"q": query}
            ).all()
            return [r[0] for r in rows]

    assert hits("body:zebracorn") == []
    await service(hub).open(mid)
    assert hits("body:zebracorn") == [mid]
    assert hits('attachment_names:"report"') == [mid]
    assert hits("subject:search") == [mid]  # header columns kept
    assert hub.fts_rows() == 1


async def test_t_mail_07_inline_image_and_attachments_in_reader(
    hub: Hub, greenmail: GreenMail
) -> None:
    _, mid, _ = await _one_message(hub, greenmail, rich_raw("rich"))
    svc = service(hub)
    view = await svc.open(mid)
    names = [a.filename for a in view.visible_attachments]
    assert names == ["report-q1.pdf"]
    assert view.visible_attachments[0].size_label == f"{len(PDF_MIN)} B"
    body = svc.cached_body(mid)
    assert body is not None
    data_url = svc.inline_image(body, "logo123@test")
    assert data_url == "data:image/png;base64," + base64.b64encode(PNG_1PX).decode()
    assert svc.inline_image(body, "%3Clogo123@test%3E") == data_url
    assert svc.inline_image(body, "other@test") is None


async def test_s2_reader_offline_uncached_shows_friendly_state(
    hub: Hub, greenmail: GreenMail
) -> None:
    box = greenmail.new_mailbox()
    greenmail.append(box, make_raw("offline"), when=hub.clock.now())
    a = await add(hub, box)
    await hub.sync(a)
    [m] = hub.messages(a)
    await hub.worker(a).close()
    with hub.sessions() as s, s.begin():  # the server "goes away"
        acct = s.get(Account, a)
        assert acct is not None
        acct.config = {**acct.config, "imap_port": 1, "timeout": 2.0}

    view = await service(hub).open(m.id)
    assert view.state is BodyState.OFFLINE
    assert "offline" in view.state_detail
    assert view.subject == "offline"  # header data still shown
    with hub.sessions() as s:
        assert s.get(MessageBody, m.id) is None
        msg = s.get(Message, m.id)
        assert msg is not None and not msg.body_fetched


async def test_s2_reader_message_gone_on_server(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    greenmail.append(box, make_raw("vanishing"), when=hub.clock.now())
    a = await add(hub, box)
    await hub.sync(a)
    [m] = hub.messages(a)
    with greenmail.imap(box) as c:
        c.select('"INBOX"')
        c.store("1", "+FLAGS", "(\\Deleted)")
        c.expunge()
    view = await service(hub).open(m.id)
    assert view.state is BodyState.GONE


async def test_s2_reader_respects_scope(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    greenmail.append(box, make_raw("scoped"), when=hub.clock.now())
    a = await add(hub, box)
    await hub.sync(a)
    [m] = hub.messages(a)
    from mailhub.domain.errors import NotFound

    with pytest.raises(NotFound):
        await service(hub).open(m.id, AccountScope.of(a + 1000))
    with hub.sessions() as s, s.begin():
        SettingsRepo(s).put("active_scope", [a + 1000])
    # A saved scope naming only removed accounts falls back to All.
    assert (await service(hub).open(m.id)).message_id == m.id


async def test_s2_reader_flag_unread_archive_go_through_outbox(
    hub: Hub, greenmail: GreenMail
) -> None:
    box = greenmail.new_mailbox()
    greenmail.append(box, make_raw("act on me"), when=hub.clock.now())
    greenmail.append(box, make_raw("x"), folder="Archive", when=hub.clock.now())
    a = await add(hub, box)
    await hub.sync(a)
    m = next(x for x in hub.messages(a) if x.subject == "act on me")
    svc = service(hub)
    view = await svc.open(m.id)
    assert view.can_archive
    svc.set_flag(m.id, True)
    assert svc.view(m.id).is_flagged
    svc.mark_unread(m.id)
    assert not svc.view(m.id).is_read
    svc.archive(m.id)
    with hub.sessions() as s:
        kinds = [o.kind for o in s.scalars(select(PendingOperation).order_by(PendingOperation.id))]
    assert kinds == ["mark_read", "flag", "mark_unread", "move"]
    await hub.sync(a)
    assert greenmail.count(box, "Archive") == 2
    assert not svc.view(m.id).can_archive  # already in Archive


# -- web routes (no network: bodies are seeded) -----------------------------------------------


def _seed(app, *, html: str = "", text_body: str = "", cached: bool = True) -> int:  # type: ignore[no-untyped-def]
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        acct = AccountFactory(display_name="Work", color="#ff0000")
        folder = FolderFactory(account=acct)
        MessageFactory(folder=folder, subject="other in thread", thread_key="<t1@x>")
        m = MessageFactory(
            folder=folder, subject="مرحبا subject", thread_key="<t1@x>", to_addrs="me@x"
        )
        if cached:
            s.add(
                MessageBody(
                    message_id=m.id,
                    text=text_body,
                    html=html,
                    attachments=[
                        {
                            "filename": "a.pdf",
                            "content_type": "application/pdf",
                            "size": 2048,
                            "content_id": None,
                            "inline": False,
                        }
                    ],
                    fetched_at=acct.created_at,
                )
            )
            m.body_fetched = True
        return int(m.id)


HX = {"HX-Request": "true"}
EVIL_HTML = (
    '<p onclick="alert(1)">Hi</p><script>alert(1)</script>'
    '<img src="https://track.example/p.gif" width="1" height="1">'
    '<a href="javascript:alert(1)">bad</a><a href="https://ok.example/">good</a>'
)


def test_t_sec_04_reader_renders_body_only_in_sandboxed_frame(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    mid = _seed(app, html=EVIL_HTML)
    r = browser.get(f"/ui/reader/{mid}", headers=HX)
    assert r.status_code == 200, r.text
    page = r.text
    assert "<html" not in page  # HTMX partial
    # Same-origin (so the pane can size the frame to the body) but never scripts.
    assert 'sandbox="allow-same-origin allow-popups allow-popups-to-escape-sandbox"' in page
    assert "allow-scripts" not in page
    assert f'src="/ui/reader/{mid}/frame"' in page
    assert "alert(1)" not in page and "track.example" not in page
    assert "Show remote images" in page
    for action in ("mode=reply", "mode=reply_all", "mode=forward", "/flag", "/unread"):
        assert action in page
    assert "a.pdf" in page and "2 KB" in page
    assert "Work" in page and "background: #ff0000" in page
    assert 'dir="auto">مرحبا subject' in page
    assert "other in thread" not in page and "Conversation (2)" in page

    f = browser.get(f"/ui/reader/{mid}/frame")
    csp = f.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "img-src data:;" in csp
    assert "sandbox allow-same-origin allow-popups" in csp and "allow-scripts" not in csp
    assert "script-src" not in csp  # falls back to default-src 'none'
    assert "frame-ancestors 'self'" in csp
    assert f.headers["x-frame-options"] == "SAMEORIGIN"
    assert "<script" not in f.text and "onclick" not in f.text and "javascript:" not in f.text
    assert "track.example" not in f.text
    assert 'href="https://ok.example/"' in f.text and 'rel="noopener noreferrer"' in f.text
    assert '<body dir="auto">' in f.text


def test_t_sec_04_remote_images_after_allow(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    mid = _seed(app, html=EVIL_HTML)
    r = browser.get(f"/ui/reader/{mid}?remote=1", headers=HX)
    assert f'src="/ui/reader/{mid}/frame?remote=1"' in r.text
    assert "Show remote images" not in r.text
    f = browser.get(f"/ui/reader/{mid}/frame?remote=1")
    assert "img-src data: http: https:" in f.headers["content-security-policy"]
    assert 'src="https://track.example/p.gif"' in f.text
    assert "<script" not in f.text


def test_s2_reader_plain_text_escaped_and_linked(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    mid = _seed(app, text_body="Hi <b>there</b>\nhttps://ok.example/x?a=1&b=2\n\nمرحبا")
    page = browser.get(f"/ui/reader/{mid}", headers=HX).text
    assert "<iframe" not in page
    assert "Hi &lt;b&gt;there&lt;/b&gt;" in page
    assert (
        '<a href="https://ok.example/x?a=1&amp;b=2" target="_blank" rel="noopener noreferrer">'
        in page
    )
    assert '<p dir="auto">مرحبا</p>' in page


def test_s2_reader_uncached_without_credentials_needs_reauth(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    mid = _seed(app, cached=False)
    r = browser.get(f"/ui/reader/{mid}", headers=HX)
    assert r.status_code == 200
    assert "Sign in to this account again" in r.text
    f = browser.get(f"/ui/reader/{mid}/frame")
    assert (
        f.status_code == 200 and '<body dir="auto"><div class="mh-scroll"></div></body>' in f.text
    )


def test_s2_reader_full_page_and_missing_message(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    mid = _seed(app, html="<p>x</p>")
    full = browser.get(f"/ui/reader/{mid}")
    assert full.status_code == 200 and "<html" in full.text and 'id="reader"' in full.text
    missing = browser.get("/ui/reader/999999", headers=HX)
    assert missing.status_code == 404 and missing.json()["code"] == "not_found"
    assert browser.get("/ui/reader/999999/frame").status_code == 404


def test_s2_reader_action_routes(app, browser: TestClient) -> None:  # type: ignore[no-untyped-def]
    mid = _seed(app, html="<p>x</p>")
    r = browser.post(f"/ui/reader/{mid}/flag", headers=HX)
    assert r.status_code == 200 and "Unflag" in r.text
    r = browser.post(f"/ui/reader/{mid}/unflag", headers=HX)
    assert r.status_code == 200 and ">Flag<" in r.text
    r = browser.post(f"/ui/reader/{mid}/unread", headers=HX)
    assert "Marked as unread" in r.text
    r = browser.post(f"/ui/reader/{mid}/archive", headers=HX)
    assert r.status_code == 400 and "no Archive folder" in r.json()["message"]
    with app.state.mh.sessions() as s:
        kinds = [o.kind for o in s.scalars(select(PendingOperation).order_by(PendingOperation.id))]
    assert kinds == ["flag", "unflag", "mark_unread"]
    # Without the CSRF header, actions are refused.
    del browser.headers["X-CSRF-Token"]
    assert browser.post(f"/ui/reader/{mid}/flag", headers=HX).status_code == 403


def test_t_sec_04_app_security_headers(browser: TestClient) -> None:
    r = browser.get("/")
    csp = r.headers["content-security-policy"]
    assert "script-src 'self' 'unsafe-eval'" in csp
    assert "frame-ancestors 'none'" in csp and "object-src 'none'" in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["cross-origin-opener-policy"] == "same-origin"
    assert r.headers["x-content-type-options"] == "nosniff"
    # Error responses from the guard carry them too.
    denied = browser.get("/api/v1/accounts", headers={"Host": "evil.example:8765"})
    assert denied.status_code == 403 and denied.headers["x-frame-options"] == "DENY"
