"""Start mailhub on 127.0.0.1 and open the browser with a one-time launch URL.

``--window`` opens mailhub's own desktop window instead (Qt WebEngine, optional dependency),
which can also show web accounts such as Outlook on the web.
"""

from __future__ import annotations

import argparse
import sys
import threading
import webbrowser

import uvicorn

from mailhub.config import Settings
from mailhub.web.app import create_app


def main() -> None:
    parser = argparse.ArgumentParser(prog="mailhub")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--window",
        action="store_true",
        help="open mailhub's desktop window (needs the desktop extra: uv sync --extra desktop)",
    )
    parser.add_argument(
        "--no-splash", action="store_true", help="desktop window: skip the logo at start"
    )
    parser.add_argument(
        "--install-launcher",
        action="store_true",
        help="Linux: add MailHub (desktop window) to your app menu, with its icon",
    )
    args = parser.parse_args()

    if args.install_launcher:
        from mailhub.desktop.launcher import install

        done = install()
        print(f"MailHub is in your app menu now ({done.entry}).")
        print("Open it from there, or pin it to your dock or desktop.")
        return

    settings = Settings(port=args.port)
    if args.window:
        from mailhub.desktop.app import run_window

        sys.exit(run_window(settings, show_splash=not args.no_splash))
    app = create_app(settings)
    token = app.state.mh.session_token
    url = f"http://{settings.host}:{settings.port}/auth/launch?token={token}"
    print(f"mailhub running. Open: {url}")
    if not args.no_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning")


if __name__ == "__main__":
    main()
