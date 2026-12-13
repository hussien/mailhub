"""Read-only copies of mail from Outlook on the web: the desktop window's collector, against the
fake Outlook site (T-WEB-30 and up). The server side is stood in for by a poster that keeps what
was posted, checks every batch with ``parse_batch`` and answers ``need_items`` like the server."""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from PySide6.QtCore import Qt, QTimer

from mailhub.desktop.collect_plan import STATUS_EMPTY, STATUS_FALLBACK, STATUS_SIGN_IN
from mailhub.desktop.collector import HOOK_JS, CollectorTimings, WebCollector
from mailhub.domain.web_mail import (
    CONV_PREFIX,
    calendar_url,
    collect_base,
    folder_url,
    item_url,
    parse_batch,
    parse_time,
)
from tests.desktop.conftest import TOKEN, Desktop, pump, run_js, wait_until
from tests.desktop.fake_outlook import FakeConversation, FakeItem

pytestmark = pytest.mark.desktop

FAST = CollectorTimings(
    quiet=0.8,
    json_timeout=3.0,
    load_timeout=20.0,
    item_timeout=4.0,
    item_quiet=0.5,
    item_pause=0.1,
    poll=0.1,
    backfill_scrolls=5,
    min_interval=1.0,
)


class FakeMailhub:
    """The server's collect endpoints, enough for the window (answers on the Qt thread)."""

    def __init__(self) -> None:
        self.targets: list[dict[str, Any]] = []
        self.batches: list[tuple[int, dict[str, Any]]] = []
        self.statuses: list[tuple[int, dict[str, Any]]] = []
        self.calls: list[tuple[str, str]] = []
        self.rows: dict[str, dict[str, Any]] = {}
        self.fail_collected = False

    def __call__(
        self, method: str, path: str, body: dict[str, Any] | None, done: Callable[[Any], None]
    ) -> None:
        self.calls.append((method, path))
        result: Any = None
        if method == "GET" and path == "/api/v1/web-accounts/collect-targets":
            result = self.targets
        elif method == "POST" and path.endswith("/collected"):
            assert body is not None
            text = json.dumps(body)
            assert "folder_item_ids" not in text
            parse_batch(json.loads(text))  # raises when malformed
            aid = int(path.split("/")[4])
            self.batches.append((aid, body))
            result = None if self.fail_collected else self._store(body)
        elif method == "POST" and path.endswith("/collect-status"):
            assert body is not None
            self.statuses.append((int(path.split("/")[4]), body))
            result = {}
        QTimer.singleShot(0, lambda: done(result))

    def _store(self, body: dict[str, Any]) -> dict[str, Any]:
        for m in body["messages"]:
            if not m["remote_id"].startswith(CONV_PREFIX) and m.get("conversation_id"):
                self.rows.pop(CONV_PREFIX + m["conversation_id"], None)
            self.rows[m["remote_id"]] = m
        need = sorted(
            (
                m
                for m in self.rows.values()
                if m.get("open_id")
                and (m["remote_id"].startswith(CONV_PREFIX) or not m.get("body"))
            ),
            key=lambda m: parse_time(m["date"]),
            reverse=True,
        )
        return {
            "inserted": len(body["messages"]),
            "updated": 0,
            "deleted": 0,
            "need_items": [{"remote_id": m["remote_id"], "open_id": m["open_id"]} for m in need][
                :20
            ],
        }

    def messages(self, source: str | None = None) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for _, b in self.batches:
            if source is None or b["source"] == source:
                for m in b["messages"]:
                    out[m["remote_id"]] = m
        return out


def _start(desktop: Desktop, mailhub: FakeMailhub, **web: Any) -> tuple[int, WebCollector]:
    wid = desktop.add_web("Concordia", **web)
    w = desktop.state.web.get(wid)
    base = collect_base(w.url, allow_loopback_http=True)
    mailhub.targets = [{"id": wid, "base": base, "interval": 3600}]
    desktop.open_window(poster=mailhub, collector_timings=FAST)
    c = wait_until(lambda: desktop.win.collectors.get(wid), 10, "the collector")
    return wid, c


