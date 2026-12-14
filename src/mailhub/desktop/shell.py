"""The desktop window: mailhub in a Qt WebEngine view, and web accounts laid over it.

Outlook on the web refuses to be shown in a frame (X-Frame-Options / CSP frame-ancestors), so
each web account gets its own native browser view (``QWebEngineView``) with its own persistent
browser profile, placed exactly over the slot that ``/ui/web/{id}`` reserves in the mailhub page.

How the pieces talk:
- mailhub page -> window: a script injected into an isolated world of the mailhub page only
  (``bridge.js``) reports the slot's position through ``QWebChannel``. The page's own scripts
  cannot reach that world, and no channel is ever given to a web account page's own scripts.
- web account -> mailhub: the window receives the site's desktop notifications (the profile's
  notification presenter) and its page title, and reports them to the mailhub server's API like
  any client; the server applies the account's notification setting and pushes the badge and
  notification to the page over SSE, where they take the normal notification path.
- mail from web accounts (``collector.py``): for an account whose mail is collected, a second,
  hidden page of the site in the same profile reads the message fields the Outlook page itself
  loads, and the window posts them to the server as read-only copies.

mailhub never reads the site's passwords, cookies, tokens or storage. From the page the user
sees it reads only the page title (for an unread count such as "(3)") and the notifications the
site sends; from the hidden collector page, only message fields.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QFile,
    QIODevice,
    QObject,
    QRect,
    QStandardPaths,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import QCloseEvent, QDesktopServices, QIcon
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import (
    QWebEngineDownloadRequest,
    QWebEngineNotification,
    QWebEnginePage,
    QWebEnginePermission,
    QWebEngineProfile,
    QWebEngineScript,
    QWebEngineSettings,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QMainWindow,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from mailhub.domain.web_accounts import (
    belongs_to_site,
    is_loopback_host,
    may_notify,
    notification_origins,
    title_unread,
)
from mailhub.domain.web_mail import calendar_compose_prefix, collect_base
from mailhub.events import Event, EventBus
from mailhub.services.accounts import AccountService
from mailhub.services.chat_apps import ChatAppService
from mailhub.services.web_accounts import WebAccountService

if TYPE_CHECKING:
    from mailhub.desktop.chat import AskPermission, ChatAppView, ChooseShare
    from mailhub.desktop.collector import CollectorTimings, Poster, WebCollector

log = logging.getLogger(__name__)

BRIDGE_JS = Path(__file__).with_name("bridge.js")
NAV = QWebEnginePage.NavigationType
PERM = QWebEnginePermission.PermissionType


@dataclass(frozen=True)
class ShownNotification:
    """A notification the window showed for the mailhub page (kept for tests and the tray)."""

    title: str
    body: str


def _origin(url: QUrl | str) -> str:
    """scheme://host[:port], lower case."""
    p = urlsplit(url.toString() if isinstance(url, QUrl) else url)
    return f"{p.scheme}://{p.netloc}".lower()


def _downloads_dir() -> Path:
    loc = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    return Path(loc) if loc else Path.home() / "Downloads"


class _Delivery(QObject):
    """Hands an API answer back to the Qt thread (the signal is queued across threads)."""

    ready = Signal(object, object)

    def __init__(self) -> None:
        super().__init__()
        self.ready.connect(self._deliver)

    @Slot(object, object)
    def _deliver(self, done: Callable[[Any], None], result: Any) -> None:
        done(result)


class ApiClient:
    """Calls the mailhub server with the session token, off the UI thread."""

    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mailhub-shell-api")
        self._delivery = _Delivery()  # created on the Qt thread, so it delivers there
        self._closed = False

    def _call(self, method: str, path: str, body: dict[str, Any] | None) -> Any:
        """The JSON answer ({} when empty), or None when the call failed."""
        headers = {"Authorization": f"Bearer {self._token}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(  # noqa: S310 - our own loopback server, http only
            self.base_url + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
                raw = resp.read()
            return json.loads(raw) if raw.strip() else {}
        except Exception:  # the window must keep working when a report fails
            log.warning("mailhub API call %s %s failed", method, path, exc_info=True)
            return None

    def send(self, method: str, path: str, body: dict[str, Any]) -> None:
        if not self._closed:
            self._pool.submit(self._call, method, path, body)

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        done: Callable[[Any], None],
    ) -> None:
        """Call the server off the UI thread; ``done(answer)`` runs later on the Qt thread with
        the JSON answer ({} when empty) or None when the call failed."""
        if self._closed:
            return

        def run() -> None:
            result = self._call(method, path, body)
            if not self._closed:
                self._delivery.ready.emit(done, result)

        self._pool.submit(run)

    def close(self) -> None:
        self._closed = True
        self._pool.shutdown(wait=True)


