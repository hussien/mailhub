"""Sprint 2 compose journeys: T-OUT-04 (double-clicked and retried Send deliver one message)
and T-MAIL-06 in the browser (two tabs, conflict notice, keep mine / take theirs)."""

from __future__ import annotations

import time
from typing import Any

import pytest
from sqlalchemy import select

from mailhub.storage.models import Draft, OperationStatus, PendingOperation
from tests.e2e.conftest import TOKEN, LiveApp, put_sending
from tests.fixtures.mail import make_raw
from tests.greenmail import GreenMail, Mailbox

pytestmark = pytest.mark.e2e
BEARER = {"Authorization": f"Bearer {TOKEN}"}


def add_account(page: Any, live_app: LiveApp, box: Mailbox, color: str = "#16a34a") -> int:
    cfg = box.config()
    r = page.request.post(
        f"{live_app.base_url}/api/v1/accounts/imap",
        headers=BEARER,
        data={
            "email": box.email,
            "username": box.login,
            "password": box.password,
            "display_name": "Sender",
            "color": color,
            "imap_host": cfg.imap_host,
            "imap_port": cfg.imap_port,
            "imap_security": "none",
            "smtp_host": cfg.smtp_host,
            "smtp_port": cfg.smtp_port,
            "smtp_security": "none",
        },
    )
    assert r.status == 201, r.text()
    return int(r.json()["id"])


def open_compose(page: Any, url: str = "/ui/compose/new") -> int:
    page.wait_for_function("() => window.htmx !== undefined")
    page.evaluate("(u) => htmx.ajax('GET', u, '#reader')", url)
    page.locator("#compose-form").wait_for()
    return int(page.get_attribute("#compose", "data-draft-id"))


def send_ops(live_app: LiveApp) -> list[PendingOperation]:
    with live_app.app.state.mh.sessions() as s:
        q = select(PendingOperation).where(PendingOperation.kind == "send")
        return list(s.scalars(q).all())


def wait_for(fn: Any, timeout: float = 30.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.25)
    raise AssertionError("condition not met in time")


def test_t_out_04_double_click_and_retry_send_once(
    page: Any, live_app: LiveApp, greenmail: GreenMail
) -> None:
    sender, rcpt = greenmail.new_mailbox(), greenmail.new_mailbox()
    account_id = add_account(page, live_app, sender)
    put_sending(live_app, undo_seconds=0)  # this test waits for delivery
    page.goto(live_app.base_url + "/")
    draft_id = open_compose(page)
    assert page.locator("#compose-from").input_value() == str(account_id)

    page.fill("#compose-to", rcpt.email)
    page.fill("#compose-subject", "Exactly once")
    page.locator("#compose-body").press("Home")
    page.locator("#compose-body").type("Hello there")
    requests: list[str] = []
    page.on(
        "request",
        lambda r: requests.append(r.url) if r.url.endswith(f"/{draft_id}/send") else None,
    )
    page.dblclick("#compose-send")  # the edits are still unsaved: Send saves first
    page.locator("#compose-sent").wait_for()
    assert "Sender" in page.inner_text("#compose-sent")
    assert len(requests) >= 1

    # The browser timed out and retries the very same request (stale version and all).
    retry = page.evaluate(
        """async (id) => {
          const csrf = document.cookie.match(/mh_csrf=([^;]+)/)[1];
          const body = new URLSearchParams({version: "1", to: "changed@x.test",
                                            subject: "retry", body_text: "retry"});
          const r = await fetch(`/ui/compose/${id}/send`, {method: "POST", body,
              headers: {"X-CSRF-Token": csrf, "HX-Request": "true"}});
          return [r.status, await r.text()];
        }""",
        draft_id,
    )
    # Same answer as the first send: still queued, or already sent if the outbox was quick.
    assert retry[0] == 200
    assert "queued for sending" in retry[1] or "Message sent from" in retry[1]
    api = page.request.post(f"{live_app.base_url}/api/v1/drafts/{draft_id}/send", headers=BEARER)
    assert api.status == 200

    (op,) = send_ops(live_app)
    assert op.account_id == account_id
    assert api.json()["message_id"] == op.payload["message_id"]
    with live_app.app.state.mh.sessions() as s:
        d = s.get(Draft, draft_id)
        assert d is not None and d.sent_message_id == op.payload["message_id"]
        assert d.subject == "Exactly once"  # the retry did not overwrite the sent draft

    # The account's background worker replays the outbox after its next sync. If its first
    # sync finished before the send was queued, new mail in its inbox wakes it (IMAP IDLE).
    # (Pausing the account instead could cancel a send in flight; see the outbox notes.)
    try:
        wait_for(lambda: greenmail.count(rcpt) >= 1, timeout=5)
    except AssertionError:
        greenmail.deliver(sender.email, make_raw("wake up", to=sender.email))
        wait_for(lambda: greenmail.count(rcpt) >= 1)
    wait_for(lambda: send_ops(live_app)[0].status is OperationStatus.DONE)
    time.sleep(1.0)  # any duplicate would arrive now
    assert greenmail.count(rcpt) == 1
    (raw,) = greenmail.fetch_all(rcpt)
    assert b"Subject: Exactly once" in raw and b"Hello there" in raw
    assert len(send_ops(live_app)) == 1


