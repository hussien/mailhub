"""Sign in with Microsoft (T-ACC-01, Microsoft 365 / Outlook.com over OAuth), end to end in
the app with a fake Microsoft identity platform and GreenMail behind an XOAUTH2 proxy:

start -> Microsoft -> callback on localhost -> account added (auth=xoauth2, token cache only in
the SecretStore) -> IMAP and SMTP tested with XOAUTH2; admin-consent and other refusals shown
as guidance with nothing stored; bad, expired and reused states refused; refresh failure ->
needs re-auth -> signing in again updates the same account; localhost accepted only on the
callback; CSRF still enforced elsewhere.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import text

from mailhub.clock import FakeClock
from mailhub.config import Settings
from mailhub.domain.errors import AuthExpired, Rejected, ValidationError
from mailhub.domain.microsoft import MicrosoftServers
from mailhub.providers.base import OutgoingMessage
from mailhub.providers.imap_smtp.adapter import ImapSmtpProvider, check_connection
from mailhub.security.secrets import EncryptedFileSecretStore
from mailhub.storage.models import Account, AccountState
from mailhub.web.app import create_app
from mailhub.web.security import CSRF_COOKIE
from tests.conftest import PORT, TOKEN
from tests.fixtures.mail import make_raw
from tests.fixtures.microsoft import FakeMicrosoft
from tests.greenmail import IMAP_PORT, SMTP_PORT, GreenMail, Mailbox
from tests.xoauth2_proxy import XOAuth2Proxy

pytestmark = pytest.mark.integration
CID = "0a1b2c3d-1234-5678-9abc-0123456789ab"
APP = f"http://127.0.0.1:{PORT}"
CALLBACK = f"http://localhost:{PORT}"


@pytest.fixture
def proxies() -> Iterator[tuple[XOAuth2Proxy, XOAuth2Proxy]]:
    imap = XOAuth2Proxy(IMAP_PORT, "imap").start()
    smtp = XOAuth2Proxy(SMTP_PORT, "smtp").start()
    yield imap, smtp
    imap.stop()
    smtp.stop()


@dataclass
class Env:
    app: object
    ms: FakeMicrosoft
    store: EncryptedFileSecretStore
    clock: FakeClock
    browser: httpx.AsyncClient
    callback: httpx.AsyncClient
    imap: XOAuth2Proxy
    smtp: XOAuth2Proxy
    greenmail: GreenMail

    @property
    def mh(self):  # type: ignore[no-untyped-def]
        return self.app.state.mh  # type: ignore[attr-defined]

    def rows(self) -> list[Account]:
        with self.mh.sessions() as s:
            return list(s.query(Account).order_by(Account.id).all())

    def db_dump(self) -> str:
        """Every value of every table, as text (to prove no token is stored in SQLite)."""
        out = []
        with self.mh.sessions() as s:
            tables = s.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE '%fts%'")
            ).scalars()
            for t in list(tables):
                for row in s.execute(text(f'SELECT * FROM "{t}"')).all():  # noqa: S608
                    out.append(" ".join(str(v) for v in row))
        return "\n".join(out)

    async def save_client_id(self, cid: str = CID, authority: str = "") -> httpx.Response:
        return await self.browser.post(
            "/ui/accounts/microsoft",
            data={"client_id": cid, "authority": authority},
            headers={"HX-Request": "true"},
        )

    async def start(self, account_id: int | None = None) -> str:
        # Sprint 5: new sign-ins default to Microsoft Graph; these tests cover IMAP/SMTP.
        url = "/auth/microsoft/start" + (
            f"?account_id={account_id}" if account_id else "?connection=imap"
        )
        r = await self.browser.get(url)
        assert r.status_code == 303, r.text
        loc = r.headers["location"]
        assert loc.startswith(self.ms.authorize_url), loc
        q = parse_qs(urlsplit(loc).query)
        assert q["redirect_uri"] == [f"http://localhost:{PORT}/auth/microsoft/callback"]
        return q["state"][0]

    async def finish(self, **params: str) -> httpx.Response:
        return await self.callback.get("/auth/microsoft/callback", params=params)

    async def sign_in(self, box: Mailbox, account_id: int | None = None) -> httpx.Response:
        state = await self.start(account_id)
        code = self.ms.add_user(box.email, box.login, box.password)
        return await self.finish(code=code, state=state)

    async def landing(self, r: httpx.Response) -> str:
        assert r.status_code == 303, r.text
        loc = r.headers["location"]
        assert loc.startswith(f"{APP}/ui/accounts?"), loc  # back on the app's own origin
        page = await self.browser.get(loc.removeprefix(APP))
        assert page.status_code == 200
        return page.text


@pytest.fixture
async def env(
    tmp_path: Path,
    clock: FakeClock,
    greenmail: GreenMail,
    proxies: tuple[XOAuth2Proxy, XOAuth2Proxy],
) -> AsyncIterator[Env]:
    imap, smtp = proxies
    ms = FakeMicrosoft()
    store = EncryptedFileSecretStore(tmp_path / "secrets")
    servers = MicrosoftServers("127.0.0.1", imap.port, "none", "127.0.0.1", smtp.port, "none")
    app = create_app(
        Settings(data_dir=tmp_path / "data", port=PORT, ms_client_id=""),
        clock=clock,
        secret_store=store,
        session_token=TOKEN,
        start_sync=False,
        microsoft=ms,
        microsoft_servers=servers,
    )
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50123))
    browser = httpx.AsyncClient(transport=transport, base_url=APP)
    r = await browser.get(f"/auth/launch?token={TOKEN}")
    assert r.status_code == 303
    browser.headers["X-CSRF-Token"] = browser.cookies[CSRF_COOKIE]
    callback = httpx.AsyncClient(transport=transport, base_url=CALLBACK)
    e = Env(app, ms, store, clock, browser, callback, imap, smtp, greenmail)
    yield e
    await app.state.mh.sync.stop_all()
    await browser.aclose()
    await callback.aclose()
    app.state.mh.engine.dispose()


async def wait_for(cond, limit: float = 15.0) -> None:  # type: ignore[no-untyped-def]
    deadline = asyncio.get_running_loop().time() + limit
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


# -- the happy path ----------------------------------------------------------------------


async def test_t_acc_01_ms_sign_in_adds_account_and_syncs(env: Env) -> None:
    box = env.greenmail.new_mailbox()
    env.greenmail.deliver(box.email, make_raw("Welcome to Concordia", to=box.email))
    assert (await env.save_client_id(CID.upper())).status_code == 200

    r = await env.sign_in(box)
    page = await env.landing(r)
    assert "Signed in with Microsoft and added" in page and box.email in page

    [a] = env.rows()
    assert a.email == box.email and a.kind.value == "imap"
    assert a.config["auth"] == "xoauth2"
    assert a.config["username"] == box.login
    assert a.config["oauth_client_id"] == CID
    assert a.config["oauth_authority"] == "https://login.microsoftonline.com/common"
    assert a.config["imap_port"] == env.imap.port
    # The token cache is in the SecretStore under the account's ref, never in the database.
    stored = env.store.get(a.secret_ref)
    assert stored is not None and json.loads(stored)["token"] == box.password
    dump = env.db_dump()
    assert box.password not in dump and '"rt"' not in dump
    # Connection test ran over XOAUTH2 on both IMAP and SMTP, with no password login.
    assert (box.login, box.password) in env.imap.seen
    assert (box.login, box.password) in env.smtp.seen
    assert env.imap.plain_logins == 0 and env.smtp.plain_logins == 0
    # The client and the redirect URI were the ones registered.
    assert env.ms.clients[0] == (CID, "https://login.microsoftonline.com/common")
    assert env.ms.begun[0]["login_hint"] is None

    # The background sync reads mail with a fresh token per connection.
    def synced() -> bool:
        with env.mh.sessions() as s:
            return bool(s.execute(text("SELECT count(*) FROM message")).scalar_one())

    await wait_for(synced)
    assert env.ms.tokens_issued >= 3  # IMAP + SMTP test, then the sync connection

    cards = (await env.browser.get("/ui/accounts/list", headers={"HX-Request": "true"})).text
    assert "Sign in with Microsoft again" in cards
    assert 'name="password"' not in cards


async def test_t_acc_01_ms_existing_password_account_is_switched(env: Env) -> None:
    box = env.greenmail.new_mailbox()
    await env.save_client_id()
    aid = await env.mh.accounts.add_imap_account(box.config(), box.password, start_sync=False)
    page = await env.landing(await env.sign_in(box))
    assert "Signed in with Microsoft again" in page
    [a] = env.rows()
    assert a.id == aid and a.config["auth"] == "xoauth2"


async def test_t_acc_01_ms_smtp_auth_disabled_still_added_for_reading(env: Env) -> None:
    env.smtp.smtp_disabled = True
    box = env.greenmail.new_mailbox()
    await env.save_client_id()
    page = await env.landing(await env.sign_in(box))
    assert "Signed in with Microsoft and added" in page
    assert "Sending is turned off for this mailbox" in page
    assert "Authenticated SMTP" in page
    [a] = env.rows()
    from mailhub.providers.imap_smtp.config import ImapSmtpConfig

    provider = ImapSmtpProvider(
        ImapSmtpConfig.from_json(dict(a.config)),
        env.ms.token_source(CID, "", box.login, env.store.get(a.secret_ref) or ""),
    )
    raw = make_raw("hi", to="x@remote.test", sender=box.email)
    with pytest.raises(Rejected, match="Sending is turned off"):
        await provider.send(OutgoingMessage(raw, box.email, ("x@remote.test",), "<m@x>"))
    await provider.close()


# -- refusals become guidance, nothing is stored -----------------------------------------


@pytest.mark.parametrize(
    "description",
    [
        "AADSTS90094: Admin consent is required for the permissions requested by this app.",
        "AADSTS65001: The user or administrator has not consented to use the application.",
    ],
)
async def test_t_acc_01_ms_consent_required_shows_admin_guidance(
    env: Env, description: str
) -> None:
    await env.save_client_id()
    state = await env.start()
    r = await env.finish(state=state, error="access_denied", error_description=description)
    page = await env.landing(r)
    assert "approval is needed" in page
    assert "Message for your IT help desk" in page
    assert CID in page and "IMAP.AccessAsUser.All" in page and "SMTP.Send" in page
    assert env.rows() == []
    assert env.ms.finished == []  # no code was exchanged
    assert not list((env.store._data_path.parent).glob("secrets.enc")) or env.store._load() == {}
    # The problem is shown once.
    again = await env.browser.get(r.headers["location"].removeprefix(APP))
    assert "approval is needed" not in again.text


async def test_t_acc_01_ms_failed_code_exchange_shows_guidance(env: Env) -> None:
    from mailhub.domain.microsoft import OAuthFailure

    await env.save_client_id()
    env.ms.finish_error = OAuthFailure(
        "invalid_client", "AADSTS7000218: The request body must contain client_secret"
    )
    box = env.greenmail.new_mailbox()
    page = await env.landing(await env.sign_in(box))
    assert "registered as a web app" in page and "Allow public client flows" in page
    assert env.rows() == []


async def test_t_acc_01_ms_error_text_is_escaped(env: Env) -> None:
    await env.save_client_id()
    state = await env.start()
    r = await env.finish(
        state=state, error="server_error", error_description="<script>alert(1)</script>"
    )
    page = await env.landing(r)
    assert "<script>alert(1)" not in page
    assert "&lt;script&gt;alert(1)" in page


# -- state handling ----------------------------------------------------------------------


async def test_t_acc_01_ms_callback_without_valid_state_is_refused(env: Env) -> None:
    await env.save_client_id()
    box = env.greenmail.new_mailbox()
    code = env.ms.add_user(box.email, box.login, box.password)

    for params in ({"code": code}, {"code": code, "state": "made-up"}):
        r = await env.finish(**params)
        assert r.status_code == 400
        assert "unknown, expired or was already used" in r.text
        assert f"{APP}/ui/accounts" in r.text  # Back to mailhub

    state = await env.start()  # expired after ten minutes
    env.clock.advance(timedelta(minutes=10, seconds=1))
    assert (await env.finish(code=code, state=state)).status_code == 400

    state = await env.start()  # used once only
    assert (await env.finish(code=code, state=state)).status_code == 303
    assert (await env.finish(code=code, state=state)).status_code == 400
    assert len(env.ms.finished) == 1
    assert len(env.rows()) == 1


async def test_t_acc_01_ms_start_needs_client_id(env: Env) -> None:
    r = await env.browser.get("/auth/microsoft/start")
    assert r.status_code == 307
    page = (await env.browser.get(r.headers["location"].removeprefix(APP))).text
    assert "not set up yet" in page
    assert env.ms.begun == []


async def test_t_acc_01_ms_start_network_problem(env: Env) -> None:
    from mailhub.domain.errors import ProviderUnavailable

    await env.save_client_id()
    env.ms.begin_error = ProviderUnavailable("cannot reach Microsoft")
    r = await env.browser.get("/auth/microsoft/start")
    page = (await env.browser.get(r.headers["location"].removeprefix(APP))).text
    assert "Cannot reach Microsoft" in page


# -- security ----------------------------------------------------------------------------


async def test_t_acc_01_ms_localhost_only_on_callback_path(env: Env) -> None:
    # The callback host works for the callback (400 here: no state) ...
    assert (await env.callback.get("/auth/microsoft/callback")).status_code == 400
    # ... and nowhere else, not even with a valid session cookie.
    for path in ("/healthz", "/ui/accounts", "/auth/microsoft/start", "/api/v1/accounts"):
        env.callback.cookies.set("mh_session", TOKEN)
        r = await env.callback.get(path)
        assert r.status_code == 403, path
        assert r.json()["message"] == "unexpected Host header"
    r = await env.callback.post("/auth/microsoft/callback")
    assert r.status_code == 405
    other = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=env.app, client=("127.0.0.1", 1)),  # type: ignore[arg-type]
        base_url="http://evil.example:8765",
    )
    assert (await other.get("/auth/microsoft/callback")).status_code == 403
    remote = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=env.app, client=("192.168.1.9", 1)),  # type: ignore[arg-type]
        base_url=CALLBACK,
    )
    assert (await remote.get("/auth/microsoft/callback")).status_code == 403
    await other.aclose()
    await remote.aclose()


async def test_t_acc_01_ms_csrf_and_session_still_enforced(env: Env) -> None:
    anon = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=env.app, client=("127.0.0.1", 1)),  # type: ignore[arg-type]
        base_url=APP,
    )
    assert (await anon.get("/auth/microsoft/start")).status_code == 401
    await anon.aclose()
    r = await env.browser.post(
        "/ui/accounts/microsoft", data={"client_id": CID}, headers={"X-CSRF-Token": "wrong"}
    )
    assert r.status_code == 403
    assert env.mh.microsoft.registration().client_id == ""


# -- settings ------------------------------------------------------------------------------


async def test_t_acc_01_ms_client_id_setting(env: Env) -> None:
    r = await env.save_client_id("not-a-guid")
    assert r.status_code == 200 and "is a GUID" in r.text
    assert not env.mh.microsoft.registration().configured
    r = await env.save_client_id(CID, "organizations")
    assert "Saved." in r.text and "Sign in with Microsoft" in r.text
    reg = env.mh.microsoft.registration()
    assert reg.client_id == CID and reg.authority.endswith("/organizations")
    assert not reg.from_env
    r = await env.save_client_id(CID, "https://evil.example/x")
    assert "must start with" in r.text
    page = (await env.browser.get("/ui/accounts")).text
    assert "http://localhost/auth/microsoft/callback" in page
    assert "Public client/native (mobile &amp; desktop)" in page
    # Clearing it falls back to the environment default.
    env.mh.microsoft._env_client_id = CID.replace("0a", "ff")
    await env.save_client_id("")
    reg = env.mh.microsoft.registration()
    assert reg.from_env and reg.client_id.startswith("ff")
    assert "MAILHUB_MS_CLIENT_ID" in (await env.browser.get("/ui/accounts")).text


# -- refresh failure and re-authentication ------------------------------------------------


async def test_t_acc_01_ms_refresh_failure_then_reauth_same_account(env: Env) -> None:
    box = env.greenmail.new_mailbox()
    await env.save_client_id()
    await env.landing(await env.sign_in(box))
    [a] = env.rows()
    await env.mh.sync.stop(a.id)

    env.ms.refresh_fails = True
    with pytest.raises(AuthExpired):
        await env.mh.sync.worker(a.id).sync_once()
    [a] = env.rows()
    assert a.state is AccountState.NEEDS_REAUTH
    assert "expired" in (a.last_error or "")
    cards = (await env.browser.get("/ui/accounts/list", headers={"HX-Request": "true"})).text
    assert f'href="/auth/microsoft/start?account_id={a.id}"' in cards

    # The password re-auth route refuses this account.
    with pytest.raises(ValidationError, match="signs in with Microsoft"):
        await env.mh.accounts.reauthenticate(a.id, "whatever")

    # Signing in as someone else does not touch it.
    env.ms.refresh_fails = False
    other = env.greenmail.new_mailbox()
    page = await env.landing(await env.sign_in(other, a.id))
    assert "different account" in page
    assert len(env.rows()) == 1

    old_secret = env.store.get(a.secret_ref)
    page = await env.landing(await env.sign_in(box, a.id))
    assert "Signed in with Microsoft again" in page
    assert env.ms.begun[-1]["login_hint"] == box.email
    [b] = env.rows()
    # The re-queued sync may already have finished on a fast machine.
    assert b.id == a.id and b.state in (AccountState.SYNCING, AccountState.IDLE)
    assert b.last_error is None
    assert env.store.get(b.secret_ref) is not None
    assert old_secret is not None


async def test_t_acc_01_ms_refreshed_cache_persisted(env: Env) -> None:
    box = env.greenmail.new_mailbox()
    await env.save_client_id()
    await env.landing(await env.sign_in(box))
    [a] = env.rows()
    await env.mh.sync.stop(a.id)
    env.ms.rotate = True
    await env.mh.sync.worker(a.id).sync_once()
    stored = json.loads(env.store.get(a.secret_ref) or "{}")
    assert stored["rt"] > 1


# -- wire level: XOAUTH2 against GreenMail through the proxy -----------------------------


class Token:
    def __init__(self, value: str, fail: bool = False) -> None:
        self.value, self.fail, self.calls = value, fail, 0

    def access_token(self) -> str:
        self.calls += 1
        if self.fail:
            raise AuthExpired("Your Microsoft sign-in has expired.")
        return self.value


def oauth_config(box: Mailbox, imap: XOAuth2Proxy, smtp: XOAuth2Proxy):  # type: ignore[no-untyped-def]
    return box.config(imap_port=imap.port, smtp_port=smtp.port, auth="xoauth2")


async def test_t_acc_01_ms_wire_imap_sync_and_smtp_send(
    greenmail: GreenMail, proxies: tuple[XOAuth2Proxy, XOAuth2Proxy]
) -> None:
    imap, smtp = proxies
    box = greenmail.new_mailbox()
    greenmail.deliver(box.email, make_raw("over xoauth2", to=box.email))
    token = Token(box.password)
    provider = ImapSmtpProvider(oauth_config(box, imap, smtp), token)
    try:
        folders = await provider.list_folders()
        inbox = next(f for f in folders if f.role == "inbox")
        from datetime import UTC, datetime

        cs = await provider.fetch_changes(inbox, None, datetime(2000, 1, 1, tzinfo=UTC))
        assert len(cs.new) == 1 and b"over xoauth2" in cs.new[0].header_bytes
        rcpt = greenmail.new_mailbox()
        raw = make_raw("sent with a token", to=rcpt.email, sender=box.email)
        await provider.send(OutgoingMessage(raw, box.email, (rcpt.email,), "<x1@test>"))
    finally:
        await provider.close()
    await wait_for(lambda: greenmail.count(rcpt) == 1)
    assert imap.raw[0] == f"user={box.login}\x01auth=Bearer {box.password}\x01\x01".encode()
    assert smtp.seen == [(box.login, box.password)]
    assert imap.plain_logins == 0 and smtp.plain_logins == 0
    assert token.calls >= 2  # one per new IMAP connection, one per SMTP connection


async def test_t_acc_01_ms_wire_rejected_token(
    greenmail: GreenMail, proxies: tuple[XOAuth2Proxy, XOAuth2Proxy]
) -> None:
    imap, smtp = proxies
    box = greenmail.new_mailbox()
    cfg = oauth_config(box, imap, smtp)
    provider = ImapSmtpProvider(cfg, Token("wrong-token"))
    with pytest.raises(AuthExpired):
        await provider.connect()
    raw = make_raw("x", to=box.email, sender=box.email)
    with pytest.raises(AuthExpired):  # 334 challenge, empty answer, then 535
        await provider.send(OutgoingMessage(raw, box.email, (box.email,), "<x2@test>"))
    await provider.close()

    assert await check_connection(cfg, Token(box.password)) is None
    with pytest.raises(ValidationError, match="the mail server refused it"):
        await check_connection(cfg, Token("wrong-token"))
    with pytest.raises(ValidationError, match="Microsoft sign-in failed"):
        await check_connection(cfg, Token(box.password, fail=True))
    smtp.smtp_disabled = True
    assert await check_connection(cfg, Token(box.password)) == "smtp_disabled"
