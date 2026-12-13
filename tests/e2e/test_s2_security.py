"""Browser-level security tests (Sprint 2 gate).

T-SEC-04: hostile HTML mail is shown inert, inside a sandboxed frame, and no request reaches a
remote host until the user clicks "Show remote images".
T-SEC-03: a page on another origin that auto-submits POSTs to the app is refused with 403 and
changes nothing; the same actions from the app's own UI succeed.
"""

from __future__ import annotations

import http.server
import threading
import time
from collections.abc import Iterator
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text

from mailhub.storage.models import Message, MessageBody
from tests.e2e.conftest import TOKEN, LiveApp
from tests.fixtures.corpus import PNG_1PX
from tests.fixtures.factories import AccountFactory, FolderFactory, MessageFactory, bind
from tests.greenmail import GreenMail

pytestmark = pytest.mark.e2e

EVIL_HOSTS = ("evil.test", "tracker.test", "cdn.test")
HOSTILE_HTML = """
<html><head>
<style>@import url(http://evil.test/import.css);
p.leak { background: url(http://evil.test/css-bg.png) }</style>
<meta http-equiv="refresh" content="0;url=http://evil.test/refresh">
<base href="http://evil.test/">
<link rel="stylesheet" href="http://evil.test/link.css">
</head><body>
<p class="leak" id="first">Hello from a hostile mail</p>
<script>alert('script'); parent.document.title = 'pwned';</script>
<img src="x" onerror="alert('onerror')">
<img src="http://tracker.test/pixel.gif?u=me" width="1" height="1" id="pixel">
<img src="https://cdn.test/logo.png" alt="logo" id="logo">
<a href="javascript:alert('link')" id="jslink">click me</a>
<a href="jav&#x09;ascript:alert('link2')" id="jslink2">and me</a>
<svg onload="alert('svg')"><circle r="5"/></svg>
<div style="background-image: url('http://evil.test/inline-bg.png');
 width: expression(alert(1))">x</div>
<form action="http://evil.test/steal"><input name="pw"></form>
<iframe src="http://evil.test/frame"></iframe>
<p dir="auto">مرحبا بالعالم</p>
</body></html>
"""


def _hostile_raw() -> bytes:
    m = EmailMessage()
    m["From"] = "Mallory <mallory@evil.test>"
    m["To"] = "me@local.test"
    m["Subject"] = "Hostile newsletter"
    m["Message-ID"] = make_msgid(domain="evil.test")
    m.set_content("text version")
    m.add_alternative(HOSTILE_HTML, subtype="html")
    return m.as_bytes()


