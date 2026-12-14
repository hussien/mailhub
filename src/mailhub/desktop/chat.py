"""Chat apps in the desktop window: Teams, Zoom, Google Meet or any other web app, each in its
own browser view and persistent browser profile, laid over the slot ``/ui/chat/{id}`` reserves.

Like web accounts (``shell.py``), MailHub never reads the app's password, cookies, tokens or
storage: it reads only the page title (for an unread count) and the notifications the app sends.

Calls need more than mail does:
- camera, microphone and screen sharing are allowed only for the app's own site, and only after
  the user said yes once (the answer "Allow" is remembered in the app's profile folder, so a
  meeting does not ask every time; "Don't allow" asks again next time);
- the screen or window to share is the user's choice;
- the app's pop-ups to its own site or to sign-in stay in MailHub (meeting windows, sign-in);
  other links open in the system browser;
- the views stay loaded when another tab is shown, so a call goes on while you read mail.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QAbstractItemModel, QModelIndex, QObject, QStandardPaths, QTimer, QUrl
from PySide6.QtGui import QCloseEvent
from PySide6.QtWebEngineCore import (
    QWebEngineDesktopMediaRequest,
    QWebEngineDownloadRequest,
    QWebEngineNotification,
    QWebEnginePage,
    QWebEnginePermission,
    QWebEngineProfile,
    QWebEngineSettings,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QMainWindow, QWidget

from mailhub.domain.chat_apps import belongs_to_app, may_use_media
from mailhub.domain.web_accounts import is_loopback_host, title_unread

if TYPE_CHECKING:
    from mailhub.desktop.shell import DesktopShell

log = logging.getLogger(__name__)

NAV = QWebEnginePage.NavigationType
PERM = QWebEnginePermission.PermissionType
ATTR = QWebEngineSettings.WebAttribute

# What each permission is called when the user is asked.
ASKED: dict[PERM, str] = {
    PERM.MediaAudioCapture: "use your microphone",
    PERM.MediaVideoCapture: "use your camera",
    PERM.MediaAudioVideoCapture: "use your camera and microphone",
    PERM.DesktopVideoCapture: "share your screen",
    PERM.DesktopAudioVideoCapture: "share your screen and its sound",
    PERM.ClipboardReadWrite: "read and write the clipboard",
}
ALLOWED_FILE = "mailhub-allowed.json"

AskPermission = Callable[[str, str, str], bool]  # (app name, origin, what) -> allowed
ChooseShare = Callable[[list[str], list[str]], tuple[str, int] | None]  # ("screen"|"window", i)


def _origin(url: QUrl) -> str:
    return f"{url.scheme()}://{url.authority()}".lower()


def _downloads_dir() -> Path:
    loc = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    return Path(loc) if loc else Path.home() / "Downloads"


class ChatPage(QWebEnginePage):
    """A page of a chat app (its main view or one of its pop-ups)."""

    def __init__(self, app: ChatAppView, parent: QObject) -> None:
        super().__init__(app.profile, parent)
        self.app = app
        self.permissionRequested.connect(app.permission)
        self.desktopMediaRequested.connect(app.choose_share)
        self.windowCloseRequested.connect(self._close_requested)
        s = self.settings()
        s.setAttribute(ATTR.JavascriptCanOpenWindows, True)
        s.setAttribute(ATTR.ScreenCaptureEnabled, True)
        s.setAttribute(ATTR.PlaybackRequiresUserGesture, False)  # ringing for incoming calls
        s.setAttribute(ATTR.JavascriptCanAccessClipboard, True)
        s.setAttribute(ATTR.JavascriptCanPaste, True)
        s.setAttribute(ATTR.LocalContentCanAccessFileUrls, False)
        s.setAttribute(ATTR.LocalContentCanAccessRemoteUrls, False)

    def allowed(self, u: QUrl) -> bool:
        scheme = u.scheme()
        if scheme == "https" or scheme in ("about", "blob", "data"):
            return True
        return (
            scheme == "http" and self.app.shell.allow_loopback_http and is_loopback_host(u.host())
        )

    def acceptNavigationRequest(self, url: QUrl | str, type: NAV, isMainFrame: bool) -> bool:
        u = QUrl(url)
        if self.allowed(u):
            return True
        # mailto:, msteams:, zoommtg: and the like: hand them to the system.
        if type == NAV.NavigationTypeLinkClicked and u.scheme() not in ("file", "javascript"):
            self.app.shell.open_external(u)
        log.info("chat app %s: blocked navigation to %s", self.app.id, u.scheme())
        return False

    def createWindow(self, type: QWebEnginePage.WebWindowType) -> QWebEnginePage:
        return self.app.new_popup().page_

    def _close_requested(self) -> None:
        log.info("chat app %s asked to close its main page; ignored", self.app.id)


class ChatPopup(QMainWindow):
    """A pop-up of a chat app (sign-in, a meeting window), in the app's profile. Shown once its
    first address is known and belongs to the app or its sign-in; other links go to the system
    browser."""

    def __init__(self, app: ChatAppView) -> None:
        super().__init__(app.shell)
        self.app = app
        self.view = QWebEngineView(self)
        self.page_ = _PopupPage(app, self)
        self.view.setPage(self.page_)
        self.setCentralWidget(self.view)
        self.resize(900, 680)
        self.page_.titleChanged.connect(self.setWindowTitle)

    def closeEvent(self, event: QCloseEvent) -> None:
        self.app.popups = [p for p in self.app.popups if p is not self]
        super().closeEvent(event)
        self.deleteLater()


class _PopupPage(ChatPage):
    def __init__(self, app: ChatAppView, window: ChatPopup) -> None:
        super().__init__(app, window)
        self.window_ = window
        self.decided = False

    def acceptNavigationRequest(self, url: QUrl | str, type: NAV, isMainFrame: bool) -> bool:
        u = QUrl(url)
        if isMainFrame and not self.decided and u.scheme() not in ("about", "blob"):
            self.decided = True
            if not (
                self.allowed(u) and belongs_to_app(u.toString(), self.app.url, self.app.preset)
            ):
                if u.scheme() in ("http", "https"):
                    self.app.shell.open_external(u)
                QTimer.singleShot(0, self.window_.close)
                return False
            self.window_.show()
        return super().acceptNavigationRequest(u, type, isMainFrame)

    def _close_requested(self) -> None:
        self.window_.close()


class ChatAppView:
    """One chat app in the window: its profile, its view over the slot, and its pop-ups."""

    def __init__(
        self, shell: DesktopShell, app_id: int, name: str, url: str, preset: str, root: Path
    ) -> None:
        self.shell = shell
        self.id = app_id
        self.name = name
        self.url = url
        self.preset = preset
        self.dir = root / str(app_id)
        self.dir.mkdir(parents=True, exist_ok=True)
        p = QWebEngineProfile(f"mailhub-chat-{app_id}", shell)
        p.setPersistentStoragePath(str(self.dir))
        p.setCachePath(str(self.dir / "cache"))
        p.setPersistentCookiesPolicy(
            QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies
        )
        p.setDownloadPath(str(_downloads_dir()))
        p.setNotificationPresenter(self._notification)
        p.downloadRequested.connect(self._download)
        # Present as the Chrome it is: Teams, Zoom and Meet turn away browsers they do not know.
        p.setHttpUserAgent(re.sub(r"\s*QtWebEngine/\S+", "", p.httpUserAgent()))
        self.profile = p
        self.view = QWebEngineView(shell.container)
        self.page = ChatPage(self, self.view)
        self.view.setPage(self.page)
        self.view.hide()
        self.page.titleChanged.connect(self._title)
        self.popups: list[ChatPopup] = []
        self._title_count: int | None = None
        self._notifications: list[QWebEngineNotification] = []
        self.view.load(QUrl(url))

    # -- address changes -----------------------------------------------------------------------

    def set_url(self, name: str, url: str, preset: str) -> None:
        """The app was changed on the manage page: a new address loads now."""
        self.name = name
        self.preset = preset
        if url != self.url:
            self.url = url
            self.view.load(QUrl(url))

    # -- camera, microphone, screen sharing, notifications --------------------------------------

    def _allowed_file(self) -> Path:
        return self.dir / ALLOWED_FILE

    def _remembered(self) -> set[str]:
        try:
            data = json.loads(self._allowed_file().read_text("utf-8"))
        except (OSError, ValueError):
            return set()
        return {str(x) for x in data} if isinstance(data, list) else set()

    def _remember(self, key: str) -> None:
        keys = self._remembered() | {key}
        try:
            self._allowed_file().write_text(json.dumps(sorted(keys)), "utf-8")
        except OSError:
            log.warning("chat app %s: could not remember a permission", self.id, exc_info=True)

    def permission(self, permission: QWebEnginePermission) -> None:
        """Notifications: granted to the app's own site. Camera, microphone, screen sharing and
        the clipboard: the app's own site, after the user allowed it once. Everything else, and
        every other site, is denied."""
        kind = permission.permissionType()
        origin = permission.origin().toString()
        if not may_use_media(origin, self.url, self.preset):
            permission.deny()
            return
        if kind == PERM.Notifications:
            permission.grant()
            return
        what = ASKED.get(kind)
        if what is None:
            permission.deny()
            return
        site = _origin(QUrl(origin))
        key = f"{site} {kind.name}"
        if key in self._remembered() or self.shell.ask_permission(self.name, site, what):
            self._remember(key)
            permission.grant()
        else:
            permission.deny()
            # Qt would keep the refusal for the site; "Don't allow" is for this time only.
            QTimer.singleShot(500, permission.reset)

    def choose_share(self, request: QWebEngineDesktopMediaRequest) -> None:
        """The app wants to share a screen or a window: the user picks which (or cancels)."""
        screens_model = request.screensModel()
        windows_model = request.windowsModel()

        def names(model: QAbstractItemModel) -> list[str]:
            rows = model.rowCount(QModelIndex())
            return [str(model.data(model.index(i, 0)) or f"#{i + 1}") for i in range(rows)]

        screens, windows = names(screens_model), names(windows_model)
        choice = self.shell.choose_share(screens, windows)
        if choice is None:
            request.cancel()
        elif choice[0] == "window" and 0 <= choice[1] < len(windows):
            request.selectWindow(windows_model.index(choice[1], 0))
        elif choice[0] == "screen" and 0 <= choice[1] < len(screens):
            request.selectScreen(screens_model.index(choice[1], 0))
        else:
            request.cancel()

    def _notification(self, notification: QWebEngineNotification) -> None:
        notification.show()
        self._notifications = [*self._notifications[-9:], notification]  # keep them alive
        self.shell.api.send(
            "POST",
            f"/api/v1/chat-apps/{self.id}/notification",
            {"title": notification.title(), "body": notification.message()},
        )

    def _title(self, title: str) -> None:
        count = title_unread(title)
        if count != self._title_count:
            self._title_count = count
            self.shell.api.send(
                "PUT", f"/api/v1/chat-apps/{self.id}/title-unread", {"count": count}
            )

    # -- pop-ups and downloads -----------------------------------------------------------------

    def new_popup(self) -> ChatPopup:
        w = ChatPopup(self)
        self.popups.append(w)
        return w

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

    # -- lifetime ------------------------------------------------------------------------------

    def close(self, delete_profile: bool = False) -> None:
        """Delete pages before their profile (Qt requires it), so cookies are written out;
        with ``delete_profile`` (the app was removed) its folder goes too."""
        from mailhub.desktop.shell import _delete_now

        for w in list(self.popups):
            w.close()
        self.popups.clear()
        self._notifications.clear()
        if delete_profile:
            path = self.dir
            self.profile.destroyed.connect(
                lambda: QTimer.singleShot(500, lambda: shutil.rmtree(path, True))
            )
        _delete_now(self.page, self.view)
        _delete_now(self.profile)


def prune_profiles(root: Path, keep: set[int]) -> None:
    """Delete the browser profiles of chat apps removed while the window was not open."""
    if not root.is_dir():
        return
    for d in root.iterdir():
        if d.is_dir() and d.name not in {str(k) for k in keep}:
            shutil.rmtree(d, ignore_errors=True)


def ask_permission_dialog(parent: QWidget) -> AskPermission:
    """Asks with a dialog: "Microsoft Teams (https://teams.microsoft.com) wants to use your
    camera and microphone." Allow / Don't allow."""
    from PySide6.QtWidgets import QMessageBox

    def ask(name: str, origin: str, what: str) -> bool:
        box = QMessageBox(parent)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(f"{name}: allow?")
        box.setText(f"{name} wants to {what}.")
        box.setInformativeText(f"Site: {origin}\nMailHub remembers “Allow” for this app.")
        allow = box.addButton("Allow", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Don't allow", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        return box.clickedButton() is allow

    return ask


def choose_share_dialog(parent: QWidget) -> ChooseShare:
    """Asks which screen or window to share."""
    from PySide6.QtWidgets import QInputDialog

    def choose(screens: list[str], windows: list[str]) -> tuple[str, int] | None:
        items = [f"Screen: {s}" for s in screens] + [f"Window: {w}" for w in windows]
        if not items:
            return None
        item, ok = QInputDialog.getItem(
            parent, "Share", "What do you want to share?", items, 0, False
        )
        if not ok or item not in items:
            return None
        i = items.index(item)
        return ("screen", i) if i < len(screens) else ("window", i - len(screens))

    return choose