def _round_done(c: WebCollector, n: int = 1, timeout: float = 60) -> None:
    wait_until(lambda: c.rounds_done >= n and not c.running, timeout, f"collection round {n}")


def test_t_web_30_inbox_listing_collected_as_conversations(desktop: Desktop) -> None:
    mailhub = FakeMailhub()
    wid, c = _start(desktop, mailhub)
    _round_done(c)
    assert ("GET", "/api/v1/web-accounts/collect-targets") in mailhub.calls
    assert "FindConversation" in desktop.fake.owa_requests
    aid, first = mailhub.batches[0]
    assert aid == wid and first["folder"] == "inbox" and first["source"] == "json"
    convs = {m["remote_id"]: m for m in first["messages"]}
    assert set(convs) == {"conv:CONV1+a/=", "conv:CONV2", "conv:CONV3"}
    grant, seminar = convs["conv:CONV1+a/="], convs["conv:CONV2"]
    assert grant["subject"] == "Grant deadline" and grant["is_read"] is False
    assert grant["open_id"] == "ITEM1+x/=" and grant["from"]["name"] == "Alice"
    assert seminar["is_read"] is True and seminar["is_flagged"] is True
    assert seminar["open_id"] == "ITEM2c"  # the last of its inbox items
    assert parse_time(seminar["date"]) == parse_time("2026-12-09T16:00:00Z")
    # The whole first page was seen: the listing reaches down to its oldest conversation.
    assert parse_time(first["listing"]["oldest"]) == parse_time("2026-12-01T08:00:00Z")
    assert mailhub.statuses[0] == (wid, {"ok": True, "detail": ""})


def test_t_web_31_backfill_pages_and_listing_only_from_the_first_page(desktop: Desktop) -> None:
    desktop.fake.page_size = 2
    desktop.fake.conversations += [
        FakeConversation(
            f"OLD{n}",
            [FakeItem(f"OLDITEM{n}", f"Old {n}", "Dan", "dan@uni.example",
                      f"2026-11-{20 - n:02d}T10:00:00Z", "<p>old</p>")],
        )
        for n in range(3)
    ]  # fmt: skip
    mailhub = FakeMailhub()
    _, c = _start(desktop, mailhub)
    _round_done(c)
    assert desktop.fake.owa_requests.count("FindConversation") >= 3  # scrolled for older mail
    first = mailhub.batches[0][1]
    assert len(first["messages"]) == 6
    # Only the first page (offset 0: the two newest) bounds the listing.
    assert parse_time(first["listing"]["oldest"]) == parse_time("2026-12-09T16:00:00Z")
    assert all(b["listing"] is None for _, b in mailhub.batches[1:])


def test_t_web_32_messages_collected_with_their_text(desktop: Desktop) -> None:
    mailhub = FakeMailhub()
    _, c = _start(desktop, mailhub)
    _round_done(c)
    got = mailhub.messages("json")
    grant = got["ITEM1+x/="]
    assert grant["body"] == {"type": "html", "content": "<p>The <b>grant</b> is due Friday.</p>"}
    assert grant["conversation_id"] == "CONV1+a/=" and grant["is_read"] is False
    assert grant["internet_message_id"] == "<ITEM1+x/@uni.example>"
    assert grant["to"] == [{"name": "Researcher", "email": "concordia@uni.example"}]
    # The conversation's inbox messages, not the account's own reply (not in the inbox).
    assert "ITEM2a" in got and "ITEM2c" in got and "ITEM2b" not in got
    assert got["ITEM2c"]["body"]["content"] == "<p>Booked.</p>"
    assert "ITEM3" in got
    assert "GetConversationItems" in desktop.fake.owa_requests
    base = c.base
    assert c.navigations[0] == folder_url(base, "inbox")
    assert item_url(base, "inbox", "ITEM1+x/=") in c.navigations
    # Only the account's own mail and calendar pages.
    cal = calendar_url(base)
    assert all(u.startswith((base + "/inbox", cal)) for u in c.navigations)
    # Newest first.
    opened = [u for u in c.navigations if "/id/" in u]
    assert opened[0] == item_url(base, "inbox", "ITEM1+x/=")