class ShellBridge(QObject):
    """The only object the mailhub page's isolated-world script can call."""

    slotReported = Signal(str)

    @Slot(str)
    def report(self, payload: str) -> None:
        self.slotReported.emit(payload)


Opener = Callable[[QUrl], None]


class MailhubPage(QWebEnginePage):
    """mailhub's own page. Anything that leaves mailhub's origin opens in the system browser."""

    def __init__(
        self, profile: QWebEngineProfile, origin: str, opener: Opener, parent: QObject
    ) -> None:
        super().__init__(profile, parent)
        self._origin = origin
        self._open = opener

    def acceptNavigationRequest(self, url: QUrl | str, type: NAV, isMainFrame: bool) -> bool:
        u = QUrl(url)
        if _origin(u) == self._origin or u.scheme() in ("about", "data", "blob"):
            return True
        if isMainFrame or type == NAV.NavigationTypeLinkClicked:
            if u.scheme() in ("http", "https", "mailto"):
                self._open(u)
            return False
        return True

    def createWindow(self, type: QWebEnginePage.WebWindowType) -> QWebEnginePage:
        # New windows from mailhub (links in a mail) go to the system browser.
        return _ExternalOpener(self.profile(), self._open, self)


class _ExternalOpener(QWebEnginePage):
    """Catches the first URL of a new window, hands it to the system browser, and goes away."""

    def __init__(self, profile: QWebEngineProfile, opener: Opener, parent: QObject) -> None:
        super().__init__(profile, parent)
        self._open = opener
        self._done = False

    def acceptNavigationRequest(self, url: QUrl | str, type: NAV, isMainFrame: bool) -> bool:
        u = QUrl(url)
        if not self._done and u.scheme() in ("http", "https", "mailto"):
            self._open(u)
        if not self._done:
            self._done = True
            QTimer.singleShot(0, self.deleteLater)
        return False


class WebPage(QWebEnginePage):
    """A page of a web account (the overlay or one of its pop-ups)."""

    def __init__(self, account: WebAccountView, parent: QObject) -> None:
        super().__init__(account.profile, parent)
        self.account = account
        self.permissionRequested.connect(self._permission)
        self.windowCloseRequested.connect(self._close_requested)
        s = self.settings()
        s.setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanOpenWindows, True)
        s.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, False)
        s.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, False)

    def _allowed(self, u: QUrl) -> bool:
        scheme = u.scheme()
        if scheme == "https" or scheme in ("about", "blob"):
            return True
        return (
            scheme == "http"
            and self.account.shell.allow_loopback_http
            and is_loopback_host(u.host())
        )

    def acceptNavigationRequest(self, url: QUrl | str, type: NAV, isMainFrame: bool) -> bool:
        u = QUrl(url)
        if self._allowed(u):
            return True
        if u.scheme() == "mailto" and type == NAV.NavigationTypeLinkClicked:
            QDesktopServices.openUrl(u)
        log.info("blocked navigation to %s", u.scheme())
        return False

    def createWindow(self, type: QWebEnginePage.WebWindowType) -> QWebEnginePage:
        return self.account.new_popup().page_

    def _permission(self, permission: QWebEnginePermission) -> None:
        """Only notifications, and only for the account's own site; everything else is denied."""
        if permission.permissionType() == PERM.Notifications and may_notify(
            permission.origin().toString(), self.account.url
        ):
            permission.grant()
        else:
            permission.deny()

    def _close_requested(self) -> None:
        self.account.page_closed(self)


