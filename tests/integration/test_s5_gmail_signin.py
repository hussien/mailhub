"""Sign in with Google (T-ACC-01, Gmail preset), end to end through the app's real routes with
the fake Google behind one httpx transport:

setup form (Client ID + secret) -> start -> consent -> callback on 127.0.0.1 -> Gmail account
added (token store only in the SecretStore, nothing secret in SQLite) -> initial sync running;
re-sign-in of the same account keeps it; refusals explained with nothing stored; bad, expired
and reused states refused; a different Google account on re-sign-in refused.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import text

from mailhub.clock import FakeClock
from mailhub.config import Settings
from mailhub.domain.google import CALENDAR_SCOPE, CLIENT_SECRET_REF, GMAIL_SCOPE
from mailhub.security.secrets import EncryptedFileSecretStore
from mailhub.storage.models import Account, AccountKind, AccountState
from mailhub.web.app import create_app
from mailhub.web.security import CSRF_COOKIE
from tests.conftest import PORT, TOKEN
from tests.fakes.google import FakeGoogle
from tests.fakes.router import HostRouter
from tests.fixtures.mail import make_raw

pytestmark = pytest.mark.integration
APP = f"http://127.0.0.1:{PORT}"
CALLBACK = f"{APP}/auth/google/callback"


@dataclass
class Env:
    app: object
    google: FakeGoogle
    router: HostRouter
    store: EncryptedFileSecretStore
    clock: FakeClock
    browser: httpx.AsyncClient
    anon: httpx.AsyncClient
    client_id: str
    client_secret: str

    @property
    def mh(self):  # type: ignore[no-untyped-def]
        return self.app.state.mh  # type: ignore[attr-defined]

    def rows(self) -> list[Account]:
        with self.mh.sessions() as s:
            return list(s.query(Account).order_by(Account.id).all())

    def db_dump(self) -> str:
        out = []
        with self.mh.sessions() as s:
            tables = s.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE '%fts%'")
            ).scalars()
            for t in list(tables):
                for row in s.execute(text(f'SELECT * FROM "{t}"')).all():  # noqa: S608
                    out.append(" ".join(str(v) for v in row))
        return "\n".join(out)

    async def save(self, client_id: str | None = None, secret: str | None = None) -> str:
        r = await self.browser.post(
            "/ui/accounts/google",
            data={
                "client_id": self.client_id if client_id is None else client_id,
                "client_secret": self.client_secret if secret is None else secret,
            },
            headers={"HX-Request": "true"},
        )
        assert r.status_code == 200
        return r.text

    async def start(self, account_id: int | None = None) -> str:
        url = "/auth/google/start" + (f"?account_id={account_id}" if account_id else "")
        r = await self.browser.get(url)
        assert r.status_code == 303, r.text
        loc = r.headers["location"]
        assert loc.startswith("https://accounts.google.com/o/oauth2/v2/auth?"), loc
        return loc

    async def consent(self, auth_url: str) -> httpx.Response:
        """The browser at Google's consent page, then back at the callback (no cookies: the
        redirect from Google is cross-site)."""
        back = self.google.consent_redirect(auth_url)
        assert back.startswith(CALLBACK + "?")
        return await self.anon.get(back.removeprefix(APP))

    async def sign_in(self, address: str, account_id: int | None = None) -> httpx.Response:
        self.google.next_user = address
        return await self.consent(await self.start(account_id))

    async def landing(self, r: httpx.Response) -> str:
        assert r.status_code == 200, r.text
        m = re.search(r'http-equiv="refresh" content="0;url=([^"]+)"', r.text)
        assert m is not None, r.text
        loc = html.unescape(m.group(1))
        assert loc.startswith(f"{APP}/ui/accounts?"), loc
        page = await self.browser.get(loc.removeprefix(APP))
        assert page.status_code == 200
        return page.text


@pytest.fixture
async def env(tmp_path: Path, clock: FakeClock) -> AsyncIterator[Env]:
    router = HostRouter()
    google = FakeGoogle().install(router)
    cid, secret = google.add_client()
    store = EncryptedFileSecretStore(tmp_path / "secrets")
    app = create_app(
        Settings(
            data_dir=tmp_path / "data", port=PORT, google_client_id="", google_client_secret=""
        ),
        clock=clock,
        secret_store=store,
        session_token=TOKEN,
        start_sync=False,
        http_transport=router.transport,
    )
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50123))
    browser = httpx.AsyncClient(transport=transport, base_url=APP)
    r = await browser.get(f"/auth/launch?token={TOKEN}")
    assert r.status_code == 303
    browser.headers["X-CSRF-Token"] = browser.cookies[CSRF_COOKIE]
    anon = httpx.AsyncClient(transport=transport, base_url=APP)
    e = Env(app, google, router, store, clock, browser, anon, cid, secret)
    yield e
    await app.state.mh.sync.stop_all()
    await browser.aclose()
    await anon.aclose()
    app.state.mh.engine.dispose()


async def wait_for(cond, limit: float = 15.0) -> None:  # type: ignore[no-untyped-def]
    deadline = asyncio.get_running_loop().time() + limit
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


def _mailbox(env: Env, address: str) -> None:
    env.google.add_user(address, "Ada Example")
    now = env.clock.now()
    env.google.insert(
        address, make_raw("Welcome to Gmail", to=address, date=now), when=now - timedelta(hours=1)
    )


# -- happy path --------------------------------------------------------------------------------


async def test_t_acc_01_gmail_sign_in_adds_account_and_syncs(env: Env) -> None:
    address = "ada@gmail.test"
    _mailbox(env, address)
    page = await env.browser.get("/ui/accounts")
    assert 'id="google"' in page.text and "data-google-signin" not in page.text  # not set up yet
    html = await env.save()
    assert "Saved." in html and "data-google-signin" in html
    assert env.client_secret not in html  # the secret is never shown back

    auth_url = await env.start()
    q = parse_qs(urlsplit(auth_url).query)
    assert q["client_id"] == [env.client_id]
    assert q["redirect_uri"] == [CALLBACK]
    assert q["code_challenge_method"] == ["S256"] and q["code_challenge"][0]
    assert q["access_type"] == ["offline"] and q["prompt"] == ["consent"]
    scopes = q["scope"][0].split()
    assert GMAIL_SCOPE in scopes and CALENDAR_SCOPE in scopes and "openid" in scopes
    assert "login_hint" not in q

    env.google.next_user = address
    r = await env.consent(auth_url)
    text_ = await env.landing(r)
    assert "Signed in with Google and added" in text_ and address in text_
    assert "data-google-reauth" in text_  # the card offers Sign in with Google again

    [a] = env.rows()
    assert a.kind is AccountKind.GMAIL and a.email == address
    assert a.display_name == "Ada Example"
    assert a.config == {"client_id": env.client_id, "email": address}
    stored = json.loads(env.store.get(a.secret_ref) or "{}")
    assert stored["refresh_token"].startswith("1//rt-") and stored["email"] == address
    assert GMAIL_SCOPE in stored["scope"].split()
    dump = env.db_dump()
    for secret in (stored["refresh_token"], stored["access_token"], env.client_secret):
        assert secret not in dump
    assert env.store.get(CLIENT_SECRET_REF) == env.client_secret
    assert a.state in (AccountState.SYNCING, AccountState.IDLE)

    def synced() -> bool:
        with env.mh.sessions() as s:
            return bool(s.execute(text("SELECT count(*) FROM message")).scalar_one())

    await wait_for(synced)
    with env.mh.sessions() as s:
        subjects = s.execute(text("SELECT subject FROM message")).scalars().all()
    assert subjects == ["Welcome to Gmail"]
    # The connection test and the sync used the access token from the sign-in, no refresh.
    assert env.google.refreshes == 0 and env.google.exchanges == 1


async def test_t_acc_01_gmail_re_sign_in_keeps_the_account(env: Env) -> None:
    address = "ada@gmail.test"
    _mailbox(env, address)
    await env.save()
    await env.landing(await env.sign_in(address))
    [a] = env.rows()
    old = json.loads(env.store.get(a.secret_ref) or "{}")
    with env.mh.sessions() as s, s.begin():
        row = s.get(Account, a.id)
        assert row is not None
        row.state = AccountState.NEEDS_REAUTH
    page = (await env.browser.get("/ui/accounts")).text
    assert f'href="/auth/google/start?account_id={a.id}"' in page

    auth_url = await env.start(a.id)
    assert parse_qs(urlsplit(auth_url).query)["login_hint"] == [address]
    env.google.next_user = address
    text_ = await env.landing(await env.consent(auth_url))
    assert "Signed in with Google again as ada@gmail.test" in text_
    [b] = env.rows()
    # The first pass may already have finished (fast runners): either way it left needs_reauth.
    assert b.id == a.id and b.state in (AccountState.SYNCING, AccountState.IDLE)
    new = json.loads(env.store.get(b.secret_ref) or "{}")
    assert new["refresh_token"] != old["refresh_token"]
    # Signing in again (without account_id) with the same address also reuses the account.
    await env.landing(await env.sign_in(address))
    assert [x.id for x in env.rows()] == [a.id]


async def test_gmail_re_sign_in_with_another_account_is_refused(env: Env) -> None:
    _mailbox(env, "ada@gmail.test")
    env.google.add_user("bob@gmail.test")
    await env.save()
    await env.landing(await env.sign_in("ada@gmail.test"))
    [a] = env.rows()
    before = env.store.get(a.secret_ref)
    page = await env.landing(await env.sign_in("bob@gmail.test", a.id))
    assert 'data-google-problem="wrong_account"' in page
    assert "signed you in as bob@gmail.test" in page
    assert [x.email for x in env.rows()] == ["ada@gmail.test"]
    assert env.store.get(a.secret_ref) == before


# -- failures store nothing --------------------------------------------------------------------


async def _assert_nothing_stored(env: Env) -> None:
    assert env.rows() == []
    assert set(env.store._load()) <= {CLIENT_SECRET_REF}


@pytest.mark.parametrize(
    ("setup", "kind"),
    [
        (lambda g: setattr(g, "consent_error", "access_denied"), "cancelled"),
        (lambda g: setattr(g, "token_error", "invalid_grant"), "expired"),
        (lambda g: setattr(g, "token_error", "invalid_client"), "wrong_client"),
        (lambda g: setattr(g, "token_error", "org_internal"), "org_internal"),
        (
            lambda g: setattr(g, "granted_scopes", ("openid", "email", CALENDAR_SCOPE)),
            "missing_scope",
        ),
    ],
)
async def test_gmail_sign_in_failures_are_explained_and_store_nothing(
    env: Env, setup, kind: str
) -> None:  # type: ignore[no-untyped-def]
    _mailbox(env, "ada@gmail.test")
    await env.save()
    setup(env.google)
    page = await env.landing(await env.sign_in("ada@gmail.test"))
    assert f'data-google-problem="{kind}"' in page
    await _assert_nothing_stored(env)


async def test_gmail_wrong_client_secret_is_explained(env: Env) -> None:
    _mailbox(env, "ada@gmail.test")
    await env.save(secret="GOCSPX-wrong")
    page = await env.landing(await env.sign_in("ada@gmail.test"))
    assert 'data-google-problem="wrong_client"' in page
    await _assert_nothing_stored(env)


async def test_gmail_state_works_once_and_expires(env: Env) -> None:
    _mailbox(env, "ada@gmail.test")
    await env.save()
    env.google.next_user = "ada@gmail.test"
    back = env.google.consent_redirect(await env.start())
    first = await env.anon.get(back.removeprefix(APP))
    assert first.status_code == 200
    again = await env.anon.get(back.removeprefix(APP))
    assert again.status_code == 400 and "already used" in again.text
    forged = await env.anon.get("/auth/google/callback?state=forged&code=x")
    assert forged.status_code == 400
    assert len(env.rows()) == 1

    back2 = env.google.consent_redirect(await env.start())
    env.clock.advance(timedelta(minutes=11))
    late = await env.anon.get(back2.removeprefix(APP))
    assert late.status_code == 400 and "expired" in late.text
    assert len(env.rows()) == 1


async def test_gmail_callback_is_get_only_and_start_needs_a_session(env: Env) -> None:
    r = await env.anon.post("/auth/google/callback?state=x")
    assert r.status_code == 405
    r = await env.anon.get("/auth/google/start")
    assert r.status_code == 401
    # Without a setup, start explains what is missing.
    r = await env.browser.get("/auth/google/start")
    assert r.status_code == 303
    page = (await env.browser.get(r.headers["location"].removeprefix(APP))).text
    assert 'data-google-problem="not_configured"' in page


async def test_gmail_setup_form_validation(env: Env) -> None:
    html = await env.save(client_id="not-a-client-id")
    assert "apps.googleusercontent.com" in html and 'role="alert"' in html
    html = await env.save(secret="")
    assert "Client secret too" in html
    assert env.store.get(CLIENT_SECRET_REF) is None
    await env.save()
    # Changing only the Client ID keeps the saved secret.
    other, _ = env.google.add_client()
    html = await env.save(client_id=other, secret="")
    assert "Saved." in html
    assert env.store.get(CLIENT_SECRET_REF) == env.client_secret
    # Clearing the Client ID clears the secret as well.
    await env.save(client_id="", secret="")
    assert env.store.get(CLIENT_SECRET_REF) is None


async def test_gmail_refresh_failure_needs_reauth(env: Env) -> None:
    address = "ada@gmail.test"
    _mailbox(env, address)
    await env.save()
    await env.landing(await env.sign_in(address))
    [a] = env.rows()
    await env.mh.sync.stop(a.id)
    # The access token expires and the refresh token was revoked (7-day testing limit).
    env.clock.set(datetime(2030, 1, 1, tzinfo=UTC))
    env.google.revoke(address)
    from mailhub.domain.errors import AuthExpired

    with pytest.raises(AuthExpired, match="expired"):
        await env.mh.sync.worker(a.id).sync_once()
    [b] = env.rows()
    assert b.state is AccountState.NEEDS_REAUTH