def test_t_mail_06_two_tabs_conflict_keep_mine_and_take_theirs(
    page: Any, live_app: LiveApp, greenmail: GreenMail
) -> None:
    box = greenmail.new_mailbox()
    add_account(page, live_app, box)
    page.goto(live_app.base_url + "/")
    draft_id = open_compose(page)
    other = page.context.new_page()
    other.set_default_timeout(10_000)
    other.goto(live_app.base_url + "/")
    assert open_compose(other, f"/ui/compose/draft/{draft_id}") == draft_id

    # Tab 1 edits and autosaves (on blur).
    page.fill("#compose-subject", "from tab one")
    page.locator("#compose-to").focus()
    page.wait_for_function(
        "() => document.querySelector('#compose-form [name=version]').value === '2'"
    )

    # Tab 2 still has version 1: its save conflicts; its text stays on screen.
    other.fill("#compose-subject", "from tab two")
    other.locator("#compose-to").focus()
    other.locator("#compose-conflict").wait_for(state="visible")
    assert other.input_value("#compose-subject") == "from tab two"
    other.click("#compose-conflict summary")
    assert "from tab one" in other.inner_text(".compose-conflict-subject")
    with live_app.app.state.mh.sessions() as s:
        d = s.get(Draft, draft_id)
        assert d is not None and d.subject == "from tab one" and d.version == 2

    # Send is refused while the conflict is open.
    other.click("#compose-send")
    assert "Resolve the conflict" in other.inner_text("#compose-status")

    other.click("[data-compose-resolve=mine]")
    other.wait_for_function(
        "() => document.querySelector('#compose-form [name=version]').value === '3'"
    )
    with live_app.app.state.mh.sessions() as s:
        d = s.get(Draft, draft_id)
        assert d is not None and d.subject == "from tab two"

    # Now tab 1 is stale; it takes the other copy.
    page.locator("#compose-body[data-editor-ready]").wait_for()
    page.fill("#compose-body", "tab one body")
    page.locator("#compose-to").focus()
    page.locator("#compose-conflict").wait_for(state="visible")
    page.click("[data-compose-resolve=theirs]")
    assert page.input_value("#compose-subject") == "from tab two"
    assert page.locator("#compose-conflict").is_hidden()
    page.fill("#compose-subject", "final")
    page.locator("#compose-to").focus()
    page.wait_for_function(
        "() => document.querySelector('#compose-form [name=version]').value === '4'"
    )
    other.close()