class PopupWindow(QMainWindow):
    """A pop-up of a web account (sign-in, attachment preview), in the account's profile.

    It is shown once its first address is known: pop-ups to the account's own site or (for
    Outlook) to Microsoft sign-in stay here; any other link goes to the system browser.
    """

    def __init__(self, account: WebAccountView) -> None:
        super().__init__(account.shell)
        self.account = account
        self.view = QWebEngineView(self)
        self.page_ = _PopupPage(account, self)
        self.view.setPage(self.page_)
        self.setCentralWidget(self.view)
        self.resize(520, 680)
        self.page_.titleChanged.connect(self.setWindowTitle)

    def closeEvent(self, event: QCloseEvent) -> None:
        self.account.popups = [p for p in self.account.popups if p is not self]
        super().closeEvent(event)
        self.deleteLater()


class _PopupPage(WebPage):
    def __init__(self, account: WebAccountView, window: PopupWindow) -> None:
        super().__init__(account, window)
        self.window_ = window
        self.decided = False

    def acceptNavigationRequest(self, url: QUrl | str, type: NAV, isMainFrame: bool) -> bool:
        u = QUrl(url)
        if isMainFrame and not self.decided and u.scheme() not in ("about", "blob"):
            self.decided = True
            if not (self._allowed(u) and belongs_to_site(u.toString(), self.account.url)):
                if u.scheme() in ("http", "https"):
                    self.account.shell.open_external(u)
                QTimer.singleShot(0, self.window_.close)
                return False
            self.window_.show()
        return super().acceptNavigationRequest(u, type, isMainFrame)

    def _close_requested(self) -> None:
        self.window_.close()


class WebAccountView:
    """One web account in the window: its profile, its overlay view and its pop-ups."""

    def __init__(self, shell: DesktopShell, account_id: int, url: str, email: str = "") -> None:
        self.shell = shell
        self.id = account_id
        self.url = url
        self.email = email
        self.origin = _origin(url)
        self.dir = shell.profiles_root / str(account_id)
        self.dir.mkdir(parents=True, exist_ok=True)
        p = QWebEngineProfile(f"mailhub-web-{account_id}", shell)
        p.setPersistentStoragePath(str(self.dir))
        p.setCachePath(str(self.dir / "cache"))
        # Cookies (also session cookies) are kept on disk, so the account stays signed in.
        p.setPersistentCookiesPolicy(
            QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies
        )
        p.setDownloadPath(str(_downloads_dir()))
        p.setNotificationPresenter(self._notification)
        p.downloadRequested.connect(self._download)
        for origin in notification_origins(url):
            p.queryPermission(QUrl(origin), PERM.Notifications).grant()
        # Present as the Chrome it is: some sites turn away browsers they do not recognize.
        p.setHttpUserAgent(re.sub(r"\s*QtWebEngine/\S+", "", p.httpUserAgent()))
        self.profile = p
        self.view = QWebEngineView(shell.container)
        self.page = WebPage(self, self.view)
        self.view.setPage(self.page)
        self.view.hide()
        self.page.titleChanged.connect(self._title)
        self.popups: list[PopupWindow] = []
        self._opened: str | None = None
        self._title_count: int | None = None
        self._notifications: list[QWebEngineNotification] = []
        self.view.load(QUrl(url))

    # -- pop-ups, downloads, notifications ---------------------------------------------------------

    def open_message(self, url: object) -> None:
        """Show one message of the site (from a read-only copy's "Reply or forward in Outlook").
        Only an address under the account's own mail pages is followed, once per request."""
        if not isinstance(url, str):
            self._opened = None  # the next request opens again, even the same message
            return
        if url == self._opened:
            return
        base = collect_base(self.url, allow_loopback_http=self.shell.allow_loopback_http)
        if base is None or not (
            url.startswith(base + "/") or url.startswith(calendar_compose_prefix(base))
        ):
            return
        self._opened = url
        self.view.load(QUrl(url))

    def new_popup(self) -> PopupWindow:
        w = PopupWindow(self)
        self.popups.append(w)
        return w

    def page_closed(self, page: QWebEnginePage) -> None:
        log.info("web account %s asked to close its main page; ignored", self.id)

    def _download(self, download: QWebEngineDownloadRequest) -> None:
        suggested = download.suggestedFileName() or "download"
        target = self.shell.choose_save_path(suggested, str(_downloads_dir() / suggested))
        if not target:
            download.cancel()
            return
        path = Path(target)
        download.setDownloadDirectory(str(path.parent))
        download.setDownloadFileName(path.name)
        download.accept()
        self.shell.downloads.append(path)

    def _notification(self, notification: QWebEngineNotification) -> None:
        notification.show()
        self._notifications = [*self._notifications[-9:], notification]  # keep them alive
        self.shell.api.send(
            "POST",
            f"/api/v1/web-accounts/{self.id}/notification",
            {"title": notification.title(), "body": notification.message()},
        )

    def _title(self, title: str) -> None:
        count = title_unread(title)
        if count != self._title_count:
            self._title_count = count
            self.shell.api.send(
                "PUT", f"/api/v1/web-accounts/{self.id}/title-unread", {"count": count}
            )

    # -- lifetime ----------------------------------------------------------------------------------

    def close(self) -> None:
        """Delete pages before their profile (Qt requires it), so cookies are written out."""
        for w in list(self.popups):
            w.close()
        self.popups.clear()
        self._notifications.clear()
        _delete_now(self.page, self.view)
        _delete_now(self.profile)


