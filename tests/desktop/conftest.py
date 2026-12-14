"""Desktop window tests: the real mailhub server in a thread, the Qt WebEngine window, and a
fake Outlook on the web (``fake_outlook.py``). Headless: ``QT_QPA_PLATFORM=offscreen``.

Skipped when PySide6 / Qt WebEngine cannot load (no PySide6, or system libraries missing:
see README, "Desktop window", for the Ubuntu packages).
"""

from __future__ import annotations

import json
import os
import socket
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# A fake camera and microphone, so chat apps' calls can be tested (the permission is still asked).
os.environ.setdefault(
    "QTWEBENGINE_CHROMIUM_FLAGS",
    "--no-sandbox --disable-gpu --use-fake-device-for-media-stream",
)
os.environ.setdefault("QT_LOGGING_RULES", "qt.webenginecontext.debug=false;qt.rhi.*=false")

if os.environ.get("MAILHUB_REQUIRE_DESKTOP") == "1":  # the CI desktop job: never skip
    import PySide6.QtWebEngineWidgets  # noqa: F401
    from PySide6 import QtWidgets
else:
    # exc_type=ImportError: a missing system library (e.g. libEGL.so.1 on a bare CI runner)
    # raises ImportError, not ModuleNotFoundError, and must skip too.
    QtWidgets = pytest.importorskip(
        "PySide6.QtWidgets", reason="PySide6 / Qt not loadable", exc_type=ImportError
    )
    pytest.importorskip(
        "PySide6.QtWebEngineWidgets", reason="Qt WebEngine not loadable", exc_type=ImportError
    )

from PySide6.QtCore import QPoint, QRect, Qt, QUrl
from PySide6.QtTest import QTest
from PySide6.QtWebEngineCore import QWebEnginePage

from mailhub.config import Settings
from mailhub.desktop.chat import ChatAppView
from mailhub.desktop.server import ServerThread
from mailhub.desktop.shell import DesktopShell, WebAccountView
from mailhub.security.secrets import EncryptedFileSecretStore
from mailhub.web.app import create_app
from tests.desktop.fake_outlook import FakeOutlookServer, fake_outlook

pytestmark = pytest.mark.desktop
TOKEN = "desktop-token-0123456789abcdef0123456789"


@pytest.fixture(scope="session")
def qapp() -> Any:
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(["mailhub-tests"])
    return app


def pump(seconds: float = 0.1) -> None:
    app = QtWidgets.QApplication.instance()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)


def wait_until(pred: Callable[[], Any], timeout: float = 20.0, what: str = "condition") -> Any:
    app = QtWidgets.QApplication.instance()
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        value = pred()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