def test_t_web_33_refresh_picks_up_new_mail(desktop: Desktop) -> None:
    mailhub = FakeMailhub()
    _, c = _start(desktop, mailhub)
    _round_done(c)
    desktop.fake.conversations.insert(
        0,
        FakeConversation(
            "CONVNEW",
            [FakeItem("ITEMNEW", "Paper accepted", "Erin", "erin@uni.example",
                      "2026-12-12T10:00:00Z", "<p>Congratulations!</p>", read=False)],
        ),
    )  # fmt: skip
    desktop.state.bus.publish("web.refresh", account_id=None)  # the refresh button
    wait_until(lambda: "ITEMNEW" in mailhub.messages(), 60, "the new message")
    new_conv = mailhub.messages()["conv:CONVNEW"]
    assert new_conv["subject"] == "Paper accepted" and new_conv["is_read"] is False
    assert mailhub.messages()["ITEMNEW"]["body"]["content"] == "<p>Congratulations!</p>"
    # Refreshes during a round queue exactly one more round.
    _round_done(c, 2)
    started = c.rounds_started
    c.refresh()  # starts a round now
    assert c.running
    c.refresh()
    c.refresh()
    _round_done(c, started + 2)
    pump(1.0)
    assert c.rounds_started == started + 2 and not c.running


def test_t_web_34_page_fallback_when_the_data_is_not_seen(desktop: Desktop) -> None:
    desktop.fake.mail_mode = "dom"
    mailhub = FakeMailhub()
    wid, c = _start(desktop, mailhub)
    _round_done(c)
    assert [r for r in desktop.fake.owa_requests if r != "GetCalendarView"] == []
    batch = mailhub.batches[0][1]
    assert batch["source"] == "page" and batch["listing"] is None
    rows = {m["remote_id"]: m for m in batch["messages"]}
    assert set(rows) == {"conv:CONV1+a/=", "conv:CONV2", "conv:CONV3"}
    assert rows["conv:CONV1+a/="]["is_read"] is False and rows["conv:CONV2"]["is_read"] is True
    assert "Grant deadline" in rows["conv:CONV1+a/="]["subject"]
    assert mailhub.statuses[-1] == (wid, {"ok": True, "detail": STATUS_FALLBACK})


def test_t_web_35_message_text_read_off_the_reading_pane(desktop: Desktop) -> None:
    desktop.fake.items_from_page = True  # the list comes as data, opened messages do not
    mailhub = FakeMailhub()
    _, c = _start(desktop, mailhub)
    _round_done(c)
    page = mailhub.messages("page")
    assert page["conv:CONV1+a/="]["body"]["type"] == "html"
    assert "<b>grant</b>" in page["conv:CONV1+a/="]["body"]["content"]
    assert page["conv:CONV1+a/="]["subject"] == "Grant deadline"  # the known row, with its text
    assert all(b["listing"] is None for _, b in mailhub.batches if b["source"] == "page")


def test_t_web_36_sign_in_page_reported(desktop: Desktop) -> None:
    desktop.fake.mail_mode = "signin"
    mailhub = FakeMailhub()
    wid, c = _start(desktop, mailhub)
    _round_done(c)
    assert mailhub.batches == []
    aid, status = mailhub.statuses[-1]
    assert aid == wid and status["ok"] is False
    assert status["detail"].startswith(STATUS_SIGN_IN)
    assert "(page: localhost/login; Outlook data seen: none)" in status["detail"]


def test_t_web_37_empty_list_reported(desktop: Desktop) -> None:
    desktop.fake.mail_mode = "dom"
    desktop.fake.conversations = []
    mailhub = FakeMailhub()
    wid, c = _start(desktop, mailhub)
    _round_done(c)
    assert mailhub.batches == []
    aid, status = mailhub.statuses[-1]
    assert aid == wid and status["ok"] is False
    assert (
        status["detail"].startswith(STATUS_EMPTY)
        and "page: 127.0.0.1/mail/inbox" in status["detail"]
    )


