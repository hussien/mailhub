"""Browser journey (T-ACC-01, Microsoft 365): set the client ID on the accounts page, click
Sign in with Microsoft, pass a fake Microsoft authorize page that sends the browser back to
http://localhost:{port}/auth/microsoft/callback with a code, and land on the accounts page
(on 127.0.0.1) with the account listed and syncing over XOAUTH2 (GreenMail behind a proxy)."""

from __future__ import annotations

import http.server
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import uvicorn

from mailhub.config import Settings
from mailhub.domain.microsoft import MicrosoftServers
from mailhub.security.secrets import EncryptedFileSecretStore
from mailhub.web.app import create_app
from tests.e2e.conftest import TOKEN, _free_port
from tests.fixtures.mail import make_raw
from tests.fixtures.microsoft import FakeMicrosoft
from tests.greenmail import IMAP_PORT, SMTP_PORT, GreenMail
from tests.xoauth2_proxy import XOAuth2Proxy

pytestmark = pytest.mark.e2e
CID = "0a1b2c3d-1234-5678-9abc-0123456789ab"


class FakeAuthorize:
    """Microsoft's sign-in page, reduced to: redirect back with the next code and the state."""

    def __init__(self) -> None:
        self.code = ""
        self.hits: list[dict[str, list[str]]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                q = parse_qs(urlsplit(self.path).query)
                outer.hits.append(q)
                back = (
                    q["redirect_uri"][0]
                    + "?"
                    + urlencode({"code": outer.code, "state": q["state"][0], "session_state": "x"})
                )
                self.send_response(302)
                self.send_header("Location", back)
                self.end_headers()

            def log_message(self, *_: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/common/oauth2/v2.0/authorize"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


@dataclass
class MsApp:
    base_url: str
    port: int
    ms: FakeMicrosoft
    authorize: FakeAuthorize


@pytest.fixture
def ms_app(tmp_path: Path, greenmail: GreenMail) -> Iterator[MsApp]:
    imap = XOAuth2Proxy(IMAP_PORT, "imap").start()
    smtp = XOAuth2Proxy(SMTP_PORT, "smtp").start()
    authorize = FakeAuthorize()
    ms = FakeMicrosoft(authorize_url=authorize.url)
    port = _free_port()
    app = create_app(
        Settings(data_dir=tmp_path / "data", port=port, ms_client_id=""),
        secret_store=EncryptedFileSecretStore(tmp_path / "secrets"),
        session_token=TOKEN,
        microsoft=ms,
        microsoft_servers=MicrosoftServers(
            "127.0.0.1", imap.port, "none", "127.0.0.1", smtp.port, "none"
        ),
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("app server did not start")
        time.sleep(0.05)
    yield MsApp(f"http://127.0.0.1:{port}", port, ms, authorize)
    server.should_exit = True
    thread.join(15)
    app.state.mh.engine.dispose()
    authorize.stop()
    imap.stop()
    smtp.stop()


def test_t_acc_01_ms_sign_in_with_microsoft_in_the_browser(
    browser, ms_app: MsApp, greenmail
) -> None:  # type: ignore[no-untyped-def]
    box = greenmail.new_mailbox()
    greenmail.deliver(box.email, make_raw("Hello from the university", to=box.email))
    ms_app.authorize.code = ms_app.ms.add_user(box.email, box.login, box.password)

    context = browser.new_context()
    page = context.new_page()
    page.set_default_timeout(15_000)
    try:
        page.goto(f"{ms_app.base_url}/auth/launch?token={TOKEN}")
        page.goto(f"{ms_app.base_url}/ui/accounts")
        section = page.locator("#microsoft")
        assert section.locator("[data-redirect-uri]").inner_text() == (
            "http://localhost/auth/microsoft/callback"
        )
        # Picking the Outlook preset in the password form points to Microsoft sign-in.
        page.locator("select[name=preset]").select_option("outlook")
        page.locator("[data-outlook-hint]").wait_for(state="visible")  # Alpine shows it async

        section.locator("input[name=client_id]").fill(CID)
        section.get_by_role("button", name="Save").click()
        page.locator("#microsoft [data-ms-signin]").wait_for()
        # Sprint 5: Graph is the default connection; this journey covers IMAP/SMTP.
        section.locator("[data-ms-connection=imap]").check()
        page.locator("#microsoft [data-ms-signin]").click()

        page.wait_for_url(f"{ms_app.base_url}/ui/accounts?ms_added=*")
        assert (
            page.locator("[data-ms-message]")
            .inner_text()
            .startswith("Signed in with Microsoft and added")
        )
        card = page.locator(".account-card", has_text=box.email)
        card.wait_for()
        assert card.locator("[data-ms-reauth]").is_visible()
        hit = ms_app.authorize.hits[0]
        assert hit["client_id"] == [CID]
        assert hit["redirect_uri"] == [f"http://localhost:{ms_app.port}/auth/microsoft/callback"]

        # The account syncs over XOAUTH2: the message shows in the inbox.
        page.goto(f"{ms_app.base_url}/")
        page.get_by_text("Hello from the university").first.wait_for(timeout=30_000)
    finally:
        context.close()
