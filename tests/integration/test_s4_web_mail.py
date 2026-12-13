"""Read-only copies of Outlook on the web mail in the unified inbox, server side (T-WEB-4x).

The desktop window posts what the signed-in Outlook page loads (``/collected``); these tests
post batches like it does and check storage, the unified list, search, tags, the read-only
rules, deletions seen in Outlook, collection status, refresh and the on/off switch.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from mailhub.domain.errors import ValidationError
from mailhub.domain.web_mail import collect_base, item_url, parse_batch
from mailhub.events import Event
from mailhub.services.mail_actions import ReadOnlyCopy
from mailhub.storage.models import Message, MessageBody
from tests.conftest import TOKEN
from tests.fixtures.factories import AccountFactory, FolderFactory, MessageFactory, bind

pytestmark = pytest.mark.integration


def _web(browser: TestClient, app: Any, email: str = "me@concordia.ca") -> int:
    data = {"web_preset": "m365", "web_email": email, "web_name": "Concordia"}
    assert browser.post("/ui/accounts/web/add", data=data).status_code == 200
    return next(w.id for w in app.state.mh.web.list() if w.email == email)


def _mail_account(app: Any) -> int:
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        a = AccountFactory(display_name="Gmail")
        MessageFactory(folder=FolderFactory(account=a), subject="gmail note")
        return int(a.id)


def _api(app: Any) -> TestClient:
    """The desktop window's client: the session token as a bearer token, no cookies."""
    c = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50124))
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    return c


def conv(cid: str, subject: str, when: str, *, unread: bool = True, **kw: Any) -> dict[str, Any]:
    return {
        "remote_id": f"conv:{cid}",
        "conversation_id": cid,
        "open_id": f"item-{cid}",
        "subject": subject,
        "from": {"name": "Alice Prof", "email": "alice@concordia.ca"},
        "date": when,
        "preview": f"preview of {subject}",
        "is_read": not unread,
        **kw,
    }


def item(iid: str, cid: str, subject: str, when: str, body: str, **kw: Any) -> dict[str, Any]:
    return {
        "remote_id": iid,
        "conversation_id": cid,
        "open_id": iid,
        "internet_message_id": f"<{iid}@concordia.ca>",
        "subject": subject,
        "from": {"name": "Alice Prof", "email": "alice@concordia.ca"},
        "to": [{"name": "Me", "email": "me@concordia.ca"}],
        "date": when,
        "preview": "",
        "is_read": False,
        "body": {"type": "html", "content": body},
        **kw,
    }


def post(api: TestClient, wid: int, messages: list[dict[str, Any]], **batch: Any) -> Any:
    r = api.post(
        f"/api/v1/web-accounts/{wid}/collected",
        json={"folder": "inbox", "source": "json", "messages": messages, **batch},
    )
    assert r.status_code == 200, r.text
    return r.json()


def rows(app: Any, wid: int) -> list[Message]:
    with app.state.mh.sessions() as s:
        out = list(
            s.scalars(select(Message).where(Message.account_id == wid).order_by(Message.date))
        )
        s.expunge_all()
        return out


# -- the batch format --


