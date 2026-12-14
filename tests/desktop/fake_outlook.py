"""A fake "Outlook on the web" for the desktop tests (the real one is not reachable here).

Like the real site it refuses to be framed (X-Frame-Options: DENY and CSP frame-ancestors
'none'), sets a session cookie, can show a desktop notification, open a pop-up and offer a
download. ``?unread=N`` puts "(N)" in the page title like a site showing an unread count.

For the mail collector it also has an inbox like Outlook on the web's: ``/mail/inbox`` loads its
conversations with ``fetch`` from ``/owa/service.svc?action=FindConversation`` (paged, more on
scrolling the list) and ``/mail/inbox/id/<item id>`` loads one conversation's messages with
``XMLHttpRequest`` from ``action=GetConversationItems`` (or, with ``server.item_action =
"GetItem"``, one message from ``action=GetItem``), wrapped like Outlook's answers. Items with
``attachments`` list them like Outlook (``Attachments``: names, sizes, types and attachment ids;
the fake has no bytes to give).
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
from datetime import UTC, date, datetime, timedelta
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
function askMedia(video) {{
  window.mediaResult = "";
  navigator.mediaDevices.getUserMedia({{ audio: true, video: !!video }}).then(
    (s) => {{ s.getTracks().forEach((t) => t.stop()); window.mediaResult = "granted"; }},
    (e) => {{ window.mediaResult = "denied:" + e.name; }});
  return 1;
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
const MODE = {mode}, OPEN = {open}, ITEM_ACTION = {item_action};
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
function showItems(items) {{
  const pane = document.getElementById("pane");
  pane.textContent = "";
  for (const item of items) {{
    const div = document.createElement("div");
    div.setAttribute("aria-label", "Message body");
    div.innerHTML = item.UniqueBody.Value;
    pane.appendChild(div);
  }}
}}
function getItem(id) {{
  fetch("/owa/service.svc?action=GetItem", {{method: "POST",
    headers: {{"Content-Type": "application/json; charset=utf-8", "Action": "GetItem"}},
    body: JSON.stringify({{__type: "GetItemJsonRequest:#Exchange",
      Body: {{ItemIds: [{{__type: "ItemId:#Exchange", Id: id}}]}}}})}})
  .then((r) => r.json()).then((data) => showItems(data.Body.ResponseMessages.Items[0].Items));
}}
function openItem(id) {{
  if (ITEM_ACTION === "GetItem") return getItem(id);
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

CALENDAR_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Calendar - Fake Outlook</title></head>
<body><div id="grid" aria-label="Calendar"></div>
<script>
const RANGE = {range}, MODE = {mode};
const grid = document.getElementById("grid");
function show(subject) {{
  const div = document.createElement("div");
  div.textContent = subject;
  grid.appendChild(div);
}}
if (MODE === "rest") {{
  // Like the newer Outlook calendar: a REST answer with lower-case fields and times in UTC.
  fetch("/ows/beta/calendarview?start=" + RANGE[0] + "&end=" + RANGE[1],
        {{headers: {{"Accept": "application/json"}}}})
  .then((r) => r.json()).then((data) => {{ for (const ev of data.value) show(ev.subject); }});
}} else if (MODE === "graphql") {{
  // Like new Outlook: a GraphQL answer (sent as text/plain) with its own field names.
  fetch("/outlookgatewayb2/graphql", {{method: "POST",
    headers: {{"Content-Type": "application/json"}},
    body: JSON.stringify({{operationName: "CalendarViewQuery",
                          variables: {{start: RANGE[0], end: RANGE[1]}}}})}})
  .then((r) => r.text()).then((t) => {{
    for (const edge of JSON.parse(t).data.calendarView.edges) show(edge.node.subject);
  }});
}} else if (MODE === "screen") {{
  // Events the page's data does not show in a readable way: only the screen tells them, in the
  // labels screen readers get.
  fetch("/outlookgatewayb2/graphql", {{method: "POST", body: JSON.stringify({{
    operationName: "StartupQuery", screen: true, variables: {{start: RANGE[0], end: RANGE[1]}}}})}})
  .then((r) => r.text()).then((t) => {{
    const day = document.createElement("div");
    day.setAttribute("aria-label", "Monday, " + RANGE[0] + ", no events");
    grid.appendChild(day);
    for (const ev of JSON.parse(t).screen) {{
      const s = new Date(ev.start), e = new Date(ev.end);
      const time = (d) => d.toLocaleTimeString("en-US", {{hour: "numeric", minute: "2-digit"}});
      const date = (d) => d.toLocaleDateString("en-US", {{weekday: "long", year: "numeric",
                                                         month: "long", day: "numeric"}});
      const label = ev.allDay
        ? ev.subject + ", all day event, " + date(new Date(ev.start.slice(0, 10) + "T12:00:00"))
          + " to " + date(new Date(ev.endDay + "T12:00:00")) + ", Busy"
        : ev.subject + ", " + time(s) + " to " + time(e) + ", " + date(s) + ", "
          + ev.location + ", Busy";
      const div = document.createElement("div");
      div.setAttribute("role", "button");
      div.setAttribute("aria-label", label);
      div.textContent = ev.subject;
      grid.appendChild(div);
    }}
  }});
}} else fetch("/owa/service.svc?action=GetCalendarView", {{method: "POST",
  headers: {{"Content-Type": "application/json; charset=utf-8", "Action": "GetCalendarView"}},
  body: JSON.stringify({{__type: "GetCalendarViewJsonRequest:#Exchange",
    Body: {{RangeStart: RANGE[0], RangeEnd: RANGE[1]}}}})}})
.then((r) => r.json()).then((data) => {{ for (const ev of data.Body.Items) show(ev.Subject); }});
</script></body></html>"""

