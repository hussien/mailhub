"""Desktop window with web accounts (Outlook on the web), against a fake Outlook site that
refuses framing (T-WEB-*)."""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QPoint

from tests.desktop.conftest import (
    TOKEN,
    Desktop,
    assert_covers,
    pump,
    run_js,
    wait_until,
)
from tests.desktop.fake_outlook import FakeOutlookServer

pytestmark = pytest.mark.desktop


def _badge(d: Desktop, account_id: int) -> str:
    return str(
        run_js(
            d.win.page,
            f"(document.querySelector('[data-web-account-id=\"{account_id}\"] .unread') || {{}})"
            ".textContent || ''",
        )
    ).strip()


def test_t_web_10_overlay_covers_slot_and_shows_unframeable_site(desktop: Desktop) -> None:
    wid = desktop.add_web("Concordia")
    desktop.open_window()
    # The sidebar lists the web account like any account, with a "web" marker.
    entry = run_js(
        desktop.win.page,
        f"document.querySelector('[data-web-account-id=\"{wid}\"]').textContent",
    )
    assert "Concordia" in entry and "web" in entry
    av = desktop.click_web_account(wid)
    assert av.view.isVisible()
    assert_covers(av.view.geometry(), desktop.slot_rect())
    # The slot spans both main columns: from the sidebar's edge to the window's right edge.
    assert av.view.geometry().right() >= desktop.win.container.width() - 3
    # The fake site really sends the anti-framing headers, so this is not an iframe.
    assert "/mail/" in desktop.fake.requests
    with urllib.request.urlopen(desktop.fake.base_url + "/mail/") as r:  # noqa: S310
        assert r.headers["X-Frame-Options"] == "DENY"
        assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert run_js(av.page, "document.getElementById('cookie').textContent")
    assert "QtWebEngine" not in run_js(av.page, "navigator.userAgent")
    # The browser-mode card is hidden in the window; the page knows it is in the shell.
    assert (
        run_js(
            desktop.win.page,
            "getComputedStyle(document.querySelector('[data-web-fallback]')).display",
        )
        == "none"
    )


def test_t_web_11_overlay_follows_divider_and_window(desktop: Desktop) -> None:
    wid = desktop.add_web("Concordia")
    desktop.open_window(1200, 800)
    av = desktop.click_web_account(wid)
    before = av.view.geometry()
    # Drag the sidebar divider 120px to the right (grab it left of the overlay's edge).
    y = before.y() + 200
    desktop.drag(QPoint(before.x() - 3, y), QPoint(before.x() + 117, y))
    wait_until(lambda: av.view.geometry().x() >= before.x() + 100, 10, "overlay to move")
    assert_covers(av.view.geometry(), desktop.slot_rect())
    # Window resize.
    desktop.win.resize(1000, 700)
    wait_until(
        lambda: (
            abs(av.view.geometry().height() - desktop.slot_rect().height()) <= 3
            and av.view.geometry().right() <= 1000
        ),
        10,
        "overlay to follow the window",
    )
    assert_covers(av.view.geometry(), desktop.slot_rect())


def test_t_web_12_overlay_hidden_elsewhere_and_kept_alive(desktop: Desktop) -> None:
    wid = desktop.add_web("Concordia")
    desktop.open_window()
    av = desktop.click_web_account(wid)
    run_js(av.page, "window.keepMe = 42")
    run_js(desktop.win.page, "document.querySelector('.brand').click()")  # back to the inbox
    wait_until(lambda: not av.view.isVisible(), 10, "overlay hidden")
    desktop.wait_page_ready()
    pump(0.5)
    assert not av.view.isVisible() and desktop.win.current is None
    # Back again: the same page, state kept (not reloaded).
    again = desktop.click_web_account(wid)
    assert again is av and run_js(av.page, "window.keepMe") == 42


def test_t_web_13_accounts_have_separate_cookies(desktop: Desktop) -> None:
    a = desktop.add_web("Concordia")
    b = desktop.add_web("McGill")
    desktop.open_window()
    ca = run_js(desktop.click_web_account(a).page, "cookieValue()")
    pa = desktop.settings.web_profiles_dir / str(a)
    cb = run_js(desktop.click_web_account(b).page, "cookieValue()")
    assert ca and cb and ca != cb
    assert not desktop.win.accounts[a].view.isVisible()
    assert pa.is_dir() and (desktop.settings.web_profiles_dir / str(b)).is_dir()
    # The mailhub page's own profile has none of them.
    assert "fake_session" not in str(run_js(desktop.win.page, "document.cookie"))


