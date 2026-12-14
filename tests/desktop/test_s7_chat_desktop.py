"""The Chats tab in the desktop window: chat apps (Teams, Zoom, Meet or any other web app) in
their own browser views, against the fake site (T-CHAT-13..18)."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QUrl

from tests.desktop.conftest import Desktop, assert_covers, pump, run_js, wait_until

pytestmark = pytest.mark.desktop


def _chat_slot(d: Desktop) -> tuple[int, int, int, int]:
    r = run_js(
        d.win.page,
        "(() => { const r = document.getElementById('chat-app').getBoundingClientRect();"
        " return [r.left, r.top, r.width, r.height].map(Math.round).join(','); })()",
    )
    x, y, w, h = (int(v) for v in str(r).split(","))
    return x, y, w, h


def _no_built_in(d: Desktop) -> None:
    """The built-in apps (Teams, Zoom, Meet) need the internet: the tests use the fake site."""
    for a in d.state.chat.list():
        d.state.chat.remove(a.id)


def _badge(d: Desktop, app_id: int) -> str:
    return str(
        run_js(
            d.win.page,
            f"(document.querySelector('[data-chat-unread-for=\"{app_id}\"]') || {{}})"
            ".textContent || ''",
        )
    ).strip()


def test_t_chat_13_app_opens_in_the_main_pane(desktop: Desktop) -> None:
    from PySide6.QtCore import QRect

    _no_built_in(desktop)
    a = desktop.add_chat("Team chat")
    desktop.open_window()
    # The Chats tab is in the top bar; it opens the first app (none opened before).
    run_js(desktop.win.page, "document.querySelector('[data-chat-tab]').click()")
    wait_until(lambda: desktop.win.current_chat is not None, 20, "a chat app")
    view = desktop.click_chat(a)
    assert view.view.isVisible()
    x, y, w, h = _chat_slot(desktop)
    z = desktop.win.view.zoomFactor()
    assert_covers(
        view.view.geometry(), QRect(round(x * z), round(y * z), round(w * z), round(h * z))
    )
    # The left pane stays visible next to it (the overlay starts right of the sidebar).
    side = run_js(
        desktop.win.page,
        "Math.round(document.querySelector('.sidebar').getBoundingClientRect().right)",
    )
    assert view.view.geometry().x() >= int(side) - 3
    # Its own profile: its own cookie, not the mailhub page's; it looks like Chrome.
    assert run_js(view.page, "cookieValue()")
    assert "fake_session" not in str(run_js(desktop.win.page, "document.cookie"))
    assert "QtWebEngine" not in run_js(view.page, "navigator.userAgent")
    assert (desktop.settings.data_dir / "desktop" / "chat" / str(a)).is_dir()
    # The browser-mode card is hidden in the window.
    assert (
        run_js(
            desktop.win.page,
            "getComputedStyle(document.querySelector('[data-web-fallback]')).display",
        )
        == "none"
    )


def test_t_chat_14_switching_keeps_the_call_going(desktop: Desktop) -> None:
    _no_built_in(desktop)
    a = desktop.add_chat("Team chat")
    b = desktop.add_chat("Meetings")
    desktop.open_window()
    first = desktop.click_chat(a)
    run_js(first.page, "window.inCall = 42")
    second = desktop.click_chat(b)
    assert second.view.isVisible() and not first.view.isVisible()
    # To the inbox: every chat view is hidden but stays loaded.
    run_js(desktop.win.page, "document.querySelector('.brand').click()")
    wait_until(lambda: not second.view.isVisible(), 10, "chat hidden")
    desktop.wait_page_ready()
    assert desktop.win.current_chat is None
    again = desktop.click_chat(a)
    assert again is first and run_js(first.page, "window.inCall") == 42
    # The Chats tab now opens the app used last.
    desktop.go("/")
    run_js(desktop.win.page, "document.querySelector('[data-chat-tab]').click()")
    wait_until(lambda: desktop.win.current_chat == a, 20, "the app used last")


def test_t_chat_15_camera_and_microphone_asked_once(desktop: Desktop) -> None:
    a = desktop.add_chat("Team chat")
    shell = desktop.open_window()
    asked: list[tuple[str, str, str]] = []
    answers = [False, True]
    shell.ask_permission = lambda name, origin, what: (
        asked.append((name, origin, what)) or answers.pop(0)
    )
    view = desktop.click_chat(a)

    def call() -> str:
        run_js(view.page, "askMedia()")
        wait_until(lambda: run_js(view.page, "window.mediaResult"), 15, "the call's answer")
        return str(run_js(view.page, "window.mediaResult"))

    # "Don't allow": the call gets no microphone, and the next try asks again.
    assert call().startswith("denied:")
    assert asked == [("Team chat", desktop.fake.base_url, "use your microphone")]
    pump(1.0)
    # "Allow": granted (the test machine's fake microphone) and remembered, so later calls,
    # also after a reload, do not ask.
    assert call() == "granted"
    loaded: list[bool] = []
    view.page.loadFinished.connect(loaded.append)
    view.page.triggerAction(view.page.WebAction.Reload)
    wait_until(lambda: loaded, 15, "reloaded")
    assert call() == "granted"
    assert len(asked) == 2
    allowed = (view.dir / "mailhub-allowed.json").read_text("utf-8")
    assert "MediaAudioCapture" in allowed


def test_t_chat_16_notifications_and_badges(desktop: Desktop) -> None:
    a = desktop.add_chat("Team chat")
    b = desktop.add_chat("Meetings", "?unread=3")
    desktop.open_window()
    view = desktop.click_chat(a)
    run_js(view.page, "notify('Alice', 'Are you joining?'); 1")
    wait_until(lambda: desktop.win.shown, 15, "a MailHub notification")
    assert desktop.win.shown[-1].title == "Team chat: Alice"
    assert desktop.win.shown[-1].body == "Are you joining?"
    # The title count of the other app shows as its badge in the left pane.
    desktop.click_chat(b)
    wait_until(lambda: _badge(desktop, b) == "3", 15, "badge 3")
    wait_until(lambda: _badge(desktop, a) == "1", 15, "badge 1")


def test_t_chat_17_popups_external_links_and_address_change(desktop: Desktop) -> None:
    a = desktop.add_chat("Team chat")
    shell = desktop.open_window()
    view = desktop.click_chat(a)
    # Its own pop-up (sign-in, a meeting window) opens in MailHub with its cookies.
    run_js(view.page, "openPopup()")
    wait_until(lambda: view.popups and view.popups[0].isVisible(), 15, "the pop-up")
    # A link to another site goes to the system browser.
    shell.open_external = lambda u: shell.external_opened.append(u.toString())
    run_js(view.page, "document.getElementById('ext').click()")
    wait_until(lambda: shell.external_opened, 15, "the external link")
    assert shell.external_opened[-1] == "https://example.org/elsewhere"
    # A new address on the manage page loads right away.
    desktop.state.chat.update(a, url=f"{desktop.fake.base_url}/mail/?unread=7")
    wait_until(lambda: "unread=7" in view.page.url().toString(), 15, "the new address")


def test_t_chat_18_removing_deletes_the_sign_in(desktop: Desktop) -> None:
    _no_built_in(desktop)
    a = desktop.add_chat("Team chat")
    gone_before = desktop.add_chat("Old app")
    old_dir: Path = desktop.settings.data_dir / "desktop" / "chat" / str(gone_before)
    old_dir.mkdir(parents=True)
    desktop.state.chat.remove(gone_before)  # removed while the window was closed
    desktop.open_window()
    assert not old_dir.exists()
    view = desktop.click_chat(a)
    path = view.dir
    assert path.is_dir()
    desktop.state.chat.remove(a)
    wait_until(lambda: a not in desktop.win.chat_apps, 10, "the view closed")
    wait_until(lambda: not path.exists(), 10, "the profile deleted")
    pump(0.2)
    desktop.win.view.load(QUrl(f"{desktop.base_url}/ui/chat"))
    wait_until(lambda: "/ui/chat/" in desktop.win.page.url().toString(), 20, "the Chats tab")
