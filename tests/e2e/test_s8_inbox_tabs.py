"""Inbox tabs in the browser: T-TAB-11. Mail synced from GreenMail lands in the right tabs; a
click turns a tab on, a second tab adds its messages, All shows everything again, and a search
typed in the top bar keeps the tabs."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import TOKEN, LiveApp
from tests.e2e.test_s2_inbox import _add_account, _wait_for_messages
from tests.greenmail import GreenMail

pytestmark = pytest.mark.e2e


def _raw(subject: str, sender: str, to: str, when: datetime, **headers: str) -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = sender, to, subject
    m["Date"] = format_datetime(when)
    m["Message-ID"] = f"<{abs(hash((subject, to)))}@e2e.test>"
    m.set_content(f"{subject} text")
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    return m.as_bytes()


def _subjects(page: Any) -> list[str]:
    return [
        t.strip() for t in page.locator("#message-list .msg-row .subject-text").all_inner_texts()
    ]


def _seed(live_app: LiveApp, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    now = datetime.now(UTC).replace(microsecond=0)
    mails = [
        _raw("Direct question", "Ann <ann@example.com>", box.email, now - timedelta(hours=1)),
        _raw(
            "Spring sale",
            "Shop <newsletter@brand.com>",
            "customers@brand.com",
            now - timedelta(hours=2),
            List_Unsubscribe="<https://brand.com/u>",
            List_Unsubscribe_Post="List-Unsubscribe=One-Click",
        ),
        _raw(
            "Lab meeting",
            "Bob <bob@uni.edu>",
            "lab@lists.uni.edu",
            now - timedelta(hours=3),
            Content_Class="urn:content-classes:calendarmessage",
        ),
        _raw("Seminar news", "Dept <dept@uni.edu>", "lab@lists.uni.edu", now - timedelta(hours=4)),
    ]
    for raw in mails:
        greenmail.append(box, raw)
    _add_account(live_app, box, "Work", "#2563eb")
    _wait_for_messages(live_app, 4)


def test_t_tab_11_tabs_in_the_browser(page: Any, live_app: LiveApp, greenmail: GreenMail) -> None:
    _seed(live_app, greenmail)
    page.goto(f"{live_app.base_url}/")
    page.wait_for_selector("#message-list .msg-row")
    page.wait_for_function("document.querySelectorAll('#message-list .msg-row').length >= 4")

    tabs = page.locator("#message-list .inbox-tabs")
    assert tabs.locator(".inbox-tab").all_inner_texts()[0].strip() == "All"
    assert tabs.locator('[data-tab="all"]').get_attribute("aria-pressed") == "true"

    tabs.locator('[data-tab="ads"]').click()
    page.wait_for_selector('#message-list [data-tab="ads"][aria-pressed="true"]')
    assert _subjects(page) == ["Spring sale"]

    tabs = page.locator("#message-list .inbox-tabs")  # the list was swapped
    tabs.locator('[data-tab="meetings"]').click()
    page.wait_for_selector('#message-list [data-tab="meetings"][aria-pressed="true"]')
    assert _subjects(page) == ["Spring sale", "Lab meeting"]
    assert page.locator('#message-list [data-tab="ads"]').get_attribute("aria-pressed") == "true"

    page.locator('#message-list [data-tab="ads"]').click()  # off again
    page.wait_for_selector('#message-list [data-tab="ads"][aria-pressed="false"]')
    assert _subjects(page) == ["Lab meeting"]

    page.locator('#message-list [data-tab="to_me"]').click()
    page.wait_for_selector('#message-list [data-tab="to_me"][aria-pressed="true"]')
    assert _subjects(page) == ["Direct question", "Lab meeting"]

    # a search typed in the top bar keeps the tabs that are on
    page.fill(".topbar-search input[name=q]", "text")
    page.press(".topbar-search input[name=q]", "Enter")
    page.wait_for_url("**/ui/search?*")
    assert "tabs=to_me%2Cmeetings" in page.url
    assert page.locator('input[name="tabs"][value="meetings"]').is_checked()
    page.wait_for_selector("#search-results .msg-row")
    hits = page.locator("#search-results .msg-row .subject-text").all_inner_texts()
    assert sorted(h.strip() for h in hits) == ["Direct question", "Lab meeting"]

    page.goto(f"{live_app.base_url}/")
    page.wait_for_selector("#message-list .inbox-tabs")
    page.locator('#message-list [data-tab="all"]').click()
    page.wait_for_function("document.querySelectorAll('#message-list .msg-row').length >= 4")
    assert page.locator('#message-list [data-tab="all"]').get_attribute("aria-pressed") == "true"


SCREENS = os.environ.get("MAILHUB_SCREENSHOTS_DIR")


@pytest.mark.skipif(not SCREENS, reason="set MAILHUB_SCREENSHOTS_DIR to save the screenshots")
def test_t_tab_11_screenshot(browser: Any, live_app: LiveApp, greenmail: GreenMail) -> None:
    _seed(live_app, greenmail)
    out = Path(SCREENS or ".")
    out.mkdir(parents=True, exist_ok=True)
    context = browser.new_context(device_scale_factor=2, viewport={"width": 1280, "height": 720})
    page = context.new_page()
    page.goto(f"{live_app.base_url}/auth/launch?token={TOKEN}")
    page.wait_for_function("document.querySelectorAll('#message-list .msg-row').length >= 4")
    page.locator('#message-list [data-tab="ads"]').click()
    page.wait_for_selector('#message-list [data-tab="ads"][aria-pressed="true"]')
    page.locator('#message-list [data-tab="meetings"]').click()
    page.wait_for_selector('#message-list [data-tab="meetings"][aria-pressed="true"]')
    page.screenshot(path=str(out / "inbox-tabs.png"))
    context.close()