def test_t_web_14_notification_reaches_mailhub_and_badge(desktop: Desktop) -> None:
    wid = desktop.add_web("Concordia")
    quiet = desktop.add_web("McGill")
    desktop.state.accounts.update(quiet, notifications=False)
    desktop.open_window()
    av = desktop.click_web_account(wid)
    run_js(av.page, "notify('New message', 'From Alice: Hello'); 1")
    wait_until(lambda: desktop.win.shown, 15, "a mailhub notification")
    assert desktop.win.shown[-1].title == "Concordia: New message"
    assert desktop.win.shown[-1].body == "From Alice: Hello"
    wait_until(lambda: _badge(desktop, wid) == "1", 10, "badge 1")
    # Notifications off for the account: no desktop notification, but the badge still counts.
    av2 = desktop.click_web_account(quiet)
    n = len(desktop.win.shown)
    run_js(av2.page, "notify('Quiet', 'shh'); 1")
    wait_until(lambda: desktop.state.web.badge(quiet) == 1, 10, "quiet badge")
    pump(1.0)
    assert len(desktop.win.shown) == n
    # Opening the account clears its badge.
    desktop.click_web_account(wid)
    wait_until(lambda: desktop.state.web.badge(wid) == 0, 10, "badge cleared")
    wait_until(lambda: _badge(desktop, wid) == "", 10, "badge cleared in the sidebar")


def test_t_web_15_title_count_is_the_badge(desktop: Desktop) -> None:
    wid = desktop.add_web("Concordia", "?unread=7")
    desktop.open_window()
    desktop.click_web_account(wid)
    wait_until(lambda: desktop.state.web.badge(wid) == 7, 10, "title count")
    desktop.go("/")
    wait_until(lambda: _badge(desktop, wid) == "7", 10, "badge 7 in the sidebar")


def test_t_web_16_popups_share_the_profile_external_links_leave(desktop: Desktop) -> None:
    wid = desktop.add_web("Concordia")
    desktop.open_window()
    opened: list[str] = []
    desktop.win.open_external = lambda url: opened.append(url.toString())
    av = desktop.click_web_account(wid)
    cookie = run_js(av.page, "cookieValue()")
    assert run_js(av.page, "openPopup()") is True
    popup = wait_until(lambda: av.popups and av.popups[0], 10, "pop-up")
    wait_until(lambda: popup.isVisible() and not popup.page_.isLoading(), 15, "pop-up shown")
    wait_until(lambda: run_js(popup.page_, "window.popupCookie || ''") == cookie, 10, "cookie")
    # A plain external link that opens a new window goes to the system browser.
    run_js(av.page, "document.getElementById('ext').click(); 1")
    wait_until(lambda: opened, 10, "external link handed to the system browser")
    assert opened == ["https://example.org/elsewhere"]
    pump(0.5)
    assert [p for p in av.popups if p.isVisible()] == [popup]


def test_t_web_17_other_permissions_denied_and_downloads_ask(
    desktop: Desktop, tmp_path: Path
) -> None:
    wid = desktop.add_web("Concordia")
    desktop.open_window()
    av = desktop.click_web_account(wid)
    result: list[Any] = []
    av.page.runJavaScript("askLocation().then((r) => { window.locResult = r; })", 0, result.append)
    wait_until(lambda: run_js(av.page, "window.locResult || ''"), 10, "geolocation answer")
    assert str(run_js(av.page, "window.locResult")).startswith("denied")
    asked: list[str] = []

    def choose(suggested: str, default: str) -> str:
        asked.append(suggested)
        return str(tmp_path / "saved-report.txt")

    desktop.win.choose_save_path = choose
    run_js(av.page, "document.getElementById('dl').click(); 1")
    wait_until(lambda: (tmp_path / "saved-report.txt").exists(), 15, "download saved")
    assert asked == ["report.txt"]
    assert (tmp_path / "saved-report.txt").read_text() == "fake attachment\n"


def test_t_web_18_links_out_of_mailhub_go_to_the_system_browser(desktop: Desktop) -> None:
    desktop.open_window()
    opened: list[str] = []
    desktop.win.open_external = lambda url: opened.append(url.toString())
    run_js(desktop.win.page, "window.open('https://example.org/new-window'); 1")
    wait_until(lambda: opened, 10, "new window to the system browser")
    run_js(desktop.win.page, "location.assign('https://example.org/elsewhere'); 1")
    wait_until(lambda: len(opened) == 2, 10, "navigation to the system browser")
    assert opened == ["https://example.org/new-window", "https://example.org/elsewhere"]
    pump(0.5)
    assert desktop.win.page.url().toString().startswith(desktop.base_url)