def test_t_web_40_batch_validation() -> None:
    ok = parse_batch(
        {
            "folder": "inbox",
            "messages": [
                conv("c1", "Hi", "2026-01-01T08:00:00"),
                conv("c1", "Hi 2", "2026-01-01T08:00:00Z"),
            ],
            "listing": {"oldest": "2025-12-01T00:00:00+01:00"},
        }
    )
    assert [m.subject for m in ok.messages] == ["Hi 2"]  # a repeated id: the last wins
    assert ok.messages[0].date.tzinfo is not None and ok.listing_oldest is not None
    assert ok.messages[0].message_id_header.startswith("<owa.")
    for bad in (
        [],
        {"folder": "drafts", "messages": []},
        {"folder": "inbox", "source": "x"},
        {"folder": "inbox", "messages": [{"subject": "no id", "date": "2026-01-01T00:00:00Z"}]},
        {"folder": "inbox", "messages": [{"remote_id": "a", "date": "yesterday"}]},
        {"folder": "inbox", "messages": [{"remote_id": "a\n", "date": "2026-01-01T00:00:00Z"}]},
        {
            "folder": "inbox",
            "messages": [conv(str(i), "x", "2026-01-01T00:00:00Z") for i in range(201)],
        },
    ):
        with pytest.raises(ValidationError):
            parse_batch(bad)
    # Header injection in addresses is dropped, not stored.
    m = parse_batch(
        {
            "folder": "inbox",
            "messages": [
                {
                    "remote_id": "x",
                    "date": "2026-01-01T00:00:00Z",
                    "from": {"name": "Eve\r\nBcc: x", "email": "eve@x.org>\r\nBcc: y@z"},
                }
            ],
        }
    ).messages[0]
    assert "\n" not in m.sender.header() and m.sender.email == ""
    assert collect_base("https://outlook.office.com/mail/") == "https://outlook.office.com/mail"
    assert collect_base("https://webmail.example.org/") is None
    assert collect_base("http://127.0.0.1:9/mail/") is None
    assert collect_base("http://127.0.0.1:9/mail/", allow_loopback_http=True) == (
        "http://127.0.0.1:9/mail"
    )
    assert item_url("https://o/mail", "inbox", "AA/b+c=") == "https://o/mail/inbox/id/AA%2Fb%2Bc%3D"


def test_t_web_40_api_rejects_bad_batches_and_other_accounts(app: Any, browser: TestClient) -> None:
    wid = _web(browser, app)
    mail = _mail_account(app)
    api = _api(app)
    r = api.post(f"/api/v1/web-accounts/{wid}/collected", json={"folder": "spam"})
    assert r.status_code == 400
    r = api.post(f"/api/v1/web-accounts/{mail}/collected", json={"folder": "inbox"})
    assert r.status_code == 404
    # Without the token nothing gets in.
    anon = TestClient(app, base_url="http://127.0.0.1:8765")
    r = anon.post(f"/api/v1/web-accounts/{wid}/collected", json={"folder": "inbox"})
    assert r.status_code in (401, 403)


# -- copies in the unified inbox --


def test_t_web_41_conversations_show_as_grey_read_only_rows(app: Any, browser: TestClient) -> None:
    mail = _mail_account(app)
    wid = _web(browser, app)
    got = post(
        _api(app),
        wid,
        [
            conv("c1", "Grant deadline", "2026-01-01T08:00:00Z"),
            conv("c2", "Seminar <b>room</b>", "2026-01-01T07:00:00Z", unread=False),
        ],
        listing={"oldest": "2026-01-01T07:00:00Z"},
    )
    assert got["inserted"] == 2 and got["deleted"] == 0
    assert [n["open_id"] for n in got["need_items"]] == ["item-c1", "item-c2"]  # newest first
    html = browser.get("/ui/inbox/list").text
    assert "Grant deadline" in html and "gmail note" in html
    assert "Seminar &lt;b&gt;room&lt;/b&gt;" in html and "<b>room" not in html
    row_re = r'<div role="row" class="msg-row[^"]*"[^>]*data-account-id="{}"'
    row = re.search(row_re.format(wid), html)
    assert row is not None and "read-only" in row.group(0)
    mail_row = re.search(row_re.format(mail), html)
    assert mail_row is not None and "read-only" not in mail_row.group(0)
    assert 'aria-label="Read-only copy from Outlook on the web"' in html
    # Grey in every theme: a mix of the theme's own colours, not a fixed grey.
    css = browser.get("/static/css/inbox.css").text
    assert re.search(
        r"\.msg-row\.read-only \{[^}]*color-mix\(in srgb, var\(--fg\) \d+%, var\(--bg\)\)", css
    )
    # Unread state is Outlook's.
    by_subject = {m.subject: m for m in rows(app, wid)}
    assert not by_subject["Grant deadline"].is_read and by_subject["Seminar <b>room</b>"].is_read
    # The account and its Inbox are in the sidebar folders; selecting it shows only its copies.
    assert "Concordia" in browser.get("/ui/inbox/folders").text
    r = browser.post("/ui/accounts/scope", data={"account_id": [str(wid)]})
    assert r.status_code == 200
    html = browser.get("/ui/inbox/list").text
    assert "Grant deadline" in html and "gmail note" not in html


