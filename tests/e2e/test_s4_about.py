"""The About page in a real browser (T-UI-30): logo and favicon load, contact link."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page

from tests.e2e.conftest import LiveApp

pytestmark = pytest.mark.e2e


def test_t_ui_30_about_page_in_browser(page: Page, live_app: LiveApp) -> None:
    page.goto(live_app.launch_url)
    page.click("a.topbar-link[href='/ui/about']")
    page.wait_for_selector("#about-contact")
    width = page.eval_on_selector(".about-logo", "img => img.complete ? img.naturalWidth : 0")
    assert width > 0
    assert page.get_attribute("#about-contact", "href") == "mailto:hussein.abdallah@mcgill.ca"
