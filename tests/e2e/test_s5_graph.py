"""Browser journey (T-ACC-01, Microsoft Graph preset): the accounts page offers "Microsoft Graph
(recommended)" by default, lists the Graph permissions for the Entra registration, and signing
in through a fake Microsoft authorize page adds a Graph account that syncs from the fake Graph
API (no real Microsoft calls)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import uvicorn

from mailhub.config import Settings
from mailhub.security.secrets import EncryptedFileSecretStore
from mailhub.web.app import create_app
from tests.e2e.conftest import TOKEN, _free_port
from tests.e2e.test_s4_microsoft import FakeAuthorize
from tests.fakes.graph import GRAPH_HOST, FakeGraph
from tests.fakes.router import HostRouter
from tests.fixtures.mail import make_raw
from tests.fixtures.microsoft import FakeMicrosoft

pytestmark = pytest.mark.e2e
CID = "0a1b2c3d-1234-5678-9abc-0123456789ab"


@dataclass
class GraphApp:
    base_url: str
    ms: FakeMicrosoft
    graph: FakeGraph
    authorize: FakeAuthorize


@pytest.fixture
def graph_app(tmp_path: Path) -> Iterator[GraphApp]:
    authorize = FakeAuthorize()
    ms = FakeMicrosoft(authorize_url=authorize.url)
    graph = FakeGraph()
    port = _free_port()
    app = create_app(
        Settings(data_dir=tmp_path / "data", port=port, ms_client_id=CID),
        secret_store=EncryptedFileSecretStore(tmp_path / "secrets"),
        session_token=TOKEN,
        microsoft=ms,
        http_transport=HostRouter({GRAPH_HOST: graph}).transport,
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("app server did not start")
        time.sleep(0.05)
    yield GraphApp(f"http://127.0.0.1:{port}", ms, graph, authorize)
    server.should_exit = True
    thread.join(15)
    app.state.mh.engine.dispose()
    authorize.stop()


def test_t_acc_01_graph_sign_in_in_the_browser(browser, graph_app: GraphApp) -> None:  # type: ignore[no-untyped-def]
    user = graph_app.graph.add_user("student@uni.test")
    user.add_message(make_raw("Hello over Microsoft Graph", to=user.email))
    graph_app.authorize.code = graph_app.ms.add_user(user.email, user.email, user.token)

    context = browser.new_context()
    page = context.new_page()
    page.set_default_timeout(15_000)
    try:
        page.goto(f"{graph_app.base_url}/auth/launch?token={TOKEN}")
        page.goto(f"{graph_app.base_url}/ui/accounts")
        section = page.locator("#microsoft")
        assert section.locator("[data-ms-connection=graph]").is_checked()
        assert not section.locator("[data-ms-connection=imap]").is_checked()
        assert "Microsoft Graph (recommended)" in section.inner_text()
        perms = section.locator("[data-ms-permissions=graph]").text_content() or ""
        for p in ("Mail.ReadWrite", "Mail.Send", "Calendars.ReadWrite", "User.Read"):
            assert p in perms

        section.locator("[data-ms-signin]").click()
        page.wait_for_url(f"{graph_app.base_url}/ui/accounts?ms_added=*")
        assert (
            page.locator("[data-ms-message]")
            .inner_text()
            .startswith("Signed in with Microsoft and added")
        )
        card = page.locator(".account-card", has_text=user.email)
        card.wait_for()
        assert card.locator("[data-kind=graph]").is_visible()
        assert card.locator("[data-ms-reauth]").is_visible()
        assert graph_app.ms.begun[0]["scopes"][0].startswith("https://graph.microsoft.com/")

        page.goto(f"{graph_app.base_url}/")
        page.get_by_text("Hello over Microsoft Graph").first.wait_for(timeout=30_000)
    finally:
        context.close()
