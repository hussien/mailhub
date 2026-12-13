"""Themes in the browser: light by default even when the OS is in dark mode, live preview,
saving, custom colours, and "Match my computer"."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import LiveApp

pytestmark = pytest.mark.e2e

SHOTS = os.environ.get("MAILHUB_SCREENSHOTS")  # optional folder for review screenshots


def _bg(page: Any, selector: str) -> str:
    return str(page.locator(selector).first.evaluate("e => getComputedStyle(e).backgroundColor"))


def _shot(page: Any, name: str) -> None:
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SHOTS) / f"{name}.png"))


def _open(browser: Any, live: LiveApp, scheme: str) -> Any:
    ctx = browser.new_context(color_scheme=scheme, viewport={"width": 1280, "height": 760})
    p = ctx.new_page()
    p.set_default_timeout(10_000)
    p.goto(live.launch_url)
    return p


def test_light_by_default_even_with_os_dark_mode(browser, live_app: LiveApp) -> None:  # type: ignore[no-untyped-def]
    page = _open(browser, live_app, "dark")
    page.wait_for_selector("#message-list")
    assert _bg(page, "body") == "rgb(255, 255, 255)"
    assert _bg(page, ".topbar") == "rgb(15, 108, 189)"
    assert _bg(page, ".sidebar") == "rgb(245, 245, 245)"
    assert page.locator(".topbar .brand").evaluate("e => getComputedStyle(e).color") == (
        "rgb(255, 255, 255)"
    )
    _shot(page, "1-light-default")
    page.context.close()


def test_preview_save_custom_and_system(browser, live_app: LiveApp) -> None:  # type: ignore[no-untyped-def]
    page = _open(browser, live_app, "dark")
    page.goto(f"{live_app.base_url}/ui/settings/appearance")
    page.wait_for_function("() => window.htmx !== undefined")

    # Live preview before saving.
    page.locator('.theme-card[data-preset="dark"]').click()
    assert _bg(page, "body") == "rgb(31, 31, 31)"
    page.locator('.theme-card[data-preset="soft"]').click()
    assert _bg(page, "body") == "rgb(251, 248, 243)"
    _shot(page, "2-soft-preview")

    # Save Soft with larger text; it survives a reload.
    page.locator('input[name=font_size][value="large"]').check()
    with page.expect_navigation():
        page.locator("#appearance-form button[type=submit]").click()
    assert _bg(page, "body") == "rgb(251, 248, 243)"
    assert page.evaluate("getComputedStyle(document.documentElement).fontSize") == "16px"
    assert page.locator('input[name=preset][value="soft"]').is_checked()

    # Custom accent on top of Light: the Save button uses it, with readable text.
    page.locator('.theme-card[data-preset="light"]').click()
    page.locator("input[name=use_custom]").check()
    page.locator('input[data-token="accent"]').fill("#ffd700")
    with page.expect_navigation():
        page.locator("#appearance-form button[type=submit]").click()
    save = page.locator("#appearance-form button[type=submit]")
    assert save.evaluate("e => getComputedStyle(e).backgroundColor") == "rgb(255, 215, 0)"
    assert save.evaluate("e => getComputedStyle(e).color") == "rgb(0, 0, 0)"

    # Unreadable custom colours are refused with a clear message; nothing changes.
    page.locator('input[data-token="fg"]').fill("#fdfdfd")
    page.locator("#appearance-form button[type=submit]").click()
    page.locator("#appearance-form .banner.error", has_text="hard to read").wait_for()

    # Match my computer: dark when the OS is dark, light when it is light.
    page.locator("input[name=use_custom]").uncheck()
    page.locator('.theme-card[data-preset="system"]').click()
    with page.expect_navigation():
        page.locator("#appearance-form button[type=submit]").click()
    assert _bg(page, "body") == "rgb(31, 31, 31)"
    page.context.close()
    light_os = _open(browser, live_app, "light")
    light_os.wait_for_selector("#message-list")
    assert _bg(light_os, "body") == "rgb(255, 255, 255)"

    # Reset goes back to Light.
    light_os.goto(f"{live_app.base_url}/ui/settings/appearance")
    light_os.wait_for_function("() => window.htmx !== undefined")
    with light_os.expect_navigation():
        light_os.locator("button", has_text="Reset to Light").click()
    assert light_os.locator('input[name=preset][value="light"]').is_checked()
    light_os.context.close()
