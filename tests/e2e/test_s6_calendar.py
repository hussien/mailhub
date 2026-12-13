"""The calendar in a real browser (T-CAL-30): add an event from a day, see it, open, edit and
delete it, and switch views. ``MAILHUB_SHOTS`` saves screenshots there."""

from __future__ import annotations

import os

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import LiveApp

pytestmark = pytest.mark.e2e


def _shot(page: Page, name: str) -> None:
    folder = os.environ.get("MAILHUB_SHOTS")
    if folder:
        page.screenshot(path=f"{folder}/{name}.png")


def test_t_cal_30_add_open_edit_delete(page: Page, live_app: LiveApp) -> None:
    page.set_viewport_size({"width": 1400, "height": 900})
    page.click("a.topbar-link[href='/ui/calendar']")
    page.wait_for_selector(".cal-month")
    day = page.locator(".cal-cell:not(.other)").nth(9)
    iso = day.get_attribute("data-day")
    day.hover()
    day.locator(".cal-add").click()
    dialog = page.locator("#cal-dialog")
    expect(dialog).to_be_visible()
    page.fill("#cal-dialog input[name=summary]", "Lab meeting")
    page.fill("#cal-dialog input[name=location]", "EV 3.309")
    page.select_option("#cal-dialog select[name=repeat]", "weekly")
    page.click("#cal-dialog [data-cal-save]")
    expect(page.locator("#cal-dialog [data-cal-saved]")).to_be_visible()
    expect(dialog).to_be_hidden(timeout=5000)
    chip = page.locator(f".cal-cell[data-day='{iso}'] .cal-event", has_text="Lab meeting")
    expect(chip).to_be_visible()
    assert page.locator(".cal-event", has_text="Lab meeting").count() >= 3  # it repeats
    _shot(page, "calendar-month")

    chip.click()
    expect(dialog).to_contain_text("repeats weekly")
    expect(dialog).to_contain_text("EV 3.309")
    page.click("#cal-dialog button:has-text('Edit')")
    page.fill("#cal-dialog input[name=summary]", "Lab meeting (room change)")
    page.click("#cal-dialog [data-cal-save]")
    expect(dialog).to_be_hidden(timeout=5000)
    expect(page.locator(".cal-event", has_text="room change").first).to_be_visible()

    page.click(".cal-views a:has-text('Week')")
    page.wait_for_selector(".cal-grid")
    _shot(page, "calendar-week")
    page.click(".cal-views a:has-text('Agenda')")
    page.wait_for_selector(".cal-agenda")
    _shot(page, "calendar-agenda")

    page.click(".cal-views a:has-text('Month')")
    page.locator(".cal-event", has_text="room change").first.click()
    page.once("dialog", lambda d: d.accept())
    page.click("#cal-dialog button.danger")
    expect(page.locator(".cal-event", has_text="room change")).to_have_count(0, timeout=5000)