def test_t_web_38_collector_isolated_from_site_and_overlay(desktop: Desktop) -> None:
    source = HOOK_JS.read_text("utf-8")
    for word in ("cookie", "localStorage", "sessionStorage", "Authorization"):
        assert word.lower() not in source.lower()
    mailhub = FakeMailhub()
    wid, c = _start(desktop, mailhub)
    _round_done(c)
    # The site's own scripts in the collector page see no channel and none of mailhub's helpers.
    assert run_js(c.page, "typeof qt") == "undefined"
    assert run_js(c.page, "typeof QWebChannel") == "undefined"
    assert run_js(c.page, "typeof window.__mailhubCollectorRows") == "undefined"
    assert run_js(c.page, "Notification.permission") == "denied"
    # The collector's page shares the account's profile; it is never on screen.
    av = desktop.win.accounts[wid]
    assert c.page.profile() is av.profile
    assert c.view.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    assert not c.view.isHidden()
    # The page the user browses was never moved by the collector.
    assert av.page.url().toString() == desktop.fake.base_url + "/mail/"
    assert av.page.history().count() == 1
    av2 = desktop.click_web_account(wid)
    assert av2 is av and av.page.url().toString() == desktop.fake.base_url + "/mail/"
    assert desktop.win.current == wid and c.view.geometry() != av.view.geometry()


def test_t_web_39_removal_and_shutdown_stop_collecting(desktop: Desktop) -> None:
    mailhub = FakeMailhub()
    wid, c = _start(desktop, mailhub)
    wait_until(lambda: c.running and c.navigations, 20, "a round in progress")
    profile = desktop.settings.web_profiles_dir / str(wid)
    req = urllib.request.Request(  # noqa: S310
        f"{desktop.base_url}/api/v1/accounts/{wid}",
        method="DELETE",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    with urllib.request.urlopen(req) as r:  # noqa: S310
        assert r.status == 204
    wait_until(lambda: wid not in desktop.win.collectors, 10, "collector stopped")
    assert c.stopped and not c.running
    wait_until(lambda: not profile.exists(), 15, "profile deleted")
    n = len(mailhub.calls)
    pump(2.0)
    assert len(mailhub.calls) == n  # nothing more from the removed account


def test_t_web_39_collection_turned_off_and_window_closed(desktop: Desktop) -> None:
    mailhub = FakeMailhub()
    wid, c = _start(desktop, mailhub)
    _round_done(c)
    other = desktop.add_web("McGill")
    base = collect_base(desktop.state.web.get(other).url, allow_loopback_http=True)
    mailhub.targets = [{"id": other, "base": base, "interval": 3600}]
    desktop.state.bus.publish("web.accounts")
    wait_until(lambda: other in desktop.win.collectors, 10, "second collector")
    assert wid not in desktop.win.collectors and c.stopped
    second = desktop.win.collectors[other]
    wait_until(lambda: second.running and second.navigations, 20, "a round in progress")
    desktop.close_window()  # mid-round: pages, then profiles, go without errors
    assert second.stopped


def test_t_web_40_outlook_moved_to_another_host(desktop: Desktop) -> None:
    """outlook.office.com sends work and school accounts on to outlook.cloud.microsoft: the
    collector follows (here localhost -> 127.0.0.1 stands in for the two hosts)."""
    desktop.fake.mail_mode = "moved"
    mailhub = FakeMailhub()
    url = desktop.fake.base_url.replace("127.0.0.1", "localhost") + "/mail/"
    wid = desktop.state.web.add(
        name="Concordia", email="concordia@uni.example", preset="custom", url=url
    ).id
    base = collect_base(url, allow_loopback_http=True)
    mailhub.targets = [{"id": wid, "base": base, "interval": 3600}]
    timings = replace(FAST, extra_hosts=("127.0.0.1",))
    desktop.open_window(poster=mailhub, collector_timings=timings)
    c = wait_until(lambda: desktop.win.collectors.get(wid), 10, "the collector")
    _round_done(c)
    assert mailhub.statuses[0] == (wid, {"ok": True, "detail": ""})
    assert "conv:CONV2" in mailhub.messages("json")
    assert c.base.startswith("http://127.0.0.1:")  # goes to the new host directly from now on
    assert mailhub.messages("json")["ITEM1+x/="]["body"]["type"] == "html"
