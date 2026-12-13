"""The About page, the app icon and the logo (T-UI-30)."""

from __future__ import annotations

from typing import Any

import pytest
from starlette.testclient import TestClient

from mailhub import __version__

pytestmark = pytest.mark.integration


def test_t_ui_30_about_page_shows_version_and_contact(app: Any, browser: TestClient) -> None:
    home = browser.get("/").text
    assert 'href="/ui/about"' in home
    assert '<link rel="icon" type="image/svg+xml" href="/static/img/icon.svg">' in home
    # The top-left brand is the icon, and pages are titled MailHub.
    assert (
        '<a class="brand" href="/" title="MailHub: inbox"><img src="/static/img/logo.svg"' in home
    )
    assert "<title>MailHub</title>" in home
    assert "<title>About · MailHub</title>" in browser.get("/ui/about").text
    html = browser.get("/ui/about").text
    assert f"Version {__version__}" in html
    assert 'href="mailto:hussein.abdallah@mcgill.ca"' in html
    assert 'src="/static/img/logo.svg"' in html
    for path in ("/static/img/logo.svg", "/static/img/icon.svg"):
        r = browser.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
        # Drawn as shapes: no fonts, scripts or outside links inside the pictures.
        assert "<text" not in r.text and "<script" not in r.text and "href=" not in r.text
