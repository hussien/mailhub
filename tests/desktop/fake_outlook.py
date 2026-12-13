"""A fake "Outlook on the web" for the desktop tests (the real one is not reachable here).

Like the real site it refuses to be framed (X-Frame-Options: DENY and CSP frame-ancestors
'none'), sets a session cookie, can show a desktop notification, open a pop-up and offer a
download. ``?unread=N`` puts "(N)" in the page title like a site showing an unread count.
"""

from __future__ import annotations

import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>{title}</title>
<style>body {{ margin: 0; font: 14px sans-serif; background: #0f6cbd; color: white; }}
 header {{ padding: 12px 16px; font-size: 20px; }} main {{ padding: 16px; background: white;
 color: #222; min-height: 100vh; }} </style></head>
<body><header>Fake Outlook on the web</header>
<main><p id="who">Signed in as session <b id="cookie">{cookie}</b></p>
<p><a id="ext" href="https://example.org/elsewhere" target="_blank">An external link</a></p>
<p><a id="popup-link" href="/popup" target="_blank">Sign-in pop-up</a></p>
<p><a id="dl" href="/file.txt">Download a file</a></p>
<ul><li>Inbox message 1</li><li>Inbox message 2</li></ul></main>
<script>
function cookieValue() {{
  const m = document.cookie.match(/(?:^|; )fake_session=([^;]+)/); return m ? m[1] : "";
}}
function notify(title, body) {{
  return Notification.requestPermission().then((p) => {{
    const opts = {{ body: body || "From Alice: Hello" }};
    if (p === "granted") new Notification(title || "New message", opts);
    return p;
  }});
}}
function openPopup() {{ return !!window.open("/popup", "signin", "width=420,height=520"); }}
function askLocation() {{
  return new Promise((ok) => navigator.geolocation.getCurrentPosition(
    () => ok("granted"), (e) => ok("denied:" + e.code)));
}}
</script></body></html>"""

POPUP = """<!doctype html><html><head><meta charset="utf-8"><title>Fake sign-in</title></head>
<body><p>Fake sign-in pop-up. Session: <b id="cookie">{cookie}</b></p>
<script>
window.popupCookie = (document.cookie.match(/(?:^|; )fake_session=([^;]+)/) || [])[1] || "";
</script>
</body></html>"""

HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Cache-Control": "no-store",
}


class _Handler(BaseHTTPRequestHandler):
    server: FakeOutlookServer

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _cookie(self) -> tuple[str, bool]:
        jar = SimpleCookie(self.headers.get("Cookie", ""))
        if "fake_session" in jar:
            return jar["fake_session"].value, False
        return secrets.token_hex(8), True

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        self.server.requests.append(parts.path)
        value, new = self._cookie()
        if parts.path == "/file.txt":
            body = b"fake attachment\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Disposition", 'attachment; filename="report.txt"')
        elif parts.path in ("/mail/", "/mail", "/popup"):
            unread = query.get("unread", [""])[0]
            title = (
                f"Inbox ({unread}) - Fake Outlook" if unread.isdigit() else "Mail - Fake Outlook"
            )
            tpl = POPUP if parts.path == "/popup" else PAGE
            body = tpl.format(title=title, cookie=value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
        else:
            body = b"not found"
            self.send_response(404)
        for k, v in HEADERS.items():
            self.send_header(k, v)
        if new:
            self.send_header(
                "Set-Cookie", f"fake_session={value}; Path=/; Max-Age=86400; SameSite=Lax"
            )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeOutlookServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[str] = []

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


@contextmanager
def fake_outlook() -> Iterator[FakeOutlookServer]:
    server = FakeOutlookServer()
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        t.join(5)
