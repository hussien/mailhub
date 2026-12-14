"""``mailhub --window`` / ``mailhub-desktop``: the server in a thread plus the desktop window."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from typing import TYPE_CHECKING

from mailhub.config import Settings
from mailhub.desktop.libcheck import explain_import_error, reexec_without_foreign_libs

if TYPE_CHECKING:
    from PySide6.QtGui import QIcon

MISSING_QT = (
    "The desktop window needs PySide6 (Qt WebEngine). Install it with:\n"
    "    uv sync --extra desktop\n"
    "then run `uv run mailhub --window` again. Browser mode (`uv run mailhub`) works without it."
)


def app_icon() -> QIcon:
    """mailhub's icon for its windows and the taskbar: the envelope M and house H (the favicon)
    at small sizes, the two-line MailHub logo from 48 px up."""
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QIcon

    from mailhub.web.templating import STATIC_DIR

    icon = QIcon()
    for size in (16, 24, 32):
        icon.addFile(str(STATIC_DIR / "img" / "icon.svg"), QSize(size, size))
    for size in (48, 64, 128, 256, 512):
        icon.addFile(str(STATIC_DIR / "img" / "logo.svg"), QSize(size, size))
    return icon


def run_window(settings: Settings, *, open_path: str = "/", show_splash: bool = True) -> int:
    reexec_without_foreign_libs()  # conda/snap libraries on LD_LIBRARY_PATH break Qt WebEngine
    try:
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        from mailhub.desktop.shell import DesktopShell
    except ImportError as exc:  # optional dependency, or a system library clash
        clash = explain_import_error(exc)
        if clash is not None:
            print(clash, file=sys.stderr)
            return 3
        print(MISSING_QT, file=sys.stderr)
        print(f"({exc})", file=sys.stderr)
        return 2

    from mailhub.desktop.server import ServerThread
    from mailhub.web.app import create_app

    qapp = QApplication.instance() or QApplication(sys.argv[:1])
    qapp.setApplicationName("mailhub")
    QApplication.setDesktopFileName("mailhub")  # matches the app menu entry's icon
    QApplication.setWindowIcon(app_icon())
    splash = None
    if show_splash:
        from mailhub.desktop.splash import SECONDS, Splash

        splash = Splash()
        splash.start()
        qapp.processEvents()

    app = create_app(settings)
    state = app.state.mh
    server = ServerThread(app, settings.host, settings.port)
    server.start()
    shell = DesktopShell(
        base_url=f"http://{settings.host}:{settings.port}",
        session_token=state.session_token,
        accounts=state.accounts,
        web=state.web,
        bus=state.bus,
        data_dir=settings.data_dir,
        profiles_root=settings.web_profiles_dir,
        chat=state.chat,
    )
    shell.open_launch(open_path)
    if splash is None:
        shell.show()
    else:
        # Once per launch: the logo spins while the window loads behind it, then the window.
        def reveal() -> None:
            splash.finish()
            shell.show()
            shell.raise_()
            shell.activateWindow()

        QTimer.singleShot(int(SECONDS * 1000), reveal)
    base = f"http://{settings.host}:{settings.port}"
    print(f"MailHub window open (server on {base}).")
    # The same MailHub in a browser tab at the same time (this computer only):
    print(f"Open it in a browser too: {base}/auth/launch?token={state.session_token}")
    try:
        code = qapp.exec()
    finally:
        shell.shutdown()
        qapp.processEvents()
        shell.deleteLater()
        qapp.processEvents()
        server.stop()
    return int(code)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mailhub-desktop", description="mailhub desktop window")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    sys.exit(run_window(Settings(port=args.port)))


if __name__ == "__main__":
    main()