def _run_quietly(cmd: list[str]) -> None:
    subprocess.run(  # noqa: S603 - fixed program; the arguments are plain strings
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
        check=False,
    )


def _delete_now(*objects: QObject) -> None:
    """Delete Qt objects now, in order (pages must go before their profile)."""
    for o in objects:
        o.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class DesktopShell(QMainWindow):
    """mailhub's main window."""

    _busEvent = Signal(str, object)

    def __init__(
        self,
        *,
        base_url: str,
        session_token: str,
        accounts: AccountService,
        web: WebAccountService,
        bus: EventBus,
        data_dir: Path,
        profiles_root: Path,
        poster: Poster | None = None,
        collector_timings: CollectorTimings | None = None,
        chat: ChatAppService | None = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle("MailHub")
        self.resize(1280, 820)
        self.base_url = base_url.rstrip("/")
        self.origin = _origin(self.base_url)
        self._token = session_token
        self._accounts = accounts
        self._web = web
        self.allow_loopback_http = web.allow_loopback_http
        self.profiles_root = profiles_root
        self.api = ApiClient(self.base_url, session_token)
        # Calls of the mail collector to the server (tests put their own in its place).
        self.poster: Poster = poster or self.api.request
        self.collector_timings = collector_timings
        self.accounts: dict[int, WebAccountView] = {}
        self.collectors: dict[int, WebCollector] = {}
        self._closing = False
        self.current: int | None = None
        self.shown: list[ShownNotification] = []
        self.downloads: list[Path] = []
        self.external_opened: list[str] = []
        self.choose_save_path: Callable[[str, str], str | None] = self._ask_save_path
        self.open_external: Callable[[QUrl], None] = self._open_external
        # Chat apps (the Chats tab): Teams, Zoom, Meet and the user's own.
        from mailhub.desktop.chat import ask_permission_dialog, choose_share_dialog

        self._chat = chat
        self.chat_root = data_dir / "desktop" / "chat"
        self.chat_apps: dict[int, ChatAppView] = {}
        self.current_chat: int | None = None
        self.ask_permission: AskPermission = ask_permission_dialog(self)
        self.choose_share: ChooseShare = choose_share_dialog(self)

        self.container = QWidget(self)
        self.setCentralWidget(self.container)
        app_profile_dir = data_dir / "desktop" / "app"
        app_profile_dir.mkdir(parents=True, exist_ok=True)
        self.app_profile = QWebEngineProfile("mailhub-app", self)
        self.app_profile.setPersistentStoragePath(str(app_profile_dir))
        self.app_profile.setCachePath(str(app_profile_dir / "cache"))
        self.app_profile.setNotificationPresenter(self._mailhub_notification)
        self.app_profile.queryPermission(QUrl(self.origin), PERM.Notifications).grant()
        self.view = QWebEngineView(self.container)
        layout = QVBoxLayout(self.container)  # the overlays are children outside the layout
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.view)
        self.page = MailhubPage(
            self.app_profile, self.origin, lambda u: self.open_external(u), self.view
        )
        self.view.setPage(self.page)
        self.bridge = ShellBridge(self)
        self.bridge.slotReported.connect(self._on_slot)
        self.channel = QWebChannel(self)
        self.channel.registerObject("mailhubShell", self.bridge)
        self.page.setWebChannel(self.channel, QWebEngineScript.ScriptWorldId.ApplicationWorld)
        self.page.scripts().insert(self._bridge_script())
        self.page.loadStarted.connect(self._hide_all)
        self.page.titleChanged.connect(lambda t: self.setWindowTitle(t or "MailHub"))

        self.tray: QSystemTrayIcon | None = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            icon = QApplication.windowIcon()
            if icon.isNull():
                icon = QIcon.fromTheme("mail-unread")
            self.tray = QSystemTrayIcon(icon, self)
            self.tray.setToolTip("MailHub")
            self.tray.messageClicked.connect(self._tray_clicked)
            self.tray.show()
        self._last_notification: QWebEngineNotification | None = None

        self._prune_profiles()
        if chat is not None:
            from mailhub.desktop.chat import prune_profiles

            prune_profiles(self.chat_root, {a.id for a in chat.list()})
        accounts.desktop_attached = True
        self._busEvent.connect(self._on_bus)
        self._unsubscribe = bus.subscribe(self._bus_listener)
        self.fetch_collect_targets()

    # -- setup -------------------------------------------------------------------------------------

    def _bridge_script(self) -> QWebEngineScript:
        f = QFile(":/qtwebchannel/qwebchannel.js")
        if not f.open(QIODevice.OpenModeFlag.ReadOnly):
            raise RuntimeError("Qt WebChannel's qwebchannel.js is missing")
        channel_js = bytes(f.readAll().data()).decode("utf-8")
        f.close()
        bridge_js = BRIDGE_JS.read_text("utf-8").replace("__MAILHUB_ORIGIN__", self.origin)
        script = QWebEngineScript()
        script.setName("mailhub-shell-bridge")
        script.setSourceCode(channel_js + "\n" + bridge_js)
        script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentReady)
        script.setWorldId(QWebEngineScript.ScriptWorldId.ApplicationWorld)
        script.setRunsOnSubFrames(False)
        return script

    def _prune_profiles(self) -> None:
        """Delete browser profiles of web accounts removed while the window was not open."""
        if not self.profiles_root.is_dir():
            return
        keep = {str(w.id) for w in self._web.list()}
        for d in self.profiles_root.iterdir():
            if d.is_dir() and d.name not in keep:
                shutil.rmtree(d, ignore_errors=True)

    def open_launch(self, launch_path: str = "/") -> None:
        token = urllib.parse.quote(self._token)
        self.view.load(QUrl(f"{self.base_url}/auth/launch?token={token}"))
        if launch_path != "/":
            self.page.loadFinished.connect(self._after_launch(launch_path))

    def _after_launch(self, path: str) -> Callable[[bool], None]:
        def go(_: bool) -> None:
            self.page.loadFinished.disconnect(go)
            self.view.load(QUrl(self.base_url + path))

        return go

    # -- placing the overlay -----------------------------------------------------------------------

    def account_view(self, account_id: int) -> WebAccountView | None:
        """The account's browser view, created on first use (None if it is not a web account)."""
        if account_id in self.accounts:
            return self.accounts[account_id]
        try:
            w = self._web.get(account_id)
        except Exception:
            return None
        av = WebAccountView(self, account_id, w.url, w.email)
        self.accounts[account_id] = av
        return av

    @Slot(str)
    def _on_slot(self, payload: str) -> None:
        try:
            msg = json.loads(payload)
            if msg.get("chat") is not None:
                self._show_chat(int(msg["chat"]), msg)
                return
            account = msg.get("account")
            account_id = int(account) if account is not None else None
        except (ValueError, TypeError, AttributeError, KeyError):
            return
        if account_id is None:
            self._hide_all()
            return
        av = self.account_view(account_id)
        if av is None:
            self._hide_all()
            return
        for other in self.accounts.values():
            if other is not av:
                other.view.hide()
        for chat in self.chat_apps.values():
            chat.view.hide()
        self.current_chat = None
        av.view.setGeometry(self._slot_rect(msg))
        av.view.show()
        av.view.raise_()
        self.current = account_id
        av.open_message(msg.get("open"))

    def _slot_rect(self, msg: dict[str, Any]) -> QRect:
        z = self.view.zoomFactor()
        top_left = self.view.mapTo(self.container, self.view.rect().topLeft())
        return QRect(
            top_left.x() + round(float(msg["x"]) * z),
            top_left.y() + round(float(msg["y"]) * z),
            round(float(msg["w"]) * z),
            round(float(msg["h"]) * z),
        )

    def chat_view(self, app_id: int) -> ChatAppView | None:
        """The chat app's browser view, created on first use (None if there is no such app)."""
        if app_id in self.chat_apps:
            return self.chat_apps[app_id]
        if self._chat is None:
            return None
        try:
            a = self._chat.get(app_id)
        except Exception:
            return None
        from mailhub.desktop.chat import ChatAppView

        view = ChatAppView(self, app_id, a.name, a.url, a.preset, self.chat_root)
        self.chat_apps[app_id] = view
        return view

    def _show_chat(self, app_id: int, msg: dict[str, Any]) -> None:
        chat = self.chat_view(app_id)
        if chat is None:
            self._hide_all()
            return
        rect = self._slot_rect(msg)
        for av in self.accounts.values():
            av.view.hide()
        for other in self.chat_apps.values():
            if other is not chat:
                other.view.hide()
        self.current = None
        chat.view.setGeometry(rect)
        chat.view.show()
        chat.view.raise_()
        self.current_chat = app_id

    def _hide_all(self) -> None:
        for av in self.accounts.values():
            av.view.hide()
        for chat in self.chat_apps.values():
            chat.view.hide()  # still loaded: a call goes on while another page is shown
        self.current = None
        self.current_chat = None

    # -- notifications -----------------------------------------------------------------------------

    def _mailhub_notification(self, notification: QWebEngineNotification) -> None:
        """A notification from the mailhub page (new mail, or forwarded from a web account)."""
        shown = ShownNotification(notification.title(), notification.message())
        self.shown.append(shown)
        notification.show()
        self._last_notification = notification
        self.present(shown)

    def present(self, shown: ShownNotification) -> None:
        """Show a desktop notification: the freedesktop notification service on Linux (via
        notify-send), otherwise the system tray (Windows, macOS notification centre)."""
        notify_send = shutil.which("notify-send") if sys.platform.startswith("linux") else None
        if notify_send:
            cmd = [notify_send, "--app-name=mailhub", "--", shown.title, shown.body]
            threading.Thread(target=_run_quietly, args=(cmd,), daemon=True).start()
        elif self.tray is not None:
            self.tray.showMessage(shown.title, shown.body)

    def _tray_clicked(self) -> None:
        self.showNormal()
        self.activateWindow()
        if self._last_notification is not None:
            self._last_notification.click()

    def _ask_save_path(self, suggested: str, default_path: str) -> str | None:
        path, _ = QFileDialog.getSaveFileName(self, "Save file", default_path)
        return path or None

    def _open_external(self, url: QUrl) -> None:
        self.external_opened.append(url.toString())
        QDesktopServices.openUrl(url)

    # -- collecting mail from web accounts ---------------------------------------------------------

    def fetch_collect_targets(self) -> None:
        """Ask the server which web accounts' mail is collected, and start or stop collectors."""
        if not self._closing:
            self.poster("GET", "/api/v1/web-accounts/collect-targets", None, self._on_targets)

    def _on_targets(self, answer: Any) -> None:
        if self._closing or answer is None:
            return
        from mailhub.desktop.collect_plan import parse_targets
        from mailhub.desktop.collector import WebCollector

        wanted: dict[int, float] = {}
        for target in parse_targets(answer):
            av = self.account_view(target.id)
            if av is None:
                continue
            # Only the account's own mail pages, whatever the answer says.
            base = collect_base(av.url, allow_loopback_http=self.allow_loopback_http)
            if base is None:
                continue
            if base != target.base:
                log.warning("web account %s: collect base differs; using its own", target.id)
            wanted[target.id] = target.interval
            c = self.collectors.get(target.id)
            if c is None or c.base != base:
                if c is not None:
                    c.stop()
                self.collectors[target.id] = WebCollector(
                    av, base, target.interval, self.poster, timings=self.collector_timings
                )
            else:
                c.set_interval(target.interval)
        for aid in [a for a in self.collectors if a not in wanted]:
            self.collectors.pop(aid).stop()

    def refresh_collection(self, account_id: int | None = None) -> None:
        for aid, c in self.collectors.items():
            if account_id is None or aid == account_id:
                c.refresh()

    def _stop_collector(self, account_id: int) -> None:
        c = self.collectors.pop(account_id, None)
        if c is not None:
            c.stop()

    # -- bus events (account removal, collection) --------------------------------------------------

    def _bus_listener(self, event: Event) -> None:  # runs on the server thread
        if event.kind == "account.removed" and event.data.get("web"):
            self._busEvent.emit(event.kind, int(event.data["account_id"]))
        elif event.kind == "web.accounts":
            self._busEvent.emit(event.kind, None)
        elif event.kind == "web.refresh":
            aid = event.data.get("account_id")
            self._busEvent.emit(event.kind, aid if isinstance(aid, int) else None)
        elif (event.kind == "web.fetch" and isinstance(event.data.get("account_id"), int)) or (
            event.kind == "chat.apps" and isinstance(event.data.get("app_id"), int)
        ):
            self._busEvent.emit(event.kind, dict(event.data))

    @Slot(str, object)
    def _on_bus(self, kind: str, account_id: Any) -> None:
        if self._closing:
            return
        if kind == "chat.apps" and isinstance(account_id, dict):
            self._chat_changed(int(account_id["app_id"]), bool(account_id.get("removed")))
            return
        if kind == "web.fetch" and isinstance(account_id, dict):
            # The reader opened a copy whose text is not here: get that message now.
            c = self.collectors.get(int(account_id["account_id"]))
            if c is not None:
                c.fetch_now(account_id)
            return
        if kind == "account.removed" and account_id is not None:
            self.drop_account(account_id)
        elif kind == "web.accounts":
            self.fetch_collect_targets()
        elif kind == "web.refresh":
            self.refresh_collection(account_id)

    def _chat_changed(self, app_id: int, removed: bool) -> None:
        """An app was changed (a new address loads now) or removed (its view and its browser
        profile, with its sign-in, are deleted)."""
        view = self.chat_apps.get(app_id)
        if removed:
            if view is not None:
                self.chat_apps.pop(app_id)
                if self.current_chat == app_id:
                    self.current_chat = None
                view.close(delete_profile=True)
            else:
                shutil.rmtree(self.chat_root / str(app_id), ignore_errors=True)
            return
        if view is None or self._chat is None:
            return
        try:
            a = self._chat.get(app_id)
        except Exception:
            return
        view.set_url(a.name, a.url, a.preset)

    def drop_account(self, account_id: int) -> None:
        """Close a removed account's views and delete its browser profile from disk."""
        self._stop_collector(account_id)  # its page goes before the profile
        av = self.accounts.pop(account_id, None)
        path = self.profiles_root / str(account_id)
        if av is None:
            shutil.rmtree(path, ignore_errors=True)
            return
        av.profile.destroyed.connect(
            lambda: QTimer.singleShot(500, lambda: shutil.rmtree(path, True))
        )
        av.close()

    def shutdown(self) -> None:
        """Close every browser view and profile (pages first) so cookies are written out."""
        self._unsubscribe()
        self._closing = True
        self._accounts.desktop_attached = False
        for aid in list(self.collectors):
            self._stop_collector(aid)  # pages before profiles
        for av in self.accounts.values():
            av.close()
        self.accounts.clear()
        for chat in self.chat_apps.values():
            chat.close()
        self.chat_apps.clear()
        _delete_now(self.page, self.view)
        _delete_now(self.app_profile)
        if self.tray is not None:
            self.tray.hide()
        self.api.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        for av in self.accounts.values():
            for w in list(av.popups):
                w.close()
        for chat in self.chat_apps.values():
            for p in list(chat.popups):
                p.close()
        super().closeEvent(event)
