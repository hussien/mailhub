"""Browser journey (T-ACC-01, Gmail): fill the Google setup form on the Accounts page, click
Sign in with Google, pass Google's consent page (a local fake page: the app's OAuth client points
there, so the browser never reaches Google; it redirects to the app's loopback callback with a
code), land on the
accounts page with the Gmail account listed, and see its mail in the unified inbox (synced
through the Gmail API fake)."""

from __future__ import annotations

import http.server
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import pytest

from mailhub.providers.google.oauth import GoogleOAuth
from tests.e2e.conftest import LiveApp
from tests.fakes.google import FakeGoogle
from tests.fakes.router import HostRouter
from tests.fixtures.mail import make_raw

pytestmark = pytest.mark.e2e
ADDRESS = "ada.lovelace@gmail.test"


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


class ConsentPage:
    """Google's consent page, reduced to: the fake decides, then redirects to the callback."""

    def __init__(self, google: FakeGoogle) -> None:
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                location = google.consent_redirect(f"{outer.url}?{urlsplit(self.path).query}")
                self.send_response(302)
                self.send_header("Location", location)
                self.end_headers()

            def log_message(self, *_: object) -> None:
                pass

        outer = self
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/o/oauth2/v2/auth"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


@pytest.fixture
def consent_page(google: FakeGoogle) -> Iterator[ConsentPage]:
    c = ConsentPage(google)
    yield c
    c.stop()


@pytest.fixture
def live_app_options(google: FakeGoogle, consent_page: ConsentPage) -> dict[str, Any]:
    router = HostRouter()
    google.install(router)
    oauth = GoogleOAuth(router.sync_transport, auth_url=consent_page.url)
    return {"http_transport": router.transport, "google_oauth": oauth}


def test_t_acc_01_gmail_sign_in_with_google_in_the_browser(
    page,  # type: ignore[no-untyped-def]
    live_app: LiveApp,
    google: FakeGoogle,
) -> None:
    client_id, secret = google.add_client()
    google.add_user(ADDRESS, "Ada Lovelace")
    now = datetime.now(UTC)
    google.insert(
        ADDRESS,
        make_raw("Analytical engine notes", to=ADDRESS, date=now),
        when=now - timedelta(hours=2),
    )
    google.next_user = ADDRESS

    page.goto(f"{live_app.base_url}/ui/accounts")
    section = page.locator("#google")
    section.locator("input[name=client_id]").fill(client_id)
    section.locator("input[name=client_secret]").fill(secret)
    section.get_by_role("button", name="Save").click()
    page.locator("#google [data-google-signin]").wait_for()
    assert secret not in page.content()
    page.locator("#google [data-google-signin]").click()

    page.wait_for_url(f"{live_app.base_url}/ui/accounts?g_added=*")
    assert (
        page.locator("[data-google-message]")
        .inner_text()
        .startswith("Signed in with Google and added")
    )
    card = page.locator(".account-card", has_text=ADDRESS)
    card.wait_for()
    assert card.locator("[data-google-reauth]").is_visible()
    assert card.locator("[data-kind=gmail]").is_visible()
    [consented] = google.consents
    assert consented["client_id"] == [client_id]
    assert consented["redirect_uri"] == [f"{live_app.base_url}/auth/google/callback"]

    page.goto(f"{live_app.base_url}/")
    page.get_by_text("Analytical engine notes").first.wait_for(timeout=30_000)
