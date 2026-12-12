"""Start mailhub on 127.0.0.1 and open the browser with a one-time launch URL."""

from __future__ import annotations

import argparse
import threading
import webbrowser

import uvicorn

from mailhub.config import Settings
from mailhub.web.app import create_app


def main() -> None:
    parser = argparse.ArgumentParser(prog="mailhub")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    settings = Settings(port=args.port)
    app = create_app(settings)
    token = app.state.mh.session_token
    url = f"http://{settings.host}:{settings.port}/auth/launch?token={token}"
    print(f"mailhub running. Open: {url}")
    if not args.no_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning")


if __name__ == "__main__":
    main()
