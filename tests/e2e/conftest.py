"""E2E harness: the real app in a background uvicorn server, driven by Playwright (Chromium).

Locally, if Playwright's own Chromium is not installed, the system Chrome is used
(``MAILHUB_E2E_CHANNEL=chrome``). CI installs Playwright's Chromium.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from mailhub.config import Settings
from mailhub.security.secrets import EncryptedFileSecretStore
from mailhub.web.app import create_app
from tests.greenmail import GreenMail, start_greenmail

pytestmark = pytest.mark.e2e
TOKEN = "e2e-token-0123456789abcdef0123456789"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class LiveApp:
    app: FastAPI
    base_url: str
    settings: Settings

    @property
    def launch_url(self) -> str:
        return f"{self.base_url}/auth/launch?token={TOKEN}"


@pytest.fixture(scope="session")
def greenmail() -> Iterator[GreenMail]:
    yield from start_greenmail()


@pytest.fixture
def live_app_options() -> dict[str, Any]:
    """Extra ``create_app`` keyword arguments; a test module overrides this fixture (e.g.
    ``http_transport`` to route Gmail API calls to a fake)."""
    return {}


@pytest.fixture
def live_app_http_transport() -> httpx.AsyncBaseTransport | None:
    """Override in a test module to route the app's REST calls (Gmail API, Microsoft Graph)
    to in-process fakes, e.g. ``HostRouter(...).transport``. None: no API fakes."""
    return None


@pytest.fixture
def live_app(
    tmp_path: Path,
    live_app_options: dict[str, Any],
    live_app_http_transport: httpx.AsyncBaseTransport | None,
) -> Iterator[LiveApp]:
    options = dict(live_app_options)
    if live_app_http_transport is not None:
        options.setdefault("http_transport", live_app_http_transport)
    with run_live_app(tmp_path, **options) as live:
        yield live


@contextmanager
def run_live_app(
    tmp_path: Path,
    *,
    setup: Callable[[FastAPI], None] | None = None,
    **options: Any,
) -> Iterator[LiveApp]:
    """The app in a background server. ``options`` go to ``create_app`` (e.g.
    ``http_transport`` routes API calls to in-process fakes); ``setup`` runs on the app before
    the server starts."""
    port = _free_port()
    settings = Settings(data_dir=tmp_path / "data", port=port)
    app = create_app(
        settings,
        secret_store=EncryptedFileSecretStore(tmp_path / "secrets"),
        session_token=TOKEN,
        **options,
    )
    if setup is not None:
        setup(app)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("app server did not start")
        time.sleep(0.05)
    yield LiveApp(app, f"http://127.0.0.1:{port}", settings)
    server.should_exit = True
    thread.join(15)
    app.state.mh.engine.dispose()


@pytest.fixture(scope="session")
def browser():  # type: ignore[no-untyped-def]
    from playwright.sync_api import sync_playwright

    channel = os.environ.get("MAILHUB_E2E_CHANNEL") or None
    with sync_playwright() as pw:
        try:
            b = pw.chromium.launch(channel=channel)
        except Exception:
            if channel is not None:
                raise
            b = pw.chromium.launch(channel="chrome")  # system Chrome fallback
        yield b
        b.close()


@pytest.fixture
def page(browser, live_app: LiveApp):  # type: ignore[no-untyped-def]
    """A logged-in page on the app's home screen."""
    context = browser.new_context()
    p = context.new_page()
    p.set_default_timeout(10_000)
    p.goto(live_app.launch_url)
    yield p
    context.close()


def put_sending(live: LiveApp, **values: object) -> dict[str, object]:
    """Change the Sending settings through the API (e.g. ``undo_seconds=0`` in tests that wait
    for delivery; the feature itself stays on)."""
    import json
    import urllib.request

    req = urllib.request.Request(  # noqa: S310  (http://127.0.0.1 only)
        f"{live.base_url}/api/v1/settings/sending",
        data=json.dumps(values).encode(),
        method="PUT",
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310
        out: dict[str, object] = json.loads(r.read())
        return out
