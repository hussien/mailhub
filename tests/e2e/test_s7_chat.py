"""The Chats tab in a normal browser (T-CHAT-19, T-CHAT-20): the built-in apps in the left
pane, adding your own app with a picture as its icon, and the card that opens an app in its own
tab (the desktop window shows it in the main pane instead: tests/desktop)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import LiveApp

pytestmark = pytest.mark.e2e
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478da63f8"
    "cfc0f01f0005000201e2b2a0f90000000049454e44ae426082"
)


def test_t_chat_19_chats_tab_and_built_in_apps(page: Any, live_app: LiveApp) -> None:
    page.locator("[data-chat-tab]").click()
    page.wait_for_url("**/ui/chat/*")
    links = page.locator("[data-chat-link]")
    assert [n.strip() for n in links.all_inner_texts()] == [
        "Microsoft Teams",
        "Zoom",
        "Google Meet",
    ]
    assert links.first.get_attribute("aria-current") == "page"
    assert links.first.locator("img.chat-icon").get_attribute("src") == "/static/img/chat/teams.svg"
    # Not in the desktop window: the card opens the app in its own tab.
    page.locator("[data-chat-link]", has_text="Zoom").click()
    page.wait_for_url("**/ui/chat/*")
    card = page.locator("[data-web-fallback]")
    assert card.is_visible() and "uv run mailhub --window" in card.inner_text()
    link = card.locator("a[data-chat-open]")
    assert link.get_attribute("href") == "https://app.zoom.us/wc/home"
    assert link.get_attribute("target") == "_blank"
    # The Chats tab opens the app used last.
    page.goto(f"{live_app.base_url}/")
    page.locator("[data-chat-tab]").click()
    page.wait_for_url("**/ui/chat/*")
    assert page.locator("[data-chat-link][aria-current=page]").inner_text().strip() == "Zoom"


def test_t_chat_20_add_own_app_with_icon_then_remove(
    page: Any, live_app: LiveApp, tmp_path: Path
) -> None:
    icon = tmp_path / "slack.png"
    icon.write_bytes(PNG)
    page.goto(f"{live_app.base_url}/ui/chat/manage")
    form = page.locator("form.chat-add")
    form.locator("select[name=preset]").select_option("custom")
    form.locator("input[name=name]").fill("Slack")
    form.locator("input[name=url]").fill("https://app.slack.com/client")
    form.locator("input[data-chat-icon-file]").set_input_files(str(icon))
    page.wait_for_function(
        "document.querySelector('form.chat-add [data-chat-icon-value]').value"
        ".startsWith('data:image/png;base64,')"
    )
    form.locator("button[type=submit]").click()
    page.locator(".banner.ok", has_text="Added Slack.").wait_for()
    # The left pane reloads with its own picture as the icon.
    slack = page.locator("[data-chat-link]", has_text="Slack")
    slack.wait_for()
    assert slack.locator("img.chat-icon").get_attribute("src").startswith("data:image/png;base64,")
    item = page.locator("[data-chat-item]", has_text="Slack")
    item.locator("summary").click()
    item.locator("input[name=name]").fill("Slack (work)")
    item.locator("button[type=submit]").click()
    page.locator(".banner.ok", has_text="Saved Slack (work).").wait_for()
    # Move it to the top of the list.
    for _ in range(3):
        page.locator("[data-chat-item]", has_text="Slack").locator(
            "button[title='Move up']"
        ).click()
        page.wait_for_timeout(150)
    page.wait_for_function(
        "document.querySelector('[data-chat-link]').textContent.includes('Slack (work)')"
    )
    # Remove asks first.
    item = page.locator("[data-chat-item]", has_text="Slack")
    item.locator("button.chat-remove").click()
    page.locator("[role=alertdialog]", has_text="Remove Slack (work)?").wait_for()
    page.locator("[role=alertdialog] button.danger").click()
    page.locator(".banner.ok", has_text="Removed Slack (work)").wait_for()
    page.wait_for_function("!document.querySelector('.chat-sidebar').textContent.includes('Slack')")
    # Other app needs a name and an https address.
    form = page.locator("form.chat-add")
    form.locator("select[name=preset]").select_option("custom")
    form.locator("input[name=name]").fill("Chat")
    form.locator("input[name=url]").fill("http://chat.example.com/")
    form.locator("button[type=submit]").click()
    page.locator(".banner.error", has_text="Only https://").wait_for()
