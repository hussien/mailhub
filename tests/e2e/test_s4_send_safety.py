"""Send safety in the browser: undo send, the "Send anyway?" dialog, sending disabled, and the
activity log page (T-SAFE-01, T-SAFE-02, T-SAFE-04, T-ACT-04)."""

from __future__ import annotations

import time
from typing import Any

import pytest

from mailhub.storage.models import Draft
from tests.e2e.conftest import LiveApp
from tests.e2e.test_s2_compose import add_account, open_compose, send_ops
from tests.greenmail import GreenMail

pytestmark = pytest.mark.e2e


def test_t_safe_01_undo_send_reopens_the_draft(
    page: Any, live_app: LiveApp, greenmail: GreenMail
) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    add_account(page, live_app, sender)
    page.goto(live_app.base_url + "/")
    draft_id = open_compose(page)
    page.fill("#compose-to", rcpt.email)
    page.fill("#compose-subject", "Think twice")
    page.locator("#compose-body").press("Home")
    page.locator("#compose-body").type("First words")
    page.click("#compose-send")

    banner = page.locator("#send-undo")
    banner.wait_for()
    assert "Sending in" in banner.inner_text()
    first = int(page.inner_text("[data-undo-count]"))
    page.wait_for_function(
        "(n) => Number(document.querySelector('[data-undo-count]').textContent) < n", arg=first
    )
    page.click("#send-undo-btn")
    page.locator("#compose-form").wait_for()
    assert "Sending cancelled" in page.inner_text("#compose-notice")
    assert page.input_value("#compose-subject") == "Think twice"
    page.wait_for_function(
        "() => document.querySelector('#compose-body').innerText.includes('First words')"
    )
    assert send_ops(live_app) == []
    with live_app.app.state.mh.sessions() as s:
        d = s.get(Draft, draft_id)
        assert d is not None and d.sent_message_id is None
    time.sleep(1.0)
    assert greenmail.count(rcpt) == 0


def test_t_safe_02_confirm_dialog_escape_cancels_and_send_anyway_queues(
    page: Any, live_app: LiveApp, greenmail: GreenMail
) -> None:
    sender = greenmail.new_mailbox()
    add_account(page, live_app, sender)
    page.goto(live_app.base_url + "/")
    open_compose(page)
    page.fill("#compose-to", "someone@elsewhere.org")
    page.locator("#compose-body").press("Home")
    page.locator("#compose-body").type("The report is attached.")
    page.click("#compose-send")

    dialog = page.locator("dialog#send-confirm[open]")
    dialog.wait_for()
    text = dialog.inner_text()
    assert "outside your organization" in text
    assert "mentions an attachment" in text and "subject is empty" in text
    assert page.evaluate("() => document.activeElement.id") == "send-confirm-no"
    page.keyboard.press("Escape")
    dialog.wait_for(state="hidden")
    assert send_ops(live_app) == []
    page.wait_for_function("() => document.activeElement.id === 'compose-send'")

    page.click("#compose-send")
    page.locator("dialog#send-confirm[open]").wait_for()
    page.click("#send-confirm-no")  # "Go back and edit"
    page.locator("dialog#send-confirm[open]").wait_for(state="hidden")
    page.click("#compose-send")
    page.locator("dialog#send-confirm[open]").wait_for()
    page.click("#send-confirm-yes")
    page.locator("#send-undo").wait_for()
    (op,) = send_ops(live_app)
    assert op.payload["rcpts"] == ["someone@elsewhere.org"]
    page.click("#send-undo-btn")  # do not really mail the outside world from a test
    page.locator("#compose-form").wait_for()
    assert send_ops(live_app) == []


def test_t_safe_04_sending_disabled_from_the_accounts_page(
    page: Any, live_app: LiveApp, greenmail: GreenMail
) -> None:
    sender = greenmail.new_mailbox()
    account_id = add_account(page, live_app, sender)
    page.goto(live_app.base_url + "/ui/accounts")
    card = page.locator(f"#account-{account_id}")
    card.locator("[data-sending-toggle]").click()
    card.locator("[data-sending-off]").wait_for()

    page.goto(live_app.base_url + "/")
    open_compose(page)
    assert page.locator("#compose-send").is_disabled()
    assert "turned off for this account" in page.inner_text("#compose-send-blocked")

    page.goto(live_app.base_url + "/ui/settings/sending")
    box = page.locator(f"input[name=disabled_account][value='{account_id}']")
    assert box.is_checked()
    box.uncheck()
    page.click("#sending-form button[type=submit]")
    page.locator("#sending-form .banner.ok").wait_for()

    page.goto(live_app.base_url + "/")
    open_compose(page)
    assert not page.locator("#compose-send").is_disabled()
    assert page.locator("#compose-send-blocked").is_hidden()

    page.goto(live_app.base_url + "/ui/settings/activity")
    log = page.inner_text("#activity-text")
    assert "Sending turned OFF" in log and "Sending turned on again" in log
    assert "New message" in log and "Added" in log