COMPOSE_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<title>New event - Fake Outlook</title></head>
<body><form id="compose"><input id="subject" value="{subject}"></form></body></html>"""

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
    # Outlook's own attachment entries (FileAttachment, ItemAttachment, ReferenceAttachment)
    attachments: list[dict[str, Any]] = field(default_factory=list)

    @property
    def has_attachments(self) -> bool:
        return any(not a.get("IsInline") for a in self.attachments)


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
            "HasAttachments": any(i.has_attachments for i in self.inbox_items),
            "Preview": "Preview of " + self.items[0].subject,
        }


def owa_attachment(
    att_id: str,
    name: str,
    size: int,
    content_type: str | None,
    *,
    kind: str = "FileAttachment",
    inline: bool = False,
    content_id: str | None = None,
) -> dict[str, Any]:
    """An attachment entry like Outlook's service.svc answers carry it."""
    out: dict[str, Any] = {
        "__type": f"{kind}:#Exchange",
        "AttachmentId": {"__type": "AttachmentId:#Exchange", "Id": att_id},
        "Name": name,
        "Size": size,
        "IsInline": inline,
    }
    if content_type is not None:
        out["ContentType"] = content_type
    if content_id is not None:
        out["ContentId"] = content_id
    return out


def owa_item(conv: FakeConversation, item: FakeItem) -> dict[str, Any]:
    extra: dict[str, Any] = {"Attachments": item.attachments} if item.attachments else {}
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
        "HasAttachments": item.has_attachments,
        "Preview": item.html[:40],
        "UniqueBody": {"BodyType": "HTML", "Value": item.html},
        **extra,
    }


def owa_event(
    item_id: str, subject: str, start: str, end: str, *, all_day: bool = False, **kw: Any
) -> dict[str, Any]:
    return {
        "__type": "CalendarItem:#Exchange",
        "ItemId": {"Id": item_id, "ChangeKey": "ck"},
        "Subject": subject,
        "Start": start,
        "End": end,
        "IsAllDayEvent": all_day,
        "Location": {"DisplayName": kw.get("location", "")},
        "Organizer": {"Mailbox": {"Name": "Alice Prof", "EmailAddress": "alice@concordia.ca"}},
        "CalendarItemType": kw.get("kind", "Single"),
        "IsCancelled": kw.get("cancelled", False),
    }