def test_t_web_42_items_replace_the_conversation_row_and_are_searchable(
    app: Any, browser: TestClient
) -> None:
    wid = _web(browser, app)
    api = _api(app)
    post(api, wid, [conv("c1", "Grant deadline", "2026-01-01T08:00:00Z")])
    placeholder = rows(app, wid)[0]
    tag = browser.post("/api/v1/tags", json={"name": "Grants"}).json()
    r = browser.post(
        "/api/v1/messages/bulk",
        json={"ids": [placeholder.id], "action": "tag", "tag_id": tag["id"]},
    )
    assert r.status_code == 200, r.text
    got = post(
        api,
        wid,
        [
            item(
                "i1",
                "c1",
                "Grant deadline",
                "2026-01-01T07:30:00Z",
                "<p>First <b>pineapple</b></p>",
            ),
            item("i2", "c1", "RE: Grant deadline", "2026-01-01T08:00:00Z", "<p>Second</p>"),
        ],
    )
    assert got["inserted"] == 2 and got["deleted"] == 1 and got["need_items"] == []
    msgs = rows(app, wid)
    assert [m.remote_id for m in msgs] == ["i1", "i2"]
    assert all(m.body_fetched and m.thread_key == "owa:c1" for m in msgs)
    assert msgs[0].message_id_header == "<i1@concordia.ca>"
    assert msgs[0].to_addrs == '"Me" <me@concordia.ca>'
    # The tag moved from the conversation row to its message.
    chips = browser.get("/ui/inbox/list").text
    assert chips.count("Grants") >= 1
    # Search finds the body text.
    found = browser.get("/api/v1/search", params={"q": "pineapple", "accounts": "all"}).json()
    assert [i["id"] for i in found["items"]] == [msgs[0].id]
    # The reader shows the body through the sanitizer frame, with the read-only note.
    html = browser.get(f"/ui/reader/{msgs[0].id}").text
    assert "Read-only copy from Outlook on the web" in html
    assert "/ui/compose/" not in html and "/unflag" not in html and "/archive" not in html
    assert f'href="/ui/web/{wid}?open={msgs[0].id}"' in html
    frame = browser.get(f"/ui/reader/{msgs[0].id}/frame").text
    assert "pineapple" in frame
    # Opening it does not mark it read: Outlook's read state stays.
    assert not rows(app, wid)[0].is_read
    # A later collection updates the read state.
    post(
        api,
        wid,
        [item("i1", "c1", "Grant deadline", "2026-01-01T07:30:00Z", "<p>x</p>", is_read=True)],
    )
    assert rows(app, wid)[0].is_read


def test_t_web_43_read_only_actions_refused_tags_allowed(app: Any, browser: TestClient) -> None:
    mail = _mail_account(app)
    wid = _web(browser, app)
    post(_api(app), wid, [item("i1", "c1", "Hello", "2026-01-01T08:00:00Z", "<p>x</p>")])
    mid = rows(app, wid)[0].id
    with app.state.mh.sessions() as s:
        mail_mid = s.scalar(select(Message.id).where(Message.account_id == mail))
    for action in ("flag", "mark_read", "archive", "delete"):
        r = browser.post("/api/v1/messages/bulk", json={"ids": [mid, mail_mid], "action": action})
        assert r.status_code == 200, r.text
        out = r.json()
        errors = {e["account_id"]: e["error"] for e in out["accounts"]}
        assert "read-only copy" in errors[wid]
        assert mid not in out["applied"]
    with pytest.raises(ReadOnlyCopy):
        app.state.mh.actions.set_state([mid], "flag")
    r = browser.patch(f"/api/v1/messages/{mid}", json={"flagged": True})
    assert r.status_code == 400 and "Outlook" in r.json()["message"]
    m = rows(app, wid)[0]
    assert not m.is_flagged and not m.is_read
    # No compose from a web account.
    assert browser.get(f"/ui/compose/{mid}?mode=reply").status_code in (400, 404)


