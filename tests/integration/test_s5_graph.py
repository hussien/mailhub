"""Sprint 5, Microsoft Graph accounts, with the fake Graph API (``tests/fakes/graph.py``) and the
fake Microsoft identity platform. No real Microsoft call anywhere.

T-ACC-01 (Graph preset): Sign in with Microsoft through the app's real routes, Graph connection
by default -> GRAPH account, token cache only in the SecretStore, sync started; re-sign-in keeps
the account and its kind; a different account is refused.
T-SYNC-04 (Graph): the access token expires on page 3 of a delta sync -> refreshed once, the
page is asked again, no duplicate or missing message.
Delta 410 (expired delta token) -> the folder resyncs from scratch, rows (and tags) are kept.
Moves give a message a new id in Graph -> the local row (and its tags) survive.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from email.utils import make_msgid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select, text

from mailhub.clock import FakeClock
from mailhub.config import Settings
from mailhub.domain.errors import AuthExpired, RateLimited, ValidationError
from mailhub.domain.microsoft import GRAPH_SCOPES
from mailhub.domain.search_query import ServerQuery
from mailhub.providers.base import RemoteFolder
from mailhub.providers.graph.mail import GraphMailProvider
from mailhub.providers.graph.wiring import check_graph, graph_api, graph_tokens
from mailhub.security.secrets import EncryptedFileSecretStore
from mailhub.services.tags import TagService
from mailhub.storage.models import Account, AccountKind, AccountState, Folder, Message
from mailhub.web.app import create_app
from mailhub.web.security import CSRF_COOKIE
from tests.conftest import PORT, TOKEN
from tests.contract.backends import Remote
from tests.contract.graph_backend import GraphBackend, graph_config, token_store
from tests.fakes.graph import GRAPH_HOST, FakeGraph, GraphUser
from tests.fakes.router import HostRouter
from tests.fixtures.mail import make_raw
from tests.fixtures.microsoft import FakeMicrosoft
from tests.integration.conftest import Hub

pytestmark = pytest.mark.integration
CID = "0a1b2c3d-1234-5678-9abc-0123456789ab"
APP = f"http://127.0.0.1:{PORT}"
CALLBACK = f"http://localhost:{PORT}"


# -- T-ACC-01 through the app -------------------------------------------------------------


@dataclass
class Env:
    app: object
    ms: FakeMicrosoft
    graph: FakeGraph
    router: HostRouter
    store: EncryptedFileSecretStore
    clock: FakeClock
    browser: httpx.AsyncClient
    callback: httpx.AsyncClient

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

    def message_count(self, account_id: int) -> int:
        with self.mh.sessions() as s:
            return len(s.scalars(select(Message.id).where(Message.account_id == account_id)).all())

    async def start(self, query: str = "") -> str:
        r = await self.browser.get("/auth/microsoft/start" + query)
        assert r.status_code == 303, r.text
        loc = r.headers["location"]
        assert loc.startswith(self.ms.authorize_url), loc
        return parse_qs(urlsplit(loc).query)["state"][0]

    async def sign_in(self, user: GraphUser, query: str = "") -> httpx.Response:
        state = await self.start(query)
        code = self.ms.add_user(user.email, user.email, user.token)
        return await self.callback.get(
            "/auth/microsoft/callback", params={"code": code, "state": state}
        )

    async def landing(self, r: httpx.Response) -> str:
        assert r.status_code == 303, r.text
        loc = r.headers["location"]
        assert loc.startswith(f"{APP}/ui/accounts?"), loc
        page = await self.browser.get(loc.removeprefix(APP))
        assert page.status_code == 200
        return page.text

    async def cards(self) -> str:
        r = await self.browser.get("/ui/accounts/list", headers={"HX-Request": "true"})
        return r.text


@pytest.fixture
async def env(tmp_path: Path, clock: FakeClock) -> AsyncIterator[Env]:
    ms = FakeMicrosoft()
    graph = FakeGraph(now=clock.now)
    router = HostRouter({GRAPH_HOST: graph})
    store = EncryptedFileSecretStore(tmp_path / "secrets")
    app = create_app(
        Settings(data_dir=tmp_path / "data", port=PORT, ms_client_id=CID),
        clock=clock,
        secret_store=store,
        session_token=TOKEN,
        start_sync=False,
        microsoft=ms,
        http_transport=router.transport,
    )
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50123))
    browser = httpx.AsyncClient(transport=transport, base_url=APP)
    r = await browser.get(f"/auth/launch?token={TOKEN}")
    assert r.status_code == 303
    browser.headers["X-CSRF-Token"] = browser.cookies[CSRF_COOKIE]
    callback = httpx.AsyncClient(transport=transport, base_url=CALLBACK)
    yield Env(app, ms, graph, router, store, clock, browser, callback)
    await app.state.mh.sync.stop_all()
    await browser.aclose()
    await callback.aclose()
    app.state.mh.engine.dispose()


async def wait_for(cond, limit: float = 15.0) -> None:  # type: ignore[no-untyped-def]
    deadline = asyncio.get_running_loop().time() + limit
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


async def test_t_acc_01_graph_sign_in_adds_graph_account_and_syncs(env: Env) -> None:
    user = env.graph.add_user("student@uni.test", name="Stu Dent")
    user.add_message(make_raw("Welcome to Graph", to=user.email), received=env.clock.now())
    page = (await env.browser.get("/ui/accounts")).text
    assert "Microsoft Graph (recommended)" in page
    for perm in ("Mail.ReadWrite", "Mail.Send", "Calendars.ReadWrite", "User.Read"):
        assert perm in page  # the Entra registration help lists the Graph permissions

    page = await env.landing(await env.sign_in(user))  # no connection chosen: Graph
    assert "Signed in with Microsoft and added" in page and user.email in page
    assert env.ms.begun[-1]["scopes"] == list(GRAPH_SCOPES)

    [a] = env.rows()
    assert a.kind is AccountKind.GRAPH
    assert a.config == {
        "client_id": CID,
        "authority": "https://login.microsoftonline.com/common",
        "login": user.email,
        "email": user.email,
    }
    assert a.display_name == "Test User"
    # Tokens only in the SecretStore, under the account's ref.
    assert json.loads(env.store.get(a.secret_ref) or "{}")["token"] == user.token
    assert user.token not in env.db_dump()
    # The sign-in was tested (GET /me, the Inbox) with Graph-scoped tokens, and sync started.
    assert ("GET", "", {"$select": "id,mail,userPrincipalName,displayName"}) in env.graph.calls
    assert GRAPH_SCOPES in env.ms.token_scopes
    assert a.state in (AccountState.SYNCING, AccountState.IDLE)
    assert a.id in env.mh.sync.tasks
    await wait_for(lambda: env.message_count(a.id) == 1)
    await wait_for(lambda: env.rows()[0].state is AccountState.IDLE)

    cards = await env.cards()
    assert "Microsoft Graph" in cards
    assert f'href="/auth/microsoft/start?account_id={a.id}"' in cards
    assert 'name="password"' not in cards


async def test_t_acc_01_graph_status_syncing_right_after_sign_in(env: Env) -> None:
    user = env.graph.add_user("s2@uni.test")
    await env.mh.sync.stop_all()
    env.mh.accounts._engine.start = lambda account_id: None  # keep the first pass from running
    await env.landing(await env.sign_in(user))
    [a] = env.rows()
    assert a.state is AccountState.SYNCING
    cards = await env.cards()
    assert 'data-state="syncing"' in cards


async def test_t_acc_01_graph_re_sign_in_keeps_account_and_kind(env: Env) -> None:
    user = env.graph.add_user("again@uni.test")
    await env.landing(await env.sign_in(user))
    [a] = env.rows()
    await wait_for(lambda: env.rows()[0].state is AccountState.IDLE)
    await env.mh.sync.stop(a.id)

    env.ms.refresh_fails = True
    with pytest.raises(AuthExpired):
        await env.mh.sync.worker(a.id).sync_once()
    assert env.rows()[0].state is AccountState.NEEDS_REAUTH
    with pytest.raises(ValidationError, match="Google or Microsoft"):
        await env.mh.accounts.reauthenticate(a.id, "pw")
    env.ms.refresh_fails = False

    # Another Microsoft account on this account's button is refused; nothing changes.
    other = env.graph.add_user("other@uni.test")
    page = await env.landing(await env.sign_in(other, f"?account_id={a.id}"))
    assert "different account" in page
    assert len(env.rows()) == 1

    # The right account, even with ?connection=imap, keeps the Graph kind and its settings.
    page = await env.landing(await env.sign_in(user, f"?account_id={a.id}&connection=imap"))
    assert "Signed in with Microsoft again" in page
    assert env.ms.begun[-1]["login_hint"] == user.email
    assert env.ms.begun[-1]["scopes"] == list(GRAPH_SCOPES)
    [b] = env.rows()
    assert b.id == a.id and b.kind is AccountKind.GRAPH
    assert b.config == a.config
    assert b.state in (AccountState.SYNCING, AccountState.IDLE) and b.last_error is None
    assert env.store.get(b.secret_ref) is not None

    # A plain new sign-in as the same user signs the same account in again.
    page = await env.landing(await env.sign_in(user))
    assert "Signed in with Microsoft again" in page
    assert len(env.rows()) == 1


async def test_t_acc_01_graph_and_imap_choice(env: Env) -> None:
    await env.start("?connection=imap")
    assert "https://outlook.office.com/IMAP.AccessAsUser.All" in env.ms.begun[-1]["scopes"]
    await env.start("?connection=graph")
    assert env.ms.begun[-1]["scopes"] == list(GRAPH_SCOPES)
    await env.start("?connection=nonsense")
    assert env.ms.begun[-1]["scopes"] == list(GRAPH_SCOPES)


async def test_t_acc_01_graph_without_mailbox_stores_nothing(env: Env) -> None:
    user = env.graph.add_user("nomail@uni.test")
    user.has_mailbox = False
    page = await env.landing(await env.sign_in(user))
    assert "Signed in, but the mailbox could not be opened" in page
    assert "no Outlook mailbox" in page
    assert env.rows() == []
    assert env.store._load() == {}


async def test_t_acc_01_graph_admin_consent_request_lists_graph_permissions(env: Env) -> None:
    state = await env.start()
    r = await env.callback.get(
        "/auth/microsoft/callback",
        params={
            "state": state,
            "error": "access_denied",
            "error_description": "AADSTS65001: The user or administrator has not consented.",
        },
    )
    page = await env.landing(r)
    assert 'data-ms-problem="admin_consent"' in page
    assert "Microsoft Graph" in page and "Mail.ReadWrite" in page
    assert env.rows() == []


# -- adapter behaviour on the hub -----------------------------------------------------------


@pytest.fixture
def backend() -> GraphBackend:
    return GraphBackend()


def use_page_size(hub: Hub, backend: GraphBackend, size: int) -> None:
    def build(account: Account, secret: str) -> GraphMailProvider:
        config = dict(account.config)
        tokens = graph_tokens(config, secret, None, backend.router.transport, backend.ms)
        return GraphMailProvider(graph_api(tokens, backend.router.transport), page_size=size)

    hub.builders[AccountKind.GRAPH] = build


def rows(hub: Hub, r: Remote) -> list[Message]:
    return hub.messages(r.account_id)


def folder_of(hub: Hub, r: Remote, role: str) -> Folder:
    with hub.sessions() as s:
        f = s.scalar(select(Folder).where(Folder.account_id == r.account_id, Folder.role == role))
    assert f is not None
    return f


async def test_t_sync_04_graph_token_expires_on_page_3(hub: Hub, backend: GraphBackend) -> None:
    now = hub.clock.now()
    r = await backend.new_account(hub)
    use_page_size(hub, backend, 5)
    mids = [make_msgid(domain="g.test") for _ in range(23)]
    for i, mid in enumerate(mids):
        when = now - timedelta(hours=i + 1)
        backend.add(r, make_raw(f"m{i}", date=when, msgid=mid), when=when)

    skip_calls: list[str] = []

    def on_page_3(method: str, path: str, query: dict[str, str]) -> bool:
        if path.endswith("/messages/delta") and "$skiptoken" in query:
            skip_calls.append(query["$skiptoken"])
            return len(skip_calls) == 2  # page 1 has no skiptoken; this is page 3
        return False

    backend.fake.expire_token_when(on_page_3)
    assert await hub.sync(r.account_id) is True

    got = [m.message_id_header for m in rows(hub, r)]
    assert sorted(got) == sorted(mids)  # none missing, none twice
    assert backend.ms.forced_refreshes == 1
    provider = hub.worker(r.account_id)._provider()
    assert isinstance(provider, GraphMailProvider) and provider.api.refreshes == 1
    tokens = Counter(q["$skiptoken"] for m, p, q in backend.fake.calls if "$skiptoken" in q)
    assert tokens[skip_calls[1]] == 2  # page 3 asked again with the new token
    assert hub.fts_rows() == 23
    assert await hub.sync(r.account_id) is False
    assert backend.ms.forced_refreshes == 1


async def test_s5_graph_delta_410_resync_keeps_rows_and_tags(
    hub: Hub, backend: GraphBackend
) -> None:
    now = hub.clock.now()
    r = await backend.new_account(hub)
    a, b, c = (make_msgid(domain="g.test") for _ in range(3))
    for i, mid in enumerate((a, b, c)):
        backend.add(r, make_raw(f"keep {i}", date=now, msgid=mid), when=now - timedelta(hours=i))
    old_when = now - timedelta(days=500)
    backend.add(r, make_raw("ancient orchid", date=old_when), when=old_when)
    await hub.sync(r.account_id)
    assert await hub.worker(r.account_id).server_search(ServerQuery(text=("orchid",)))
    before = {m.message_id_header: m.id for m in rows(hub, r)}
    assert len(before) == 4

    tags = TagService(hub.sessions, hub.clock)
    urgent = tags.create("Urgent").id
    tags.tag_messages([before[a]], urgent)

    backend.delete(r, b)
    backend.set_flags(r, c, flagged=True)
    d = make_msgid(domain="g.test")
    backend.add(r, make_raw("new after expiry", date=now, msgid=d), when=now)
    backend.fake.expire_delta(r.handle)

    assert await hub.sync(r.account_id) is True
    after = {m.message_id_header: m for m in rows(hub, r)}
    assert set(after) == (set(before) - {b}) | {d}
    for mid in set(before) - {b}:
        assert after[mid].id == before[mid]  # same rows, by remote id
    assert after[c].is_flagged
    assert tags.tags_for([before[a]])[before[a]][0].name == "Urgent"
    inbox = folder_of(hub, r, "inbox")
    assert inbox.cursor is not None and not inbox.cursor["resync"]
    fresh = [
        q
        for m, p, q in backend.fake.calls
        if p == f"/mailFolders/{inbox.remote_id}/messages/delta" and "$filter" in q
    ]
    assert len(fresh) == 2  # the first sync and the restart after 410
    assert await hub.sync(r.account_id) is False


async def test_s5_graph_move_gets_new_id_and_keeps_row_and_tags(
    hub: Hub, backend: GraphBackend
) -> None:
    now = hub.clock.now()
    r = await backend.new_account(hub)
    a, b = make_msgid(domain="g.test"), make_msgid(domain="g.test")
    backend.add(r, make_raw("move me", date=now, msgid=a), when=now)
    backend.add(r, make_raw("stay", date=now, msgid=b), when=now)
    await hub.sync(r.account_id)
    row = next(m for m in rows(hub, r) if m.message_id_header == a)
    old_remote = row.remote_id
    tags = TagService(hub.sessions, hub.clock)
    tag = tags.create("Keep").id
    tags.tag_messages([row.id], tag)
    trash = folder_of(hub, r, "trash")

    hub.actions.move([row.id], trash.id)
    await hub.sync(r.account_id)  # replays the move: Graph gives the message a new id
    user: GraphUser = r.handle
    moved = user.by_message_id(a, "deleteditems")
    assert moved.id != old_remote
    await hub.sync(r.account_id)  # the next delta brings it under its new id

    now_rows = {m.message_id_header: m for m in rows(hub, r)}
    assert len(rows(hub, r)) == 2
    assert now_rows[a].id == row.id
    assert now_rows[a].folder_id == trash.id
    assert now_rows[a].remote_id == moved.id
    assert tags.tags_for([row.id])[row.id][0].name == "Keep"

    # Deleting it from Trash deletes it for good (permanentDelete).
    result = hub.actions.bulk([row.id], "delete")
    assert not result.errors
    await hub.sync(r.account_id)
    assert backend.state(r, "trash") == {}
    await hub.sync(r.account_id)
    assert {m.message_id_header for m in rows(hub, r)} == {b}


async def test_s5_graph_child_folders_and_roles(hub: Hub, backend: GraphBackend) -> None:
    r = await backend.new_account(hub)
    user: GraphUser = r.handle
    projects = user.add_folder("Projects", "inbox")
    year = user.add_folder("2026", projects)
    await hub.sync(r.account_id)
    with hub.sessions() as s:
        folders = {
            f.name: f.role
            for f in s.scalars(select(Folder).where(Folder.account_id == r.account_id))
        }
    assert folders == {
        "Inbox": "inbox",
        "Inbox/Projects": None,
        "Inbox/Projects/2026": None,
        "Sent Items": "sent",
        "Deleted Items": "trash",
        "Drafts": "drafts",
        "Junk Email": "junk",
        "Archive": "archive",
    }
    assert await hub.sync(r.account_id) is False
    # A folder deleted on the server is marked gone on the next pass.
    user.remove_folder(year)
    assert await hub.sync(r.account_id) is True
    with hub.sessions() as s:
        gone = s.scalar(select(Folder.gone).where(Folder.remote_id == year))
    assert gone is True


async def test_s5_graph_search_unread_and_limit(hub: Hub, backend: GraphBackend) -> None:
    now = hub.clock.now()
    r = await backend.new_account(hub)
    for i in range(5):
        when = now - timedelta(days=400 + i)
        backend.add(r, make_raw(f"tulip {i}", date=when), when=when, seen=i % 2 == 0)
    await hub.sync(r.account_id)
    provider = hub.worker(r.account_id)._provider()
    inbox = folder_of(hub, r, "inbox").remote_id
    ids = await provider.search(inbox, ServerQuery(subject=("tulip",), limit=3))
    user: GraphUser = r.handle
    subjects = [user.messages[i].parsed["Subject"] for i in ids]
    assert subjects == ["tulip 2", "tulip 1", "tulip 0"]  # newest 3, oldest first
    unread = await provider.search(inbox, ServerQuery(subject=("tulip",), unread=True))
    assert sorted(user.messages[i].parsed["Subject"] for i in unread) == ["tulip 1", "tulip 3"]
    assert await provider.search(inbox, ServerQuery(subject=("daisy",))) == []
    headers = await provider.fetch_headers(inbox, unread)
    assert [h.remote_id for h in headers] == unread


async def test_s5_graph_throttling_and_watch(hub: Hub, backend: GraphBackend) -> None:
    r = await backend.new_account(hub)
    user: GraphUser = r.handle
    provider = hub.worker(r.account_id)._provider()
    assert isinstance(provider, GraphMailProvider)
    backend.fake.inject(len(backend.fake.calls) + 1, 429, {"Retry-After": "7"})
    with pytest.raises(RateLimited) as err:
        await provider.list_folders()
    assert err.value.retry_after == 7

    looks: list[float] = []

    async def sleeper(seconds: float) -> None:
        looks.append(seconds)
        if len(looks) == 3:  # something arrives between the 2nd and 3rd look
            user.add_message(make_raw("ping"))

    provider._sleep = sleeper
    inbox = RemoteFolder(user.folder_id("inbox"), "Inbox", "inbox")
    watcher = provider.watch(inbox)
    hint = await asyncio.wait_for(anext(watcher), 5)
    assert hint.folder == inbox.remote_id
    assert looks == [60.0, 60.0, 60.0]
    await watcher.aclose()


async def test_s5_graph_check_and_send_mime(backend: GraphBackend) -> None:
    user = backend.fake.add_user("check@uni.test")
    config = graph_config(user.email)
    tokens = graph_tokens(config, token_store(user), None, backend.router.transport, backend.ms)
    assert await check_graph(config, tokens, backend.router.transport) is None
    sends = [c for c in backend.fake.calls if c[0] == "POST"]
    assert sends == []
    user.has_mailbox = False
    with pytest.raises(ValidationError, match="no Outlook mailbox"):
        await check_graph(config, tokens, backend.router.transport)
    bad = graph_tokens(
        config,
        json.dumps({"user": user.email, "token": "nope", "rt": 1}),
        None,
        backend.router.transport,
        backend.ms,
    )
    with pytest.raises(AuthExpired):
        await check_graph(config, bad, backend.router.transport)
