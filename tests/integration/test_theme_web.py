"""Themes via the web: default light, saving, validation, CSS served, applied on <html>."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.integration


def _html_tag(text: str) -> str:
    return text[text.index("<html") : text.index(">", text.index("<html")) + 1]


def test_default_theme_is_light_everywhere(browser: TestClient) -> None:
    for path in ("/", "/ui/accounts", "/ui/tags", "/ui/search?q=x", "/ui/settings/appearance"):
        r = browser.get(path)
        assert r.status_code == 200, path
        tag = _html_tag(r.text)
        assert 'data-theme="light"' in tag and "color-scheme: light" in tag, path
        assert '<link rel="stylesheet" href="/ui/theme.css">' in r.text
    css = browser.get("/ui/theme.css")
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
    assert ':root[data-theme="dark"]' in css.text
    # No colour is hard-wired to the OS dark mode outside the "Match my computer" theme.
    for name in ("app", "inbox", "search", "reader", "accounts", "tags", "compose"):
        assert "prefers-color-scheme" not in browser.get(f"/static/css/{name}.css").text


def test_save_preset_and_custom_colours_apply_on_next_page(browser: TestClient) -> None:
    r = browser.put(
        "/api/v1/settings/theme",
        json={"preset": "dark", "custom": {"accent": "#ff8800"}, "font_size": "large"},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"preset": "dark", "custom": {"accent": "#ff8800"}, "font_size": "large"}
    tag = _html_tag(browser.get("/").text)
    assert 'data-theme="dark"' in tag and "color-scheme: dark" in tag
    assert "--accent: #ff8800" in tag and "--font-size: 16px" in tag
    info = browser.get("/api/v1/settings/theme").json()
    assert info["preset"] == "dark" and "light" in info["presets"] and "system" in info["choices"]


def test_form_save_reset_and_errors(browser: TestClient) -> None:
    ok = browser.post(
        "/ui/settings/appearance",
        content="preset=soft&font_size=small&custom_accent=%23123456",
        headers={"Content-Type": "application/x-www-form-urlencoded", "HX-Request": "true"},
    )
    assert ok.status_code == 204 and ok.headers["HX-Refresh"] == "true"
    # use_custom not ticked: custom colours are ignored.
    assert browser.get("/api/v1/settings/theme").json()["custom"] == {}
    assert 'data-theme="soft"' in _html_tag(browser.get("/").text)

    bad = browser.post(
        "/ui/settings/appearance",
        content="preset=light&use_custom=1&custom_fg=%23fefefe&custom_bg=%23ffffff",
        headers={"Content-Type": "application/x-www-form-urlencoded", "HX-Request": "true"},
    )
    assert bad.status_code == 200
    assert "hard to read" in bad.text and 'role="alert"' in bad.text
    assert browser.get("/api/v1/settings/theme").json()["preset"] == "soft"  # unchanged

    r = browser.post("/ui/settings/appearance/reset", headers={"HX-Request": "true"})
    assert r.status_code == 204
    after = browser.get("/api/v1/settings/theme").json()
    assert (after["preset"], after["custom"], after["font_size"]) == ("light", {}, "medium")


def test_theme_api_refuses_injection_and_needs_csrf(
    browser: TestClient, anon_client: TestClient
) -> None:
    r = browser.put(
        "/api/v1/settings/theme",
        json={"preset": "light", "custom": {"accent": "#000000;} body{display:none"}},
    )
    assert r.status_code == 400
    r = browser.put("/api/v1/settings/theme", json={"preset": '"><script>'})
    assert r.status_code == 400
    assert 'data-theme="light"' in _html_tag(browser.get("/").text)
    assert anon_client.put("/api/v1/settings/theme", json={"preset": "dark"}).status_code in (
        401,
        403,
    )


def test_appearance_page_lists_presets_and_marks_current(browser: TestClient) -> None:
    html = browser.get("/ui/settings/appearance").text
    for label in ("Light", "Soft", "Dark", "High contrast", "Match my computer"):
        assert label in html
    assert 'value="light" checked' in html
    assert 'href="/ui/settings/appearance"' in html  # top-bar link
