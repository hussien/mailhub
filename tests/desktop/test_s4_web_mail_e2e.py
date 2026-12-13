"""Read-only Outlook copies end to end: the desktop window's collector, the real mailhub server
and the fake Outlook site, with no stand-ins (T-WEB-50 and up)."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from mailhub.domain.web_mail import collect_base, item_url
from mailhub.storage.models import Message
from tests.desktop.conftest import Desktop, run_js, wait_until
from tests.desktop.fake_outlook import FakeConversation, FakeItem
from tests.desktop.test_s4_web_collect import FAST, _round_done

pytestmark = pytest.mark.desktop


def _rows(desktop: Desktop, wid: int) -> dict[str, Message]:
    with desktop.state.sessions() as s:
        out = {m.remote_id: m for m in s.scalars(select(Message).where(Message.account_id == wid))}
        s.expunge_all()
        return out


def test_t_web_50_collect_refresh_and_open_in_outlook(desktop: Desktop) -> None:
    wid = desktop.add_web("Concordia")
    desktop.open_window(collector_timings=FAST)
    c = wait_until(lambda: desktop.win.collectors.get(wid), 20, "the collector")
    _round_done(c)
    rows = wait_until(
        lambda: (r := _rows(desktop, wid)) and all(m.body_fetched for m in r.values()) and r,
        60,
        "collected messages with their text",
    )
    assert "ITEM1+x/=" in rows and not any(k.startswith("conv:") for k in rows)
    grant = rows["ITEM1+x/="]
    assert grant.subject == "Grant deadline" and not grant.is_read
    # The unified inbox shows it as a grey read-only row.
    desktop.go("/")
    html = run_js(desktop.win.page, "document.getElementById('message-list').outerHTML")
    assert "Grant deadline" in html and "read-only" in html
    bg: Any = run_js(
        desktop.win.page,
        "getComputedStyle(document.querySelector('.msg-row.read-only')).backgroundColor",
    )
    plain = run_js(desktop.win.page, "getComputedStyle(document.body).backgroundColor")
    assert bg != plain  # grey, not the page background

    # A new message in Outlook arrives with the Refresh button.
    desktop.fake.conversations.insert(
        0,
        FakeConversation(
            "CONVNEW",
            [FakeItem("ITEMNEW", "Reviewer comments", "Eve", "eve@uni.example",
                      "2026-12-12T09:00:00Z", "<p>See attached comments.</p>", read=False)],
        ),
    )  # fmt: skip
    done = c.rounds_done
    run_js(desktop.win.page, "document.querySelector('button.refresh').click()")
    _round_done(c, done + 1)
    wait_until(lambda: "ITEMNEW" in _rows(desktop, wid), 30, "the new message after refresh")

    # "Reply or forward in Outlook" opens the overlay at that message.
    desktop.go(f"/ui/web/{wid}?open={grant.id}")
    av = wait_until(lambda: desktop.win.accounts.get(wid), 20, "the overlay")
    base = collect_base(desktop.state.web.get(wid).url, allow_loopback_http=True)
    assert base is not None
    want = item_url(base, "inbox", "ITEM1+x/=")
    wait_until(lambda: av.page.url().toString() == want, 20, "the overlay at the message")
    assert c.view.page() is not av.page  # the collector never used the visible page
