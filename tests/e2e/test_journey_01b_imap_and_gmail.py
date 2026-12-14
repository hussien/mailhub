"""E2E journey 1 with IMAP plus mocked Gmail (Sprint 5 exit journey), across the three Sprint 5
feature groups: an IMAP account added through the form and a Gmail account added with Sign in
with Google share one inbox; the list narrows to Gmail; a reply to Gmail mail goes out through
the Gmail API from the Gmail address; the Google calendar of the same sign-in shows its event.

Google (consent page, token endpoint, Gmail API, Calendar API) is an in-process fake; the
browser never leaves 127.0.0.1.
"""

from __future__ import annotations

import email
import email.policy
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from playwright.sync_api import Page, expect

from mailhub.providers.google.oauth import GoogleOAuth
from tests.e2e.conftest import LiveApp, put_sending
from tests.e2e.test_journey_01_first_run import _add_through_form, _subjects
from tests.e2e.test_s5_gmail import ConsentPage
from tests.fakes.google import FakeGoogle
from tests.fakes.google_calendar import FakeGoogleCalendar
from tests.fakes.router import HostRouter
from tests.fixtures.mail import make_raw
from tests.greenmail import GreenMail

pytestmark = pytest.mark.e2e
GMAIL = "grace.hopper@gmail.test"


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


@pytest.fixture
def calendar() -> FakeGoogleCalendar:
    return FakeGoogleCalendar(owner=GMAIL)


@pytest.fixture
def consent_page(google: FakeGoogle) -> Iterator[ConsentPage]:
    c = ConsentPage(google)
    yield c
    c.stop()


@pytest.fixture
def live_app_options(
    google: FakeGoogle, calendar: FakeGoogleCalendar, consent_page: ConsentPage
) -> dict[str, Any]:
    router = HostRouter({"www.googleapis.com": calendar})
    google.install(router)
    oauth = GoogleOAuth(router.sync_transport, auth_url=consent_page.url)
    return {"http_transport": router.transport, "google_oauth": oauth}


def _wait_for(cond: Callable[[], bool], timeout: float = 30.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def _mail(frm: str, to: str, subject: str) -> bytes:
    return (
        f"From: {frm}\r\nTo: {to}\r\nSubject: {subject}\r\n"
        f"Message-ID: <{uuid.uuid4().hex}@remote.test>\r\n"
        f"Date: {email.utils.format_datetime(datetime.now(UTC))}\r\n\r\nHello there\r\n"
    ).encode()


def test_journey_01_imap_plus_gmail_inbox_reply_and_calendar(
    page: Page,
    live_app: LiveApp,
    google: FakeGoogle,
    calendar: FakeGoogleCalendar,
    greenmail: GreenMail,
) -> None:
    now = datetime.now(UTC)
    box = greenmail.new_mailbox()
    greenmail.deliver(box.email, _mail("Friend <friend@remote.test>", box.email, "Dinner?"))
    client_id, secret = google.add_client()
    google.add_user(GMAIL, "Grace Hopper")
    google.insert(
        GMAIL,
        make_raw("Compiler review", sender="Ada <ada@remote.test>", to=GMAIL, date=now),
        when=now - timedelta(hours=1),
    )
    google.next_user = GMAIL
    noon = (now + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    calendar.put(
        "primary-cal",
        summary="Navy lecture",
        start={"dateTime": noon.isoformat()},
        end={"dateTime": (noon + timedelta(hours=1)).isoformat()},
    )
    put_sending(live_app, undo_seconds=0, check_external=False, check_account=False)

    # 1. An IMAP account through the form, then Gmail through Sign in with Google.
    page.goto(f"{live_app.base_url}/ui/accounts")
    page.wait_for_function("() => window.htmx !== undefined && window.Alpine !== undefined")
    _add_through_form(page, box, "University")
    section = page.locator("#google")
    section.locator("input[name=client_id]").fill(client_id)
    section.locator("input[name=client_secret]").fill(secret)
    section.get_by_role("button", name="Save").click()
    page.locator("#google [data-google-signin]").click()
    page.wait_for_url(f"{live_app.base_url}/ui/accounts?g_added=*")
    page.locator(".account-card", has_text=GMAIL).wait_for()

    # 2. One inbox with both accounts' mail.
    page.goto(f"{live_app.base_url}/")

    def both_listed() -> bool:
        if {"Dinner?", "Compiler review"} <= _subjects(page):
            return True
        page.reload()
        return False

    _wait_for(both_listed, what="IMAP and Gmail mail in one list")

    # 3. Narrow to Gmail with the picker (untick the IMAP account).
    mh = live_app.app.state.mh
    imap_id = mh.accounts.find_imap_account(box.email)
    page.locator(f".picker input[value='{imap_id}']").click()
    _wait_for(lambda: _subjects(page) == {"Compiler review"}, what="list narrowed to Gmail")

    # 4. Reply to the Gmail message: it leaves through the Gmail API, from the Gmail address.
    page.click(".msg-row:has-text('Compiler review') .msg-open")
    page.locator("#reader button:has-text('Reply')").first.click()
    page.locator("#compose-body[data-editor-ready]").wait_for()
    page.fill("#compose-body", "Ship it.")
    page.click("#compose-send")
    user = google.user(GMAIL)
    _wait_for(lambda: len(user.sent) == 1, what="reply sent through the Gmail API")
    reply = email.message_from_bytes(user.sent[0], policy=email.policy.default)
    assert str(reply["Subject"]) == "Re: Compiler review"
    assert GMAIL in str(reply["From"])
    assert "ada@remote.test" in str(reply["To"])
    assert greenmail.count(box, "Sent") == 0  # nothing went out through the IMAP account

    # 5. The same Google sign-in brings the Google calendar (no iCal link needed).
    page.goto(f"{live_app.base_url}/ui/calendar?view=week&date={noon.date().isoformat()}")
    expect(page.locator(".cal-event", has_text="Navy lecture")).to_be_visible(timeout=30_000)
