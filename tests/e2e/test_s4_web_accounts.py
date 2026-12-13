"""Web accounts in a normal browser: add one on the Accounts page, see it in the sidebar, open
it and get the card that points to the desktop window (T-WEB-09)."""

from __future__ import annotations

from typing import Any

import pytest

from tests.e2e.conftest import LiveApp

pytestmark = pytest.mark.e2e


def test_t_web_09_add_web_account_and_open_it_in_browser_mode(page: Any, live_app: LiveApp) -> None:
    page.goto(f"{live_app.base_url}/ui/accounts")
    form = page.locator("#add-web-account form")
    form.locator("select[name=web_preset]").select_option("custom")
    form.locator("input[name=web_url]").fill("https://outlook.office365.com/mail/")
    form.locator("input[name=web_email]").fill("me@concordia.ca")
    form.locator("input[name=web_name]").fill("Concordia")
    form.locator("button[type=submit]").click()
    page.wait_for_selector("[data-web-added]")
    # The sidebar picker reloads and lists it with the web marker and a checkbox (its Outlook
    # mail is copied read-only into the unified inbox).
    entry = page.locator(".picker-web li").filter(has_text="Concordia")
    entry.wait_for()
    assert entry.locator(".web-marker").inner_text().strip().lower() == "web"
    assert entry.locator("input[type=checkbox]").count() == 1
    # The accounts list shows its card.
    page.locator(".web-card").filter(has_text="me@concordia.ca").wait_for()

    entry.locator("a").click()
    page.wait_for_url("**/ui/web/*")
    card = page.locator("[data-web-fallback]")
    assert card.is_visible()
    assert "uv run mailhub --window" in card.inner_text()
    link = card.locator("a[data-web-open]")
    assert link.get_attribute("href") == "https://outlook.office365.com/mail/"
    assert link.get_attribute("target") == "_blank"
    # The slot spans both main columns.
    slot = page.locator("#web-account").bounding_box()
    main = page.locator(".layout > .main").bounding_box()
    assert abs(slot["width"] - main["width"]) < 2
    # The open account is marked in the sidebar; a folder link goes back to the inbox.
    assert page.locator(".picker-web a[aria-current=page]").count() == 1
    page.locator("#folders .folder-link").first.click()
    page.wait_for_selector("#message-list")