def test_t_web_44_listing_removes_what_outlook_no_longer_has(app: Any, browser: TestClient) -> None:
    wid = _web(browser, app)
    api = _api(app)
    post(
        api,
        wid,
        [
            conv("new", "Newest", "2026-01-03T08:00:00Z"),
            conv("mid", "Middle", "2026-01-02T08:00:00Z"),
            conv("old", "Oldest", "2025-12-01T08:00:00Z"),
        ],
    )
    # Outlook's first page now ends at Jan 2 and lacks "Middle": deleted or moved there.
    got = post(
        api,
        wid,
        [conv("new", "Newest", "2026-01-03T08:00:00Z")],
        listing={"oldest": "2026-01-02T00:00:00Z"},
    )
    assert got["deleted"] == 1
    assert [m.subject for m in rows(app, wid)] == ["Oldest", "Newest"]  # older: not judged
    # A batch without a listing never deletes.
    assert post(api, wid, [])["deleted"] == 0


def test_t_web_45_status_targets_and_health(app: Any, browser: TestClient, clock: Any) -> None:
    wid = _web(browser, app)
    _web(browser, app, "x@mcgill.ca")
    data = {"web_preset": "custom", "web_url": "https://webmail.example.org/", "web_email": "a@b.c"}
    browser.post("/ui/accounts/web/add", data=data)
    api = _api(app)
    targets = api.get("/api/v1/web-accounts/collect-targets").json()
    assert [t["base"] for t in targets] == ["https://outlook.office.com/mail"] * 2
    assert targets[0]["id"] == wid and targets[0]["interval"] >= 60
    assert (
        api.post(
            f"/api/v1/web-accounts/{wid}/collect-status",
            json={
                "ok": False,
                "detail": "Sign in to Outlook in mailhub's window to collect its mail",
            },
        ).status_code
        == 204
    )
    picker = browser.get("/ui/accounts/picker").text
    assert "Sign in to Outlook in mailhub&#39;s window" in picker
    card = browser.get("/ui/accounts").text
    assert "Collecting its mail: Sign in to Outlook" in card
    api.post(f"/api/v1/web-accounts/{wid}/collect-status", json={"ok": True, "detail": ""})
    h = app.state.mh.web_mail.health(wid)
    assert h.problem is None and h.last_ok == clock.now()
    app.state.mh.accounts.desktop_attached = True
    clock.advance(timedelta(hours=1))
    assert "not been collected" in (app.state.mh.web_mail.health(wid).problem or "")


def test_t_web_46_refresh_button_asks_the_window(app: Any, browser: TestClient) -> None:
    wid = _web(browser, app)
    events: list[Event] = []
    app.state.mh.bus.subscribe(events.append)
    html = browser.get("/ui/inbox/list").text
    assert 'hx-post="/ui/inbox/refresh"' in html
    r = browser.post("/ui/inbox/refresh")
    assert r.status_code == 200 and "only while" in r.text and "--window" in r.text
    assert [e.data for e in events if e.kind == "web.refresh"] == [{"account_id": wid}]
    app.state.mh.accounts.desktop_attached = True
    r = browser.post("/ui/inbox/refresh")
    assert "Checking for new mail" in r.text and "only while" not in r.text
    r = _api(app).post("/api/v1/web-accounts/refresh", json={})
    assert r.json() == {"window_open": True}
    assert events[-1].kind == "web.refresh" and events[-1].data == {"account_id": None}


def test_t_web_47_switch_off_removes_copies_and_scope(app: Any, browser: TestClient) -> None:
    mail = _mail_account(app)
    wid = _web(browser, app)
    post(_api(app), wid, [conv("c1", "Grant deadline", "2026-01-01T08:00:00Z")])
    card = browser.get("/ui/accounts").text
    assert f'hx-post="/ui/accounts/{wid}/collect"' in card
    r = browser.post(f"/ui/accounts/{wid}/collect", data={"collect": "0"})
    assert r.status_code == 200 and "copies were removed" in r.text
    assert rows(app, wid) == []
    picker = browser.get("/ui/accounts/picker").text
    assert re.findall(r'name="account_id" value="(\d+)"', picker) == [str(mail)]
    assert app.state.mh.web_mail.targets() == []
    # Batches posted while it is off are ignored.
    assert post(_api(app), wid, [conv("c1", "x", "2026-01-01T08:00:00Z")])["inserted"] == 0
    r = browser.post(f"/ui/accounts/{wid}/collect", data={"collect": "1"})
    assert "will be copied" in r.text and [t.id for t in app.state.mh.web_mail.targets()] == [wid]


