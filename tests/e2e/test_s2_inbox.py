"""Sprint 2 inbox journeys: T-MAIL-01 (unified list rows) and bulk actions in the browser."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime

import httpx
import pytest
from sqlalchemy import select

from mailhub.storage.models import Message
from tests.e2e.conftest import TOKEN, LiveApp
from tests.greenmail import HOST, IMAP_PORT, SMTP_PORT, GreenMail, Mailbox

pytestmark = pytest.mark.e2e


def _raw(subject: str, sender: str, when: datetime, *, attachment: bool = False) -> bytes:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = "me@local.test"
    m["Subject"] = subject
    m["Date"] = format_datetime(when)
    m["Message-ID"] = f"<{abs(hash((subject, when)))}@e2e.test>"
    m.set_content(f"Body of {subject}")
    if attachment:
        m.add_attachment(
            b"%PDF-1.4 test", maintype="application", subtype="pdf", filename="report.pdf"
        )
    return m.as_bytes()


def _add_account(live: LiveApp, box: Mailbox, name: str, color: str) -> int:
    r = httpx.post(
        f"{live.base_url}/api/v1/accounts/imap",
        headers={"Authorization": f"Bearer {TOKEN}"},
        json={
            "email": box.email,
            "username": box.login,
            "password": box.password,
            "display_name": name,
            "color": color,
            "imap_host": HOST,
            "imap_port": IMAP_PORT,
            "imap_security": "none",
            "smtp_host": HOST,
            "smtp_port": SMTP_PORT,
            "smtp_security": "none",
        },
        timeout=30,
    )
    assert r.status_code == 201, r.text
    return int(r.json()["id"])


def _wait_for_messages(live: LiveApp, n: int, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with live.app.state.mh.sessions() as s:
            if len(s.scalars(select(Message.id)).all()) >= n:
                return
        time.sleep(0.2)
    raise AssertionError(f"sync did not bring {n} messages")


@pytest.fixture
def two_accounts(live_app: LiveApp, greenmail: GreenMail) -> dict[str, int]:
    now = datetime.now(UTC).replace(microsecond=0)
    work, home = greenmail.new_mailbox(), greenmail.new_mailbox()
    greenmail.append(
        work,
        _raw(
            "Quarterly report",
            "Carol Chen <carol@example.com>",
            now - timedelta(hours=2),
            attachment=True,
        ),
    )
    greenmail.append(
        work, _raw("Old note", "Erin <erin@example.com>", now - timedelta(days=1)), flags="\\Seen"
    )
    greenmail.append(
        home,
        _raw("Lunch plans", "Dave Doe <dave@example.com>", now - timedelta(hours=1)),
        flags="\\Flagged",
    )
    ids = {
        "work": _add_account(live_app, work, "Work", "#e11d48"),
        "home": _add_account(live_app, home, "Home", "#16a34a"),
    }
    _wait_for_messages(live_app, 3)
    # A cached body gives the list its preview. The mail has an attachment, so the automatic
    # attachment prefetch (Sprint 4) downloads its body shortly after sync: wait for it.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        with live_app.app.state.mh.sessions() as s:
            m = s.scalar(select(Message).where(Message.subject == "Quarterly report"))
            if m is not None and m.body_fetched:
                break
        time.sleep(0.1)
    else:
        raise AssertionError("the attachment prefetch did not cache the body")
    return ids


def test_t_mail_01_unified_list_rows(page, live_app: LiveApp, two_accounts) -> None:  # type: ignore[no-untyped-def]
    page.goto(f"{live_app.base_url}/")
    rows = page.locator("#message-list .msg-row")
    rows.first.wait_for()
    page.wait_for_function("document.querySelectorAll('#message-list .msg-row').length === 3")

    # newest first, across accounts
    subjects = rows.locator(".subject-text").all_inner_texts()
    assert subjects == ["Lunch plans", "Quarterly report", "Old note"]
    lunch, report, old = rows.nth(0), rows.nth(1), rows.nth(2)
    assert lunch.get_attribute("data-message-id") and report.get_attribute("data-message-id")

    # account color dot with the account name as tooltip
    def dot_color(row) -> str:  # type: ignore[no-untyped-def]
        return str(row.locator(".dot").evaluate("e => getComputedStyle(e).backgroundColor"))

    assert dot_color(lunch) == "rgb(22, 163, 74)"
    assert dot_color(report) == "rgb(225, 29, 72)"
    assert lunch.locator(".dot").get_attribute("title") == "Home"
    assert report.locator(".dot").get_attribute("title") == "Work"

    # sender, preview, icons, unread weight
    assert lunch.locator(".from").inner_text() == "Dave Doe"
    assert report.locator(".from").inner_text() == "Carol Chen"
    assert report.locator(".preview").inner_text() == "Body of Quarterly report"
    assert lunch.locator(".icon.flag").is_visible()
    assert lunch.locator(".icon.attachment").count() == 0
    assert report.locator(".icon.attachment").is_visible()
    assert report.locator(".icon.flag").count() == 0
    assert lunch.locator(".tags").count() == 1
    weight = report.locator(".subject").evaluate("e => getComputedStyle(e).fontWeight")
    assert int(weight) >= 700
    assert int(old.locator(".subject").evaluate("e => getComputedStyle(e).fontWeight")) < 700

    # keyboard: rows are buttons; arrows move between them; opening marks aria-selected
    lunch.locator(".msg-open").focus()
    page.keyboard.press("ArrowDown")
    assert report.locator(".msg-open").evaluate("e => e === document.activeElement")
    page.keyboard.press("Enter")
    page.wait_for_function(
        "document.querySelectorAll('#message-list .msg-row')[1].getAttribute('aria-selected')"
        " === 'true'"
    )
    assert lunch.get_attribute("aria-selected") == "false"

    # sidebar: unified folder roles with unread counts across both accounts
    page.locator("#folders .folder-roles").wait_for()
    inbox_link = page.locator('#folders .folder-link[data-folder-key="role-inbox"]')
    assert inbox_link.locator(".count").inner_text() == "2"
    assert page.locator("#folders details.account-folders").count() == 2


def test_t_mail_01_bulk_mark_read_across_accounts(page, live_app: LiveApp, two_accounts) -> None:  # type: ignore[no-untyped-def]
    page.goto(f"{live_app.base_url}/")
    page.wait_for_function("document.querySelectorAll('#message-list .msg-row').length === 3")
    toolbar_btn = page.locator('#message-list [data-bulk-action="mark_read"]')
    assert toolbar_btn.is_disabled()
    rows = page.locator("#message-list .msg-row")
    rows.nth(0).locator('input[name="ids"]').check()
    rows.nth(1).locator('input[name="ids"]').check()
    assert page.locator("#message-list .selected-count").inner_text() == "2 selected"
    toolbar_btn.click()
    page.locator("#message-list .banner.ok").wait_for()
    assert "Mark read: 2 messages." in page.locator("#message-list .banner.ok").inner_text()
    assert page.locator("#message-list .msg-row.unread").count() == 0
    with live_app.app.state.mh.sessions() as s:
        assert all(m.is_read for m in s.scalars(select(Message)).all())

    # select all + flag
    page.locator("#message-list [data-select-all]").check()
    assert page.locator("#message-list .selected-count").inner_text() == "3 selected"
    page.locator('#message-list [data-bulk-action="flag"]').click()
    page.wait_for_function("document.querySelectorAll('#message-list .icon.flag').length === 3")


def test_t_mail_01_list_reloads_on_mail_changed(page, live_app: LiveApp, two_accounts) -> None:  # type: ignore[no-untyped-def]
    page.goto(f"{live_app.base_url}/")
    page.wait_for_function("document.querySelectorAll('#message-list .msg-row').length === 3")
    page.wait_for_timeout(300)  # let the SSE connection open
    old = page.locator("#message-list .msg-row").nth(2)
    old_id = old.get_attribute("data-message-id")
    assert old.locator(".icon.flag").count() == 0
    # A change from elsewhere (another tab, the API) publishes mail.changed over SSE.
    r = httpx.patch(
        f"{live_app.base_url}/api/v1/messages/{old_id}",
        headers={"Authorization": f"Bearer {TOKEN}"},
        json={"flagged": True},
        timeout=10,
    )
    assert r.status_code == 200, r.text
    page.locator(f'#message-list .msg-row[data-message-id="{old_id}"] .icon.flag').wait_for()


def test_t_mail_21_row_delete_icon_and_undo(  # type: ignore[no-untyped-def]
    page, live_app: LiveApp, greenmail: GreenMail
) -> None:
    box = greenmail.new_mailbox()
    with greenmail.imap(box) as c:
        c.create("Trash")
    now = datetime.now(UTC).replace(microsecond=0)
    greenmail.append(box, _raw("Delete me", "Ann <ann@example.com>", now - timedelta(hours=1)))
    greenmail.append(box, _raw("Stay here", "Bob <bob@example.com>", now - timedelta(hours=2)))
    _add_account(live_app, box, "Work", "#e11d48")
    _wait_for_messages(live_app, 2)
    page.goto(f"{live_app.base_url}/")
    page.wait_for_function("document.querySelectorAll('#message-list .msg-row').length === 2")
    page.evaluate("document.getElementById('message-list').dataset.probe = 'same-list'")
    row = page.locator("#message-list .msg-row", has_text="Delete me")
    row.hover()
    row.locator("[data-row-delete]").click()
    note = page.locator("#message-list .deleted-row")
    note.wait_for()
    assert "Moved to Trash" in note.inner_text()
    # Only the row changed: the list element is the same one, the other row untouched.
    assert page.evaluate("document.getElementById('message-list').dataset.probe") == "same-list"
    assert page.locator("#message-list .msg-row", has_text="Stay here").count() == 1

    def on_server(folder: str) -> int:
        return greenmail.count(box, folder)

    # Undo (once more if the move was on the wire at that moment).
    for _ in range(20):
        undo = page.locator("#message-list .deleted-row [data-undo-delete]")
        if undo.count() == 0:
            break
        undo.first.click()
        page.wait_for_timeout(500)
    page.wait_for_function(
        "[...document.querySelectorAll('#message-list .msg-row')]"
        ".some(r => r.textContent.includes('Delete me'))"
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and on_server("INBOX") != 2:
        time.sleep(0.3)
    assert on_server("INBOX") == 2 and on_server("Trash") == 0
