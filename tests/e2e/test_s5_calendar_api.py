"""A Google calendar read and written through the API, in a real browser (T-CAL-04): its
events show in the week view, and a new event made in MailHub lands in Google Calendar (an
in-process fake). ``MAILHUB_SHOTS`` saves a screenshot there."""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from playwright.sync_api import Page, expect

from mailhub.storage.models import AccountKind, AccountState
from tests.e2e.conftest import LiveApp, run_live_app
from tests.fakes.calendar_support import StaticTokens, add_api_account, use_fake_tokens
from tests.fakes.google_calendar import FakeGoogleCalendar
from tests.fakes.router import HostRouter

pytestmark = pytest.mark.e2e

GOOGLE = FakeGoogleCalendar()


@pytest.fixture
def live_app(tmp_path: Path) -> Iterator[LiveApp]:
    """The app with a Gmail account signed in with Google (a fake token source) whose API
    calls go to the fake Google Calendar."""
    global GOOGLE
    GOOGLE = FakeGoogleCalendar()
    router = HostRouter({"www.googleapis.com": GOOGLE})

    def setup(app: FastAPI) -> None:
        mh = app.state.mh
        # Mail sync is not part of this journey (the Gmail adapter is another group's).
        add_api_account(
            mh.sessions,
            mh.secrets,
            AccountKind.GMAIL,
            "me@example.test",
            "Personal",
            state=AccountState.PAUSED,
        )
        use_fake_tokens(app, StaticTokens())
        # An event today at noon (the calendar's zone), already in Google Calendar.
        today = datetime.now(mh.calendar.tz).date()
        noon = datetime.combine(today, time(12, 0), mh.calendar.tz)
        GOOGLE.put(
            "primary-cal",
            summary="Research group sync",
            start={"dateTime": noon.astimezone(UTC).isoformat()},
            end={"dateTime": (noon + timedelta(hours=1)).astimezone(UTC).isoformat()},
        )

    with run_live_app(tmp_path, http_transport=router.transport, setup=setup) as live:
        yield live


def test_t_cal_04_google_calendar_in_week_view_and_new_event(page: Page, live_app: LiveApp) -> None:
    page.set_viewport_size({"width": 1400, "height": 900})
    page.click("a.topbar-link[href='/ui/calendar']")
    page.click(".cal-views a:has-text('Week')")
    page.wait_for_selector(".cal-grid")
    chip = page.locator(".cal-event", has_text="Research group sync")
    expect(chip).to_be_visible()
    expect(page.locator(".cal-sidebar")).to_contain_text("Google · main")
    folder = os.environ.get("MAILHUB_SHOTS")
    if folder:
        page.screenshot(path=f"{folder}/calendar-google-week.png")

    page.click("[data-cal-new]")
    dialog = page.locator("#cal-dialog")
    expect(dialog).to_be_visible()
    page.fill("#cal-dialog input[name=summary]", "Reading group")
    page.select_option("#cal-dialog select[name=target]", label="Main · Personal")
    page.fill("#cal-dialog input[name=start_time]", "15:00")
    page.fill("#cal-dialog input[name=end_time]", "16:00")
    page.click("#cal-dialog [data-cal-save]")
    expect(page.locator("#cal-dialog [data-cal-saved]")).to_be_visible()
    expect(page.locator(".cal-event", has_text="Reading group").first).to_be_visible()
    made = [e for e in GOOGLE.live() if e["summary"] == "Reading group"]
    assert len(made) == 1 and made[0]["start"]["timeZone"]