def test_t_web_18_no_bridge_in_pages(desktop: Desktop) -> None:
    wid = desktop.add_web("Concordia")
    desktop.open_window()
    av = desktop.click_web_account(wid)
    # The mailhub page's own scripts cannot see the shell channel (isolated world only).
    assert run_js(desktop.win.page, "typeof qt") == "undefined"
    assert run_js(desktop.win.page, "typeof QWebChannel") == "undefined"
    # The web account's pages get no channel at all, in any world.
    assert run_js(av.page, "typeof qt") == "undefined"
    assert av.page.webChannel() is None


def test_t_web_19_removal_deletes_the_profile(desktop: Desktop) -> None:
    wid = desktop.add_web("Concordia")
    desktop.open_window()
    desktop.click_web_account(wid)
    profile = desktop.settings.web_profiles_dir / str(wid)
    assert profile.is_dir()
    req = urllib.request.Request(  # noqa: S310
        f"{desktop.base_url}/api/v1/accounts/{wid}",
        method="DELETE",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    with urllib.request.urlopen(req) as r:  # noqa: S310
        assert r.status == 204
    wait_until(lambda: wid not in desktop.win.accounts, 10, "account view closed")
    wait_until(lambda: not profile.exists(), 15, "profile deleted")


RESTART_SCRIPT = """
import json, sys
from pathlib import Path
from tests.desktop.conftest import make_desktop, run_js
from PySide6.QtWidgets import QApplication

app = QApplication(["mailhub-restart"])
tmp, port, account = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
class Fake:
    base_url = f"http://127.0.0.1:{port}"
    requests = []
d = make_desktop(tmp, Fake())
if account == "new":
    wid = d.add_web("Concordia")
else:
    wid = int(account)
d.open_window()
av = d.click_web_account(wid)
print(json.dumps({"id": wid, "cookie": run_js(av.page, "cookieValue()")}))
d.close_window()
d.server.stop()
d.app.state.mh.engine.dispose()
"""


def test_t_web_20_cookies_survive_a_restart(
    qapp: Any, tmp_path: Path, fake: FakeOutlookServer
) -> None:
    """Two separate runs of the window (separate processes, like quitting and starting again)."""
    port = fake.server_address[1]
    root = Path(__file__).resolve().parents[2]

    def run(account: str) -> dict[str, Any]:
        out = subprocess.run(  # noqa: S603
            [sys.executable, "-c", RESTART_SCRIPT, str(tmp_path), str(port), account],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        lines = [ln for ln in out.stdout.splitlines() if ln.startswith("{")]
        assert out.returncode == 0 and lines, out.stderr[-3000:]
        return dict(json.loads(lines[-1]))

    first = run("new")
    second = run(str(first["id"]))
    assert first["cookie"] and second["cookie"] == first["cookie"]
    assert fake.requests.count("/mail/") >= 2


def test_t_ui_31_window_icon_loads(qapp: Any) -> None:
    from mailhub.desktop.app import app_icon

    icon = app_icon()
    assert not icon.isNull()
    for size in (16, 32, 256):
        assert not icon.pixmap(size, size).isNull()


def test_t_ui_33_splash_shows_logo_and_spins(qapp: Any) -> None:
    from PySide6.QtGui import QColor

    from mailhub.desktop.splash import SIZE, Splash

    splash = Splash()
    try:
        splash.start()
        assert splash.isVisible() and splash.timer.isActive()
        before = splash.angle
        wait_until(lambda: splash.angle != before, 5, "the circle turning")
        img = splash.grab().toImage()
        assert img.width() >= SIZE
        pixels = [QColor(img.pixel(x, y)) for x in range(0, SIZE, 2) for y in range(0, SIZE, 2)]
        assert any(c.name() == "#14325c" for c in pixels)  # the logo's navy box
        orange = [c for c in pixels if c.red() > 230 and 140 < c.green() < 175 and c.blue() < 40]
        assert orange  # the spinning circle
        splash.finish()
        assert not splash.isVisible() and not splash.timer.isActive()
    finally:
        splash.deleteLater()
