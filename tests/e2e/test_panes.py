"""Resizable panes: drag the dividers, use the keyboard, widths kept after reload, reset."""

from __future__ import annotations

from typing import Any

import pytest

from tests.e2e.conftest import LiveApp

pytestmark = pytest.mark.e2e


def _w(page: Any, selector: str) -> float:
    return float(page.locator(selector).first.evaluate("e => e.getBoundingClientRect().width"))


def _drag(page: Any, handle: str, dx: float) -> None:
    box = page.locator(handle).bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + 200
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + dx / 2, y, steps=4)
    page.mouse.move(x + dx, y, steps=4)
    page.mouse.up()


def test_panes_resize_by_drag_and_keyboard_and_persist(browser, live_app: LiveApp) -> None:  # type: ignore[no-untyped-def]
    ctx = browser.new_context(viewport={"width": 1400, "height": 800})
    page = ctx.new_page()
    page.set_default_timeout(10_000)
    page.goto(live_app.launch_url)
    page.wait_for_selector("#message-list")
    page.wait_for_selector(".splitter-sidebar")
    page.wait_for_selector(".splitter-list")

    assert abs(_w(page, ".sidebar") - 240) < 2
    _drag(page, ".splitter-sidebar", 100)
    assert abs(_w(page, ".sidebar") - 340) < 4

    before = _w(page, "#message-list")
    _drag(page, ".splitter-list", 150)
    after = _w(page, "#message-list")
    assert abs(after - before - 150) < 6
    assert _w(page, "#reader") >= 320

    # Never squeezes the reading pane below 320 px.
    _drag(page, ".splitter-list", 2000)
    assert _w(page, "#reader") >= 318

    # Keyboard: focus the divider, arrows move it by 16 px.
    page.locator(".splitter-sidebar").focus()
    page.keyboard.press("ArrowLeft")
    assert abs(_w(page, ".sidebar") - 324) < 4
    assert page.locator(".splitter-sidebar").get_attribute("role") == "separator"

    # Kept after reload and on other pages with the same layout.
    page.reload()
    page.wait_for_selector(".splitter-list")
    assert abs(_w(page, ".sidebar") - 324) < 4
    page.goto(f"{live_app.base_url}/ui/search?q=x")
    page.wait_for_selector(".splitter-sidebar")
    assert abs(_w(page, ".sidebar") - 324) < 4

    # Double-click resets; pages without a reading pane get no list divider.
    page.locator(".splitter-sidebar").dblclick()
    assert abs(_w(page, ".sidebar") - 240) < 2
    page.goto(f"{live_app.base_url}/ui/settings/appearance")
    page.wait_for_selector(".splitter-sidebar")
    assert page.locator(".splitter-list").count() == 0
    ctx.close()