def rest_event(e: dict[str, Any]) -> dict[str, Any]:
    """The same event as Outlook's REST answers show it (times in UTC, no offset)."""

    def utc(text: str) -> dict[str, str]:
        t = datetime.fromisoformat(text).astimezone(UTC)
        return {"dateTime": t.strftime("%Y-%m-%dT%H:%M:%S.0000000"), "timeZone": "UTC"}

    org = e["Organizer"]["Mailbox"]
    return {
        "@odata.type": "#Microsoft.OutlookServices.Event",
        "id": "R" + e["ItemId"]["Id"],
        "subject": e["Subject"],
        "start": utc(e["Start"]),
        "end": utc(e["End"]),
        "isAllDay": e["IsAllDayEvent"],
        "location": {"displayName": e["Location"]["DisplayName"]},
        "organizer": {"emailAddress": {"name": org["Name"], "address": org["EmailAddress"]}},
        "isCancelled": e["IsCancelled"],
        "type": "singleInstance",
    }


def graphql_event(e: dict[str, Any]) -> dict[str, Any]:
    """The same event as new Outlook's GraphQL answers might show it: no type name, other field
    names, times in UTC."""

    def utc(text: str) -> dict[str, str]:
        t = datetime.fromisoformat(text).astimezone(UTC)
        return {"dateTime": t.strftime("%Y-%m-%dT%H:%M:%S.0000000"), "timeZone": "UTC"}

    return {
        "immutableId": "G" + e["ItemId"]["Id"],
        "subject": e["Subject"],
        "startTime": utc(e["Start"]),
        "endTime": utc(e["End"]),
        "isAllDayEvent": e["IsAllDayEvent"],
        "locations": [{"displayName": e["Location"]["DisplayName"]}],
        "reminderMinutesBeforeStart": 15,
    }


def screen_event(e: dict[str, Any]) -> dict[str, Any]:
    end_day = (date.fromisoformat(e["End"][:10]) - timedelta(days=1)).isoformat()
    return {
        "subject": e["Subject"],
        "start": e["Start"],
        "end": e["End"],
        "allDay": e["IsAllDayEvent"],
        "endDay": end_day,
        "location": e["Location"]["DisplayName"],
    }