def run_js(page: QWebEnginePage, code: str, world: int = 0) -> Any:
    """Run JavaScript in the page (main world by default) and wait for its result."""
    out: list[Any] = []
    page.runJavaScript(code, world, out.append)
    wait_until(lambda: out, 10, f"JS result of {code!r}")
    return out[0]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class Desktop:
    """A running mailhub server and its desktop window."""

    settings: Settings
    app: Any
    server: ServerThread
    fake: FakeOutlookServer
    shell: DesktopShell | None = None
    loads: list[bool] = field(default_factory=list)

    @property
    def state(self) -> Any:
        return self.app.state.mh

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.settings.port}"

    def add_web(self, name: str, query: str = "", **kw: Any) -> int:
        url = f"{self.fake.base_url}/mail/{query}"
        added = self.state.web.add(
            name=name, email=f"{name.lower()}@uni.example", preset="custom", url=url, **kw
        )
        return int(added.id)

    def open_window(self, width: int = 1200, height: int = 800, **shell_kw: Any) -> DesktopShell:
        shell = DesktopShell(
            base_url=self.base_url,
            session_token=TOKEN,
            accounts=self.state.accounts,
            web=self.state.web,
            bus=self.state.bus,
            data_dir=self.settings.data_dir,
            profiles_root=self.settings.web_profiles_dir,
            chat=self.state.chat,
            **shell_kw,
        )
        shell.resize(width, height)
        shell.show()
        shell.page.loadFinished.connect(self.loads.append)
        self.loads.clear()
        shell.open_launch()
        self.shell = shell
        wait_until(lambda: self.loads and self.loads[-1], 30, "the mailhub page")
        self.wait_page_ready()
        return shell

    def wait_page_ready(self) -> None:
        wait_until(
            lambda: run_js(self.win.page, "document.readyState") == "complete", 20, "page ready"
        )
        wait_until(
            lambda: run_js(self.win.page, "!!document.querySelector('.picker')"), 20, "picker"
        )

    @property
    def win(self) -> DesktopShell:
        assert self.shell is not None
        return self.shell

    def close_window(self) -> None:
        if self.shell is None:
            return
        self.shell.close()
        self.shell.shutdown()
        self.shell.deleteLater()
        self.shell = None
        pump(1.0)

    def click_web_account(self, account_id: int) -> WebAccountView:
        self.loads.clear()
        run_js(self.win.page, f"document.querySelector('[data-web-link=\"{account_id}\"]').click()")
        wait_until(lambda: self.win.current == account_id, 20, "the web account overlay")
        av = self.win.accounts[account_id]
        wait_until(
            lambda: (
                av.page.url().toString().startswith(self.fake.base_url)
                and not av.page.isLoading()
                and run_js(av.page, "document.readyState") == "complete"
            ),
            20,
            "the fake site in the overlay",
        )
        return av

    def add_chat(self, name: str, query: str = "") -> int:
        return int(self.state.chat.add(name=name, url=f"{self.fake.base_url}/mail/{query}"))

    def click_chat(self, app_id: int) -> ChatAppView:
        """Open the Chats tab's app from the left pane, and wait for its site in the overlay."""
        if not run_js(self.win.page, f"!!document.querySelector('[data-chat-link=\"{app_id}\"]')"):
            self.loads.clear()
            self.win.view.load(QUrl(f"{self.base_url}/ui/chat/{app_id}"))
            wait_until(lambda: self.loads and self.loads[-1], 20, "the chat page")
        else:
            self.loads.clear()
            run_js(
                self.win.page, f"document.querySelector('[data-chat-link=\"{app_id}\"]').click()"
            )
        wait_until(lambda: self.win.current_chat == app_id, 20, "the chat app overlay")
        view = self.win.chat_apps[app_id]
        wait_until(
            lambda: (
                view.page.url().toString().startswith(self.fake.base_url)
                and not view.page.isLoading()
                and run_js(view.page, "document.readyState") == "complete"
            ),
            20,
            "the fake site in the chat overlay",
        )
        return view

    def go(self, path: str) -> None:
        self.loads.clear()
        self.win.view.load(QUrl(f"{self.base_url}{path}"))
        wait_until(lambda: self.loads and self.loads[-1], 20, f"page {path}")
        self.wait_page_ready()

    def slot_rect(self) -> QRect:
        r = json.loads(
            run_js(
                self.win.page,
                "(() => { const r = document.getElementById('web-account').getBoundingClientRect();"
                " return JSON.stringify([r.left, r.top, r.width, r.height]); })()",
            )
        )
        z = self.win.view.zoomFactor()
        return QRect(round(r[0] * z), round(r[1] * z), round(r[2] * z), round(r[3] * z))

    def drag(self, start: QPoint, end: QPoint) -> None:
        """A real mouse drag on the mailhub page (not covered by an overlay at ``start``)."""
        target = self.win.view.focusProxy()
        QTest.mousePress(target, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
        steps = 8
        for i in range(1, steps + 1):
            p = start + (end - start) * (i / steps)
            QTest.mouseMove(target, p)
            pump(0.03)
        QTest.mouseRelease(target, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)
        pump(0.3)


def assert_covers(overlay: QRect, slot: QRect, tolerance: int = 3) -> None:
    for name, a, b in (
        ("x", overlay.x(), slot.x()),
        ("y", overlay.y(), slot.y()),
        ("width", overlay.width(), slot.width()),
        ("height", overlay.height(), slot.height()),
    ):
        assert abs(a - b) <= tolerance, f"overlay {name} {a} != slot {name} {b}"


def make_desktop(tmp_path: Path, fake: FakeOutlookServer) -> Desktop:
    port = _free_port()
    settings = Settings(data_dir=tmp_path / "data", port=port, web_allow_loopback_http=True)
    app = create_app(
        settings,
        secret_store=EncryptedFileSecretStore(tmp_path / "secrets"),
        session_token=TOKEN,
        start_sync=False,
    )
    server = ServerThread(app, "127.0.0.1", port)
    server.start()
    return Desktop(settings, app, server, fake)


@pytest.fixture
def fake() -> Iterator[FakeOutlookServer]:
    with fake_outlook() as server:
        yield server


@pytest.fixture
def desktop(qapp: Any, tmp_path: Path, fake: FakeOutlookServer) -> Iterator[Desktop]:
    d = make_desktop(tmp_path, fake)
    try:
        yield d
    finally:
        d.close_window()
        d.server.stop()
        d.app.state.mh.engine.dispose()