def test_t_web_48_open_in_outlook_at_the_message(app: Any, browser: TestClient) -> None:
    wid = _web(browser, app)
    post(_api(app), wid, [conv("c1", "Grant", "2026-01-01T08:00:00Z", open_id="AA/b+c=")])
    mid = rows(app, wid)[0].id
    html = browser.get(f"/ui/web/{wid}?open={mid}").text
    url = "https://outlook.office.com/mail/inbox/id/AA%2Fb%2Bc%3D"
    assert f'data-web-open-url="{url}"' in html and f'href="{url}"' in html
    # Another account's message gives no address.
    assert "data-web-open-url" not in browser.get(f"/ui/web/{wid}?open=999").text
    # The reader without a collected body says how to get it.
    view = browser.get(f"/ui/reader/{mid}").text
    assert "uv run mailhub --window" in view
    with app.state.mh.sessions() as s:
        assert s.get(MessageBody, mid) is None


def test_t_web_49_opening_a_copy_fetches_its_text(app: Any, browser: TestClient) -> None:
    """The reader asks the desktop window for a copy's text, shows a loading state, gives
    the reason when Outlook would not show it, and follows the conversation row's
    replacement once the message arrives."""
    wid = _web(browser, app)
    api = _api(app)
    # Outlook's list gave no item id: the conversation id opens the message.
    post(api, wid, [conv("c1", "Grant", "2026-01-01T08:00:00Z", open_id=None)])
    copy = rows(app, wid)[0]
    assert copy.web_open_id == "c1"
    events: list[Event] = []
    app.state.mh.bus.subscribe(events.append)

    # No desktop window: say how to start it, ask nothing.
    view = browser.get(f"/ui/reader/{copy.id}").text
    assert "uv run mailhub --window" in view
    assert not [e for e in events if e.kind == "web.fetch"]

    app.state.mh.accounts.desktop_attached = True
    view = browser.get(f"/ui/reader/{copy.id}").text
    assert "data-web-fetching" in view and f"/ui/reader/{copy.id}?wait=1" in view
    assert "data-web-locked" in view  # the big lock while the text is with Outlook
    fetches = [e.data for e in events if e.kind == "web.fetch"]
    assert len(fetches) == 1
    assert fetches[0]["open_id"] == "c1" and fetches[0]["remote_id"] == "conv:c1"
    assert fetches[0]["record"]["conversation_id"] == "c1"
    # Polling does not ask again; after 30 polls the reader offers to try again.
    browser.get(f"/ui/reader/{copy.id}?wait=1")
    assert len([e for e in events if e.kind == "web.fetch"]) == 1
    slow = browser.get(f"/ui/reader/{copy.id}?wait=30").text
    assert "data-web-fetching" not in slow and "?retry=1" in slow

    # The window could not get it: the reader says why, and Try again asks once more.
    r = api.post(
        f"/api/v1/web-accounts/{wid}/item-failed",
        json={"remote_id": "conv:c1", "detail": "Outlook showed no message  (page: x)"},
    )
    assert r.status_code == 204
    view = browser.get(f"/ui/reader/{copy.id}?wait=2").text
    assert "Outlook showed no message (page: x)" in view and "?retry=1" in view
    browser.get(f"/ui/reader/{copy.id}?retry=1")
    assert len([e for e in events if e.kind == "web.fetch"]) == 2
    # Another account's message is refused.
    r = api.post(
        "/api/v1/web-accounts/999/item-failed", json={"remote_id": "conv:c1", "detail": "x"}
    )
    assert r.status_code == 404

    # The message arrives: the conversation row is replaced, and the reader still polling
    # the old row shows the message's text.
    post(api, wid, [item("i1", "c1", "Grant", "2026-01-01T08:00:00Z", "<p>Full text</p>")])
    (msg,) = rows(app, wid)
    assert msg.remote_id == "i1" and msg.body_fetched
    assert app.state.mh.web_mail.replacement(copy.id) == msg.id
    view = browser.get(f"/ui/reader/{copy.id}?wait=3").text
    assert "data-web-fetching" not in view and "reader-frame" in view
    assert "data-web-locked" not in view
    assert any(e.kind == "web.body" for e in events)
    # Still read-only: Outlook's read state is kept.
    assert not rows(app, wid)[0].is_read