def sample_events(today: date) -> list[dict[str, Any]]:
    """Two events this month (one all day) and one next month."""
    m = today.replace(day=1)
    n = (m + timedelta(days=32)).replace(day=1)
    return [
        owa_event("EV1", "Faculty council", f"{m:%Y-%m}-04T10:00:00-05:00",
                  f"{m:%Y-%m}-04T11:30:00-05:00", location="EV 2.260"),
        owa_event("EV2", "Spring break", f"{m:%Y-%m}-09T00:00:00-05:00",
                  f"{m:%Y-%m}-14T00:00:00-05:00", all_day=True),
        owa_event("EV3", "PhD defence", f"{n:%Y-%m}-08T13:00:00-05:00",
                  f"{n:%Y-%m}-08T16:00:00-05:00"),
    ]  # fmt: skip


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
                      "2026-12-01T08:00:00Z", "<p>Open late.</p>",
                      attachments=[
                          owa_attachment("ATT3a=", "hours-december.pdf", 48213,
                                         "application/pdf"),
                          owa_attachment("ATT3b=", "image001.png", 912, "image/png",
                                         inline=True, content_id="image001.png@01DB"),
                          owa_attachment("ATT3c=", "Forwarded note", 3100, None,
                                         kind="ItemAttachment"),
                          owa_attachment("ATT3d=", "Floor plan.docx", 0, None,
                                         kind="ReferenceAttachment"),
                      ])],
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
            rows=rows,
            pane=pane,
            mode=json.dumps(srv.mail_mode),
            open=json.dumps(open_id),
            item_action=json.dumps(srv.item_action),
        )
        self._send(200, body.encode(), "text/html; charset=utf-8", extra)

    def _calendar_page(self, path: str, cookie: str, new: bool) -> None:
        srv = self.server
        extra = {}
        if new:
            extra["Set-Cookie"] = f"fake_session={cookie}; Path=/; Max-Age=86400; SameSite=Lax"
        if srv.mail_mode == "signin":
            port = srv.server_address[1]
            extra["Location"] = f"http://localhost:{port}/login"
            self._send(302, b"", "text/html", extra)
            return
        srv.calendar_pages.append(path)
        rest = path[len("/calendar/view/month") :].strip("/").split("/")
        if len(rest) >= 2 and rest[0].isdigit() and rest[1].isdigit():
            year, month = int(rest[0]), int(rest[1])
        else:
            year, month = srv.today.year, srv.today.month
        nxt = (year + month // 12, month % 12 + 1)
        span = [f"{year:04d}-{month:02d}-01", f"{nxt[0]:04d}-{nxt[1]:02d}-01"]
        body = CALENDAR_PAGE.format(range=json.dumps(span), mode=json.dumps(srv.calendar_mode))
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
        if parts.path == "/outlookgatewayb2/graphql":
            span = request.get("variables", {})
            lo, hi = str(span.get("start", "")), str(span.get("end", "~"))
            events = [e for e in srv.events if lo <= str(e["Start"])[:10] < hi]
            if request.get("screen"):
                answer = {"screen": [screen_event(e) for e in events]}
            else:
                edges = [{"node": graphql_event(e)} for e in events]
                answer = {"data": {"calendarView": {"edges": edges}}}
            self._send(200, json.dumps(answer).encode(), "text/plain; charset=utf-8", {})
            return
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
        elif action == "GetCalendarView":
            body = request.get("Body", {})
            lo, hi = str(body.get("RangeStart", "")), str(body.get("RangeEnd", "~"))
            items = [e for e in srv.events if lo <= str(e["Start"])[:10] < hi]
            answer = {"Header": {}, "Body": {"Items": items}}
            self._send(200, json.dumps(answer).encode(), "application/json; charset=utf-8", {})
            return
        elif action == "GetItem":
            ids = request.get("Body", {}).get("ItemIds", [])
            found_items = [srv.find(str(i.get("Id", "")), items_only=True) for i in ids]
            if not ids or any(f is None for f in found_items):
                self._send(404, b"not found", "text/plain", {})
                return
            item = {
                "__type": "GetItemResponseMessage:#Exchange",
                "ResponseClass": "Success",
                "Items": [owa_item(c, i) for c, i in (f for f in found_items if f)],
            }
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
        if parts.path == "/ows/beta/calendarview":
            lo, hi = query.get("start", [""])[0], query.get("end", ["~"])[0]
            value = [rest_event(e) for e in self.server.events if lo <= str(e["Start"])[:10] < hi]
            body = json.dumps({"@odata.context": "fake", "value": value}).encode()
            self._send(200, body, "application/json; charset=utf-8", {})
            return
        if parts.path.startswith("/calendar/view/month"):
            self._calendar_page(parts.path, value, new)
            return
        if parts.path == "/calendar/deeplink/compose":
            subject = query.get("subject", [""])[0]
            body = COMPOSE_PAGE.format(subject=html.escape(subject)).encode()
            self._send(200, body, "text/html; charset=utf-8", {})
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
        # How an opened message loads: "GetConversationItems" (its conversation) or "GetItem"
        self.item_action = "GetConversationItems"
        self.list_item_ids = True  # False: like Outlook's list, no ItemIds (open by conversation)
        self.today = date.today()  # the month the calendar opens at (the collector's clock)
        self.events: list[dict[str, Any]] = sample_events(self.today)  # GetCalendarView items
        self.calendar_pages: list[str] = []
        # How the calendar page loads its events: "svc" (GetCalendarView), "rest", "graphql"
        # or "screen" (only its labels tell them).
        self.calendar_mode = "svc"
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