def _wait(cond: Any, timeout: float = 20.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = cond()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("timed out waiting")


def _api(live_app: LiveApp) -> httpx.Client:
    return httpx.Client(
        base_url=live_app.base_url, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=20
    )


def _open_reader(page: Any, message_id: int) -> None:
    page.wait_for_function("() => window.htmx !== undefined")
    page.evaluate(f"() => htmx.ajax('GET', '/ui/reader/{message_id}', '#reader')")
    page.wait_for_selector(f'#reader article[data-message-id="{message_id}"]')


def test_t_sec_04_hostile_mail_inert_sandboxed_remote_blocked(
    page: Any, live_app: LiveApp, greenmail: GreenMail
) -> None:
    box = greenmail.new_mailbox()
    greenmail.deliver(box.email, _hostile_raw())
    with _api(live_app) as api:
        r = api.post(
            "/api/v1/accounts/imap",
            json={
                "email": box.email,
                "username": box.login,
                "password": box.password,
                "imap_host": "127.0.0.1",
                "imap_port": 3143,
                "imap_security": "none",
                "smtp_host": "127.0.0.1",
                "smtp_port": 3025,
                "smtp_security": "none",
            },
        )
        assert r.status_code == 201, r.text
    sessions = live_app.app.state.mh.sessions

    def synced() -> int | None:
        with sessions() as s:
            return s.scalar(select(Message.id).where(Message.subject == "Hostile newsletter"))

    message_id = _wait(synced)

    remote_requests: list[str] = []
    dialogs: list[str] = []

    def route(r: Any) -> None:
        url = r.request.url
        if any(h in url for h in EVIL_HOSTS):
            remote_requests.append(url)
            r.fulfill(status=200, content_type="image/png", body=PNG_1PX)
        else:
            r.continue_()

    page.context.route("**/*", route)
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
    page.reload()

    _open_reader(page, message_id)
    frame_el = page.locator("#reader iframe.reader-frame")
    sandbox = frame_el.get_attribute("sandbox") or ""
    # Never scripts. Same-origin only so the pane can size the frame (see reader.js).
    assert "allow-scripts" not in sandbox and "allow-same-origin" in sandbox
    frame = frame_el.element_handle().content_frame()
    assert frame is not None
    frame.wait_for_selector("p.leak")
    assert "Hello from a hostile mail" in frame.inner_text("body")
    # Active content was stripped
    hostile = "body :is(script, iframe, form, input, svg, meta, base, link, object, embed)"
    assert frame.locator(hostile).count() == 0
    assert frame.locator("script, meta[http-equiv], base, link").count() == 0
    assert frame.locator("[onerror], [onload], [onclick]").count() == 0
    assert frame.get_by_text("click me").get_attribute("href") is None
    assert frame.get_by_text("and me").get_attribute("href") is None
    assert frame.locator("p[dir=auto]").inner_text() == "مرحبا بالعالم"
    # Nothing can run inside the frame: its hostile script did not touch the parent, and
    # even a script element added to it later (here by the test driver) is not executed.
    ran = frame.evaluate(
        "() => { const s = document.createElement('script');"
        " s.textContent = 'window.parent.document.title = \"pwned\"; window.__ran = 1';"
        " document.body.appendChild(s); return window.__ran === 1 }"
    )
    assert ran is False
    assert page.title() == "mailhub"
    frame_csp = frame.evaluate("() => document.querySelectorAll('meta').length")
    assert frame_csp == 2  # charset + referrer: none of the mail's own <meta> tags
    page.wait_for_timeout(800)  # give any stray load a chance to happen
    assert remote_requests == []
    assert dialogs == []
    assert page.title() == "mailhub"
    with sessions() as s:  # body fetched, message marked read
        assert s.get(MessageBody, message_id) is not None
        m = s.get(Message, message_id)
        assert m is not None and m.is_read

    # The user allows remote images for this message
    page.get_by_role("button", name="Show remote images").click()
    page.wait_for_selector(f'#reader iframe[src="/ui/reader/{message_id}/frame?remote=1"]')
    frame = page.locator("#reader iframe.reader-frame").element_handle().content_frame()
    assert frame is not None
    frame.wait_for_selector("img[alt=logo]")
    frame.wait_for_function(
        "() => [...document.images].filter(i => i.src.startsWith('http'))"
        "    .every(i => i.complete && i.naturalWidth > 0)"
    )
    _wait(lambda: any("tracker.test/pixel.gif" in u for u in remote_requests), 10)
    assert any("cdn.test/logo.png" in u for u in remote_requests)
    assert any("evil.test/css-bg.png" in u for u in remote_requests)  # allowed image now
    # Still never: stylesheet imports, links, refresh, frames, form targets
    for never in ("import.css", "link.css", "/refresh", "/frame", "/steal"):
        assert not any(never in u for u in remote_requests), never
    assert dialogs == []


# -- T-SEC-03 --------------------------------------------------------------------------------


@pytest.fixture
def evil_site() -> Iterator[tuple[str, dict[str, bytes]]]:
    """A second local HTTP server (another origin) serving attacker pages."""
    pages: dict[str, bytes] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = pages.get(self.path, b"not found")
            self.send_response(200 if self.path in pages else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", pages
    server.shutdown()
    server.server_close()


def _seed(live_app: LiveApp) -> tuple[int, int]:
    with live_app.app.state.mh.sessions() as s, s.begin():
        bind(s)
        acct = AccountFactory()
        m = MessageFactory(folder=FolderFactory(account=acct), subject="target")
        s.add(MessageBody(message_id=m.id, text="hi", html="", fetched_at=acct.created_at))
        return int(acct.id), int(m.id)


def _state(live_app: LiveApp, message_id: int) -> tuple[int, bool, int]:
    with live_app.app.state.mh.sessions() as s:
        groups = int(s.execute(text("SELECT count(*) FROM account_group")).scalar_one())
        m = s.get(Message, message_id)
        accounts = int(s.execute(text("SELECT count(*) FROM account")).scalar_one())
        return groups, bool(m and m.is_flagged), accounts


def test_t_sec_03_cross_origin_post_rejected_in_browser(
    page: Any, live_app: LiveApp, evil_site: tuple[str, dict[str, bytes]]
) -> None:
    evil_origin, pages = evil_site
    account_id, message_id = _seed(live_app)
    app = live_app.base_url
    pages["/form.html"] = f"""<!doctype html><html><body>
<form id="f" method="POST" action="{app}/api/v1/account-groups" enctype="text/plain">
<input name='{{"name":"Pwned","account_ids":[{account_id}],"x":"' value='"}}'>
</form><script>document.getElementById('f').submit()</script></body></html>""".encode()
    pages["/flag.html"] = f"""<!doctype html><html><body>
<form id="f" method="POST" action="{app}/ui/reader/{message_id}/flag">
<input name="X-CSRF-Token" value="guess"></form>
<script>document.getElementById('f').submit()</script></body></html>""".encode()
    pages["/fetch.html"] = f"""<!doctype html><html><body><script>
window.done = Promise.all([
  fetch("{app}/api/v1/account-groups", {{method: "POST", mode: "no-cors", credentials: "include",
        headers: {{"Content-Type": "text/plain"}},
        body: JSON.stringify({{name: "Pwned2", account_ids: [{account_id}]}})}}).catch(e => "err"),
  fetch("{app}/api/v1/accounts/{account_id}", {{method: "DELETE", credentials: "include"}})
        .then(r => r.status).catch(e => "blocked"),
]);
</script></body></html>""".encode()

    statuses: dict[str, int] = {}

    def on_response(r: Any) -> None:
        if r.url.startswith(app) and r.request.method in ("POST", "DELETE"):
            statuses[r.url] = r.status

    page.on("response", on_response)
    before = _state(live_app, message_id)
    assert before == (0, False, 1)

    evil = page.context.new_page()
    evil.on("response", on_response)
    with evil.expect_response(f"{app}/api/v1/account-groups") as resp:
        evil.goto(f"{evil_origin}/form.html")
    assert resp.value.status == 403
    assert '"code":"csrf"' in evil.content().replace(" ", "")
    with evil.expect_response(f"{app}/ui/reader/{message_id}/flag") as resp:
        evil.goto(f"{evil_origin}/flag.html")
    assert resp.value.status == 403
    evil.goto(f"{evil_origin}/fetch.html")
    result = evil.evaluate("() => window.done")
    assert result[1] == "blocked"  # the DELETE preflight fails: no CORS for other origins
    evil.close()
    assert _state(live_app, message_id) == before  # nothing changed

    # The same actions from the app's own UI succeed.
    _open_reader(page, message_id)
    page.locator("#reader button.reader-flag").click()
    page.wait_for_selector('#reader button.reader-flag[aria-pressed="true"]')
    status = page.evaluate(
        """async (id) => {
          const csrf = document.cookie.split('; ')
            .find(c => c.startsWith('mh_csrf=')).split('=')[1];
          const r = await fetch('/api/v1/account-groups', {method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
            body: JSON.stringify({name: 'Work', account_ids: [id]})});
          return r.status;
        }""",
        account_id,
    )
    assert status == 201
    groups, flagged, accounts = _state(live_app, message_id)
    assert (groups, flagged, accounts) == (1, True, 1)
