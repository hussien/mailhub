"""A fake "Outlook on the web" for the desktop tests (the real one is not reachable here).

Like the real site it refuses to be framed (X-Frame-Options: DENY and CSP frame-ancestors
'none'), sets a session cookie, can show a desktop notification, open a pop-up and offer a
download. ``?unread=N`` puts "(N)" in the page title like a site showing an unread count.

For the mail collector it also has an inbox like Outlook on the web's: ``/mail/inbox`` loads its
conversations with ``fetch`` from ``/owa/service.svc?action=FindConversation`` (paged, more on
scrolling the list) and ``/mail/inbox/id/<item id>`` loads one conversation's messages with
``XMLHttpRequest`` from ``action=GetConversationItems``, both wrapped like Outlook's answers.
Tests set ``server.conversations``; ``server.mail_mode`` is "json" (like Outlook), "dom" (the
page shows the same mail without any service.svc call) or "signin" (redirects to a sign-in page
on another host).
"""

from __future__ import annotations

import html
import json
import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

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

MAIL_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Mail - Fake Outlook</title>
<style>body {{ margin: 0; font: 14px sans-serif; }} #list {{ height: 300px; overflow: auto;
 width: 400px; }} [role=option] {{ height: 200px; border-bottom: 1px solid #ccc; }}</style></head>
<body><div role="listbox" id="list" aria-label="Message list">{rows}</div>
<div id="pane">{pane}</div>
<script>
const MODE = {mode}, OPEN = {open};
let next = 0, busy = false;
function render(convs) {{
  const list = document.getElementById("list");
  for (const c of convs) {{
    const row = document.createElement("div");
    row.setAttribute("role", "option");
    row.setAttribute("data-convid", c.ConversationId.Id);
    row.setAttribute("aria-label",
      (c.UnreadCount ? "Unread " : "") + c.UniqueSenders[0] + " " + c.ConversationTopic);
    row.textContent = c.ConversationTopic;
    // Like Outlook: clicking a row opens its conversation in the reading pane.
    row.addEventListener("click", () => openItem(c.ConversationId.Id));
    list.appendChild(row);
  }}
}}
function page() {{
  if (busy || next === null) return;
  busy = true;
  fetch("/owa/service.svc?action=FindConversation", {{method: "POST",
    headers: {{"Content-Type": "application/json; charset=utf-8", "Action": "FindConversation"}},
    body: JSON.stringify({{__type: "FindConversationJsonRequest:#Exchange",
      Body: {{Paging: {{Offset: next, MaxEntriesReturned: 25}}}}}})}})
  .then((r) => r.json()).then((data) => {{
    const root = data.Body.ResponseMessages.Items[0].RootFolder;
    render(root.Conversations);
    next = root.IncludesLastItemInRange ? null : next + root.Conversations.length;
    busy = false;
  }});
}}
function openItem(id) {{
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/owa/service.svc?action=GetConversationItems");
  xhr.setRequestHeader("Content-Type", "application/json");
  xhr.onload = () => {{
    const conv = JSON.parse(xhr.responseText).Body.ResponseMessages.Items[0].Conversation;
    const pane = document.getElementById("pane");
    pane.textContent = "";
    for (const node of conv.ConversationNodes) for (const item of node.Items) {{
      const div = document.createElement("div");
      div.setAttribute("aria-label", "Message body");
      div.innerHTML = item.UniqueBody.Value;
      pane.appendChild(div);
    }}
  }};
  xhr.send(JSON.stringify({{__type: "GetConversationItemsJsonRequest:#Exchange",
    Body: {{ItemId: id}}}}));
}}
if (MODE === "json" || MODE === "moved") {{
  document.getElementById("list").addEventListener("scroll", (e) => {{
    const el = e.target;
    if (el.scrollTop + el.clientHeight >= el.scrollHeight - 5) page();
  }});
  page();
  if (OPEN) openItem(OPEN);
}}
</script></body></html>"""

LOGIN_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Sign in</title></head>
<body><form><input name="loginfmt" placeholder="Email"></form></body></html>"""


@dataclass
class FakeItem:
    id: str
    subject: str
    sender: str
    email: str
    date: str  # as Outlook sends it
    html: str
    in_inbox: bool = True
    read: bool = True


@dataclass
class FakeConversation:
    id: str
    items: list[FakeItem] = field(default_factory=list)
    flagged: bool = False

    @property
    def inbox_items(self) -> list[FakeItem]:
        return [i for i in self.items if i.in_inbox]

    @property
    def last(self) -> FakeItem:
        return self.inbox_items[-1]

    def owa(self) -> dict[str, Any]:
        last = self.last
        return {
            "__type": "ConversationType:#Exchange",
            "ConversationId": {"__type": "ItemId:#Exchange", "Id": self.id},
            "ConversationTopic": self.items[0].subject,
            "UniqueRecipients": ["Researcher"],
            "UniqueSenders": [last.sender],
            "LastDeliveryTime": last.date,
            "ItemIds": [{"__type": "ItemId:#Exchange", "Id": i.id} for i in self.inbox_items],
            "UnreadCount": sum(1 for i in self.inbox_items if not i.read),
            "FlagStatus": "Flagged" if self.flagged else "NotFlagged",
            "HasAttachments": False,
            "Preview": "Preview of " + self.items[0].subject,
        }


def owa_item(conv: FakeConversation, item: FakeItem) -> dict[str, Any]:
    return {
        "__type": "Message:#Exchange",
        "ItemId": {"Id": item.id, "ChangeKey": "CQAAAB"},
        "ConversationId": {"Id": conv.id},
        "InternetMessageId": f"<{item.id.strip('=')}@uni.example>",
        "Subject": item.subject,
        "From": {"Mailbox": {"Name": item.sender, "EmailAddress": item.email}},
        "ToRecipients": [{"Name": "Researcher", "EmailAddress": "concordia@uni.example"}],
        "DateTimeReceived": item.date,
        "DateTimeSent": item.date,
        "IsRead": item.read,
        "HasAttachments": False,
        "Preview": item.html[:40],
        "UniqueBody": {"BodyType": "HTML", "Value": item.html},
    }


def sample_mailbox() -> list[FakeConversation]:
    """Three conversations, newest first; the second has the account's own reply in it."""
    return [
        FakeConversation(
            "CONV1+a/=",
            [FakeItem("ITEM1+x/=", "Grant deadline", "Alice", "alice@uni.example",
                      "2026-12-10T09:30:00Z", "<p>The <b>grant</b> is due Friday.</p>",
                      read=False)],
        ),
        FakeConversation(
            "CONV2",
            [
                FakeItem("ITEM2a", "Seminar room", "Bob", "bob@uni.example",
                         "2026-12-09T15:00:00", "<p>Room 204?</p>"),
                FakeItem("ITEM2b", "RE: Seminar room", "Researcher", "concordia@uni.example",
                         "2026-12-09T15:10:00", "<p>Yes, 204.</p>", in_inbox=False),
                FakeItem("ITEM2c", "RE: Seminar room", "Bob", "bob@uni.example",
                         "2026-12-09T16:00:00+00:00", "<p>Booked.</p>"),
            ],
            flagged=True,
        ),
        FakeConversation(
            "CONV3",
            [FakeItem("ITEM3", "Library hours", "Carol", "carol@uni.example",
                      "2026-12-01T08:00:00Z", "<p>Open late.</p>")],
        ),
    ]  # fmt: skip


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

    def _send(self, status: int, body: bytes, ctype: str, extra: dict[str, str]) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for k, v in {**HEADERS, **extra}.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _mail_page(self, path: str, cookie: str, new: bool) -> None:
        srv = self.server
        extra = {}
        if new:
            extra["Set-Cookie"] = f"fake_session={cookie}; Path=/; Max-Age=86400; SameSite=Lax"
        if srv.mail_mode == "moved" and self.headers.get("Host", "").startswith("localhost"):
            # Like outlook.office.com sending work accounts on to outlook.cloud.microsoft.
            port = srv.server_address[1]
            extra["Location"] = f"http://127.0.0.1:{port}{self.path}"
            self._send(302, b"", "text/html", extra)
            return
        if srv.mail_mode == "signin":
            port = srv.server_address[1]
            extra["Location"] = f"http://localhost:{port}/login"
            self._send(302, b"", "text/html", extra)
            return
        open_id = unquote(path.split("/id/", 1)[1]) if "/id/" in path else None
        if (
            open_id
            and not srv.url_opens_conversations
            and srv.find(open_id, items_only=True) is None
        ):
            # Like Outlook: an address with a conversation id goes back to the mail start page.
            extra["Location"] = "/mail/inbox"
            self._send(302, b"", "text/html", extra)
            return
        rows = pane = ""
        if srv.mail_mode == "dom":
            rows = "".join(
                f'<div role="option" data-convid="{html.escape(c.id)}" aria-label="'
                f"{'Unread ' if c.owa()['UnreadCount'] else ''}{html.escape(c.last.sender)} "
                f'{html.escape(c.items[0].subject)}">{html.escape(c.items[0].subject)}</div>'
                for c in srv.conversations
            )
        if open_id and (srv.mail_mode == "dom" or srv.items_from_page):
            found = srv.find(open_id)
            if found:
                pane = f'<div aria-label="Message body">{found[1].html}</div>'
            open_id = None  # the page does not ask service.svc for it
        body = MAIL_PAGE.format(
            rows=rows, pane=pane, mode=json.dumps(srv.mail_mode), open=json.dumps(open_id)
        )
        self._send(200, body.encode(), "text/html; charset=utf-8", extra)

    def do_POST(self) -> None:
        parts = urlsplit(self.path)
        action = parse_qs(parts.query).get("action", [""])[0]
        length = int(self.headers.get("Content-Length") or 0)
        try:
            request = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            request = {}
        srv = self.server
        srv.owa_requests.append(action)
        if parts.path != "/owa/service.svc" or srv.mail_mode not in ("json", "moved"):
            self._send(404, b"not found", "text/plain", {})
            return
        if action == "FindConversation":
            paging = request.get("Body", {}).get("Paging", {})
            offset = int(paging.get("Offset", 0))
            convs = srv.conversations[offset : offset + srv.page_size]
            root = {
                "Conversations": [
                    {k: v for k, v in c.owa().items() if k != "ItemIds" or srv.list_item_ids}
                    for c in convs
                ],
                "TotalConversationsInView": len(srv.conversations),
                "IncludesLastItemInRange": offset + srv.page_size >= len(srv.conversations),
            }
            item = {"__type": "FindConversationResponseMessage:#Exchange", "RootFolder": root}
        elif action == "GetConversationItems":
            found = srv.find(str(request.get("Body", {}).get("ItemId", "")))
            if found is None:
                self._send(404, b"not found", "text/plain", {})
                return
            conv = found[0]
            nodes = [{"Items": [owa_item(conv, i)]} for i in conv.items]
            item = {"Conversation": {"ConversationId": {"Id": conv.id}, "ConversationNodes": nodes}}
        else:
            self._send(400, b"unknown action", "text/plain", {})
            return
        answer = {"Header": {}, "Body": {"ResponseMessages": {"Items": [item]}}}
        self._send(200, json.dumps(answer).encode(), "application/json; charset=utf-8", {})

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        self.server.requests.append(parts.path)
        value, new = self._cookie()
        if parts.path == "/mail/inbox" or parts.path.startswith("/mail/inbox/id/"):
            self._mail_page(parts.path, value, new)
            return
        if parts.path == "/login":
            self._send(200, LOGIN_PAGE.encode(), "text/html; charset=utf-8", {})
            return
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
        self.owa_requests: list[str] = []  # the service.svc actions the pages asked for
        self.conversations: list[FakeConversation] = sample_mailbox()
        self.mail_mode = "json"
        self.page_size = 25
        self.items_from_page = False  # opened messages shown without GetConversationItems
        self.list_item_ids = True  # False: like Outlook's list, no ItemIds (open by conversation)
        # False: like Outlook, /mail/inbox/id/<conversation id> does not open the conversation.
        self.url_opens_conversations = True

    def find(
        self, item_id: str, *, items_only: bool = False
    ) -> tuple[FakeConversation, FakeItem] | None:
        for c in self.conversations:
            if c.id == item_id and not items_only:  # GetConversationItems takes a conversation
                return c, c.last
            for i in c.items:
                if i.id == item_id:
                    return c, i
        return None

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
