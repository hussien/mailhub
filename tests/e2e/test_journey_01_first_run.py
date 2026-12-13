"""E2E journey 1: first run and two accounts.

A fresh install shows a welcome prompt; the user adds two IMAP accounts through the form, sees
both inboxes in one list with each account's colour, narrows the list to one account, opens a
message and replies. The reply goes out from the account the mail arrived on.
"""

from __future__ import annotations

import email
import email.policy
import time
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from tests.e2e.conftest import put_sending
from tests.e2e.test_s2_accounts import Apps, _api, apps, open_page  # noqa: F401
from tests.greenmail import GreenMail, Mailbox

pytestmark = pytest.mark.e2e


def _mail(frm: str, to: str, subject: str) -> bytes:
    return (
        f"From: {frm}\r\nTo: {to}\r\nSubject: {subject}\r\n"
        f"Message-ID: <{uuid.uuid4().hex}@remote.test>\r\n"
        "Date: Mon, 2 Mar 2026 09:00:00 +0000\r\n\r\nHello there\r\n"
    ).encode()


def _add_through_form(page: Any, box: Mailbox, name: str) -> None:
    page.select_option("#add-account select[name=preset]", "custom")
    for field, value in {
        "email": box.email,
        "username": box.login,
        "password": box.password,
        "imap_host": "127.0.0.1",
        "imap_port": "3143",
        "smtp_host": "127.0.0.1",
        "smtp_port": "3025",
        "display_name": name,
    }.items():
        page.fill(f"#add-account input[name={field}]", value)
    page.select_option("#add-account select[name=imap_security]", "none")
    page.select_option("#add-account select[name=smtp_security]", "none")
    page.click("#add-account button[type=submit]")
    page.get_by_text(f"Added {box.email}").wait_for()


def _wait_for(cond: Callable[[], bool], timeout: float = 30.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def _subjects(page: Any) -> set[str]:
    return set(
        page.eval_on_selector_all(".msg-row .subject-text", "els => els.map(e => e.textContent)")
    )


def test_journey_01_first_run_two_accounts_filter_and_reply(  # type: ignore[no-untyped-def]
    apps: Apps,  # noqa: F811
    open_page,  # noqa: F811
    greenmail: GreenMail,
) -> None:
    home, work = greenmail.new_mailbox(), greenmail.new_mailbox()
    greenmail.deliver(home.email, _mail("Friend <friend@remote.test>", home.email, "Dinner?"))
    # Work mail comes from the home address, so the reply lands somewhere we can read.
    greenmail.deliver(work.email, _mail(home.email, work.email, "Budget draft"), sender=home.email)

    live = apps.start()
    # A short undo window: the reply waits 5 s, then the worker wakes by itself and sends it.
    put_sending(live, undo_seconds=5)
    page = open_page(live, "/")

    # 1. First run: a welcome prompt leads to the add-account form.
    page.get_by_text("Welcome to mailhub.").wait_for()
    page.click("a:has-text('Add an account')")
    page.wait_for_url("**/ui/accounts**")
    page.wait_for_function("() => window.htmx !== undefined && window.Alpine !== undefined")

    # 2. Two accounts through the form.
    _add_through_form(page, home, "Home")
    _add_through_form(page, work, "Work")
    accounts = {a["display_name"]: a for a in _api(page, live, "GET", "/api/v1/accounts")}
    assert set(accounts) == {"Home", "Work"}
    home_id, work_id = accounts["Home"]["id"], accounts["Work"]["id"]
    assert accounts["Home"]["color"] != accounts["Work"]["color"]

    # 3. One unified inbox with both accounts' mail, each row marked with its account.
    page.goto(live.base_url + "/")

    def both_listed() -> bool:
        if {"Dinner?", "Budget draft"} <= _subjects(page):
            return True
        page.reload()
        return False

    _wait_for(both_listed, what="mail from both accounts in the list")
    dots = dict(
        page.eval_on_selector_all(
            ".msg-row",
            "rows => rows.map(r => [r.querySelector('.subject-text').textContent,"
            " r.querySelector('.dot').getAttribute('aria-label')])",
        )
    )
    assert dots == {"Dinner?": "Account: Home", "Budget draft": "Account: Work"}

    # 4. Narrow to Work in the picker: the list follows.
    page.locator(f".picker input[value='{home_id}']").click()
    _wait_for(lambda: _subjects(page) == {"Budget draft"}, what="list narrowed to Work")
    assert _api(page, live, "GET", "/api/v1/scope")["accounts"] == str(work_id)

    # 5. Open the message and reply: From defaults to the account it arrived on.
    page.click(".msg-row:has-text('Budget draft') .msg-open")
    page.locator("#reader button:has-text('Reply')").first.click()
    page.locator("#compose-from").wait_for()
    assert page.locator("#compose-from").input_value() == str(work_id)
    assert page.locator("#compose-to").input_value() == home.email
    page.locator("#compose-body[data-editor-ready]").wait_for()
    page.fill("#compose-body", "Looks good to me.")
    page.click("#compose-send")
    page.locator("#send-undo").wait_for()
    assert "Sending in" in page.inner_text("#send-undo")
    assert greenmail.count(home) == 1  # nothing leaves during the undo window

    # 6. The reply arrives from Work, and only Work's Sent folder has it.
    _wait_for(lambda: greenmail.count(home) == 2, what="reply delivered")
    replies = [
        email.message_from_bytes(raw, policy=email.policy.default)
        for raw in greenmail.fetch_all(home)
    ]
    reply = next(m for m in replies if str(m["Subject"]) == "Re: Budget draft")
    assert work.email in str(reply["From"])
    assert "Looks good to me." in reply.get_body(("plain",)).get_content()  # type: ignore[union-attr]
    _wait_for(lambda: greenmail.count(work, "Sent") == 1, what="copy in Work's Sent")
    assert greenmail.count(home, "Sent") == 0
