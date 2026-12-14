"""Inbox tabs (All, To me, Ads, Meetings), end to end on the server side:
T-TAB-05 (the list: any of the chosen tabs, with the scope and the other filters, unread counts),
T-TAB-06 (pages, API and search), T-TAB-07 (sync classifies new mail), T-TAB-08 (older mail is
classified from its headers again), T-TAB-09 (Outlook on the web copies), T-TAB-10 (migration).
"""

from __future__ import annotations

from datetime import timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from mailhub.config import Settings
from mailhub.domain.mail_kinds import InboxTab
from mailhub.domain.scope import AccountScope
from mailhub.domain.web_mail import SELF_NAMES_KEY
from mailhub.services.inbox_tabs import KindsBackfill
from mailhub.services.mail import MailService, MessageFilters
from mailhub.services.reader import ReaderService
from mailhub.storage.db import alembic_config, make_engine, make_sessionmaker, migrate
from mailhub.storage.models import Account, AccountKind, Attachment, Message
from tests.fixtures.factories import AccountFactory, FolderFactory, MessageFactory, bind
from tests.greenmail import GreenMail
from tests.integration.conftest import Hub
from tests.integration.test_s1_accounts import add
from tests.integration.test_s4_web_mail import _api, _web, conv, item, post, rows

pytestmark = pytest.mark.integration

ME1, ME2 = "me_1@mcgill.ca", "me.two@gmail.com"


def seed(s: Session) -> dict[str, Any]:
    """Two accounts and one message of each kind in the first one's inbox."""
    bind(s)
    a = AccountFactory(email=ME1)
    b = AccountFactory(email=ME2)
    fa, fb = FolderFactory(account=a), FolderFactory(account=b)
    ids = {
        "to_me": MessageFactory(folder=fa, subject="to me", to_addrs=f"Me <{ME1}>, x@y.org"),
        "forwarded": MessageFactory(folder=fa, subject="forwarded", to_addrs=ME2.upper()),
        "cc_only": MessageFactory(folder=fa, subject="cc only", to_addrs="x@y.org", cc_addrs=ME1),
        "list": MessageFactory(folder=fa, subject="list", to_addrs="lab@lists.mcgill.ca"),
        "lookalike": MessageFactory(folder=fa, subject="lookalike", to_addrs="me21@mcgill.ca"),
        "ad": MessageFactory(folder=fa, subject="ad", is_ad=True, to_addrs="x@y.org"),
        "meeting": MessageFactory(
            folder=fa, subject="meeting", is_meeting=True, to_addrs=ME1, is_read=True
        ),
        "b_mine": MessageFactory(folder=fb, subject="b mine", to_addrs=ME2),
    }
    s.flush()
    return {"a": a.id, "b": b.id, **{k: m.id for k, m in ids.items()}}


def subjects(
    sessions: sessionmaker[Session], scope: AccountScope, *tabs: InboxTab, **f: Any
) -> set[str]:
    with sessions() as s:
        page = MailService(s).list_messages(
            scope, filters=MessageFilters(tabs=frozenset(tabs), **f), limit=200
        )
        return {r.subject for r in page.items}


# -- T-TAB-05 ----------------------------------------------------------------------------------


def test_t_tab_05_any_of_the_chosen_tabs(sessions: sessionmaker[Session]) -> None:
    with sessions() as s, s.begin():
        ids = seed(s)
    every = AccountScope.all()
    assert len(subjects(sessions, every)) == 8  # All
    # To me: the To line holds any of my addresses (also another account's), never Cc only,
    # a list address or a lookalike
    assert subjects(sessions, every, InboxTab.TO_ME) == {"to me", "forwarded", "meeting", "b mine"}
    assert subjects(sessions, every, InboxTab.ADS) == {"ad"}
    assert subjects(sessions, every, InboxTab.MEETINGS) == {"meeting"}
    # several tabs: the messages of any of them
    assert subjects(sessions, every, InboxTab.ADS, InboxTab.MEETINGS) == {"ad", "meeting"}
    assert subjects(sessions, every, *InboxTab) == {"to me", "forwarded", "meeting", "b mine", "ad"}
    # with the account selection and the other filters
    only_a = AccountScope.of(ids["a"])
    assert subjects(sessions, only_a, InboxTab.TO_ME) == {"to me", "forwarded", "meeting"}
    assert subjects(sessions, AccountScope.of(ids["b"]), InboxTab.ADS) == set()
    assert subjects(sessions, every, InboxTab.TO_ME, unread=True) == {
        "to me",
        "forwarded",
        "b mine",
    }


def test_t_tab_05_unread_counts(sessions: sessionmaker[Session]) -> None:
    with sessions() as s, s.begin():
        ids = seed(s)
    with sessions() as s:
        svc = MailService(s)
        counts = svc.tab_counts(AccountScope.all())
        assert counts == {InboxTab.TO_ME: 3, InboxTab.ADS: 1, InboxTab.MEETINGS: 0}
        # the chosen tabs do not change the counts; the scope and folder do
        chosen = MessageFilters(tabs=frozenset({InboxTab.ADS}))
        assert svc.tab_counts(AccountScope.all(), filters=chosen) == counts
        assert svc.tab_counts(AccountScope.of(ids["b"]))[InboxTab.TO_ME] == 1
        assert svc.tab_counts(AccountScope.all(), folder_role="sent")[InboxTab.TO_ME] == 0


def test_t_tab_05_web_account_names(sessions: sessionmaker[Session]) -> None:
    """Outlook on the web conversations carry recipient names only: the names learned for
    that web account count as "me", on that account's copies only."""
    with sessions() as s, s.begin():
        bind(s)
        web = AccountFactory(
            kind=AccountKind.WEB, email="h.a@mcgill.ca", config={SELF_NAMES_KEY: ["Hussein A"]}
        )
        other = AccountFactory(email="x@gmail.com")
        wf, of = FolderFactory(account=web), FolderFactory(account=other)
        MessageFactory(folder=wf, subject="conv", to_addrs="Hussein A, Bob")
        MessageFactory(folder=wf, subject="not me", to_addrs="Hussein Ab")
        MessageFactory(folder=of, subject="other", to_addrs="Hussein A")
    assert subjects(sessions, AccountScope.all(), InboxTab.TO_ME) == {"conv"}


# -- T-TAB-06 ----------------------------------------------------------------------------------


def test_t_tab_06_inbox_page_tabs(app: Any, browser: TestClient) -> None:
    with app.state.mh.sessions() as s, s.begin():
        seed(s)
    page = browser.get("/ui/inbox/list").text
    assert 'aria-label="Inbox tabs (choose one or several)"' in page
    assert 'data-tab="all" aria-pressed="true"' in page
    assert 'aria-label="3 unread"' in page  # To me
    assert "/ui/inbox/list?folder=inbox&amp;tabs=ads" in page

    page = browser.get("/ui/inbox/list?tabs=ads").text
    assert 'data-tab="ads" aria-pressed="true"' in page
    assert 'data-tab="all" aria-pressed="false"' in page
    assert 'data-tabs="ads"' in page
    assert ">ad<" in page and ">meeting<" not in page
    # a click on Meetings adds it; a click on Ads takes it away
    assert "folder=inbox&amp;tabs=ads%2Cmeetings" in page
    assert 'hx-get="/ui/inbox/list?folder=inbox"' in page

    page = browser.get("/ui/inbox/list?tabs=ads,meetings&unread=1").text
    assert ">ad<" in page and ">meeting<" not in page  # the meeting is read
    assert browser.get("/ui/inbox/list?tabs=spam").status_code == 400
    # deep link from the home page
    assert "tabs=meetings" in browser.get("/?tabs=meetings").text


def test_t_tab_06_api_and_search(app: Any, browser: TestClient) -> None:
    with app.state.mh.sessions() as s, s.begin():
        seed(s)
    r = browser.get("/api/v1/messages", params={"accounts": "all", "tabs": "meetings,ads"})
    assert r.status_code == 200
    assert {m["subject"] for m in r.json()["items"]} == {"ad", "meeting"}

    def search(**params: str) -> set[str]:
        res = browser.get("/api/v1/search", params={"accounts": "all", **params})
        assert res.status_code == 200, res.text
        return {m["subject"] for m in res.json()["items"]}

    assert search(folder="inbox", tabs="to_me") == {"to me", "forwarded", "meeting", "b mine"}
    assert search(folder="inbox", tabs="to_me", unread="true") == {"to me", "forwarded", "b mine"}
    assert search(q="meeting", tabs="ads") == set()
    # the search page: the tabs are checkboxes, kept in the result URLs
    page = browser.get("/ui/search?tabs=to_me&tabs=meetings&folder=inbox").text
    assert 'name="tabs" value="to_me" checked' in page
    assert 'name="tabs" value="ads">' in page
    assert ">forwarded<" in page and ">ad<" not in page
    # the top-bar search box carries the tabs of the list (filled by search.js)
    assert 'name="tabs" value="" disabled data-search-tabs' in page


# -- T-TAB-07 / T-TAB-08 -----------------------------------------------------------------------


def raw(subject: str, to: str, when: Any, msgid: str, **headers: str) -> bytes:
    m = EmailMessage()
    m["From"] = headers.pop("sender", "Alice <alice@example.com>")
    m["To"] = to
    m["Subject"] = subject
    m["Date"] = format_datetime(when)
    m["Message-ID"] = msgid
    m.set_content(f"body of {subject}")
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    return m.as_bytes()


def deliver_kinds(hub: Hub, greenmail: GreenMail, box: Any) -> None:
    when = hub.clock.now() - timedelta(hours=1)
    greenmail.append(
        box,
        raw(
            "Spring sale",
            box.email,
            when,
            f"<ad.{box.login}@t>",
            sender="Shop <newsletter@brand.com>",
            List_Unsubscribe="<https://brand.com/u>",
            List_Unsubscribe_Post="List-Unsubscribe=One-Click",
        ),
        when=hub.clock.now(),
    )
    greenmail.append(
        box,
        raw(
            "Lab meeting",
            box.email,
            when,
            f"<mt.{box.login}@t>",
            Content_Class="urn:content-classes:calendarmessage",
        ),
        when=hub.clock.now(),
    )
    greenmail.append(
        box, raw("Paper draft", box.email, when, f"<p.{box.login}@t>"), when=hub.clock.now()
    )


def kinds(sessions: sessionmaker[Session], account_id: int) -> dict[str, tuple[bool, bool, bool]]:
    with sessions() as s:
        return {
            m.subject: (m.is_ad, m.is_meeting, m.kinds_checked)
            for m in s.scalars(select(Message).where(Message.account_id == account_id))
        }


async def test_t_tab_07_sync_classifies_new_mail(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    acct = await add(hub, box)
    deliver_kinds(hub, greenmail, box)
    await hub.sync(acct)
    assert kinds(hub.sessions, acct) == {
        "Spring sale": (True, False, True),
        "Lab meeting": (False, True, True),
        "Paper draft": (False, False, True),
    }
    with hub.sessions() as s:
        scope = AccountScope.of(acct)
        f = MessageFilters(tabs=frozenset({InboxTab.TO_ME}))
        assert len(MailService(s).list_messages(scope, filters=f).items) == 3


async def test_t_tab_07_body_download_reads_calendar_parts(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    acct = await add(hub, box)
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "Bob <bob@uni.edu>", box.email, "Thesis committee"
    m["Message-ID"] = f"<inv.{box.login}@t>"
    m["Date"] = format_datetime(hub.clock.now())
    m.set_content("Please join")
    m.add_alternative(
        "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:1\r\nEND:VEVENT\r\n"
        "END:VCALENDAR\r\n",
        subtype="calendar",
    )
    greenmail.append(box, m.as_bytes(), when=hub.clock.now())
    await hub.sync(acct)
    # multipart/alternative: the headers alone do not show the calendar part
    assert kinds(hub.sessions, acct)["Thesis committee"] == (False, False, True)

    async def fetch_raw(account_id: int, folder: str, remote_id: str) -> bytes:
        return await hub.worker(account_id).fetch_body(folder, remote_id)

    reader = ReaderService(hub.sessions, hub.clock, hub.actions, fetch_raw, hub.bus)
    with hub.sessions() as s:
        mid = s.scalar(select(Message.id).where(Message.account_id == acct))
    assert mid is not None
    await reader.open(mid, mark_read=False)
    assert kinds(hub.sessions, acct)["Thesis committee"] == (False, True, True)


async def test_t_tab_08_backfill_reads_headers_again(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    acct = await add(hub, box)
    deliver_kinds(hub, greenmail, box)
    await hub.sync(acct)
    with hub.sessions() as s, s.begin():  # as stored before the tabs existed
        s.execute(
            update(Message)
            .where(Message.account_id == acct)
            .values(is_ad=False, is_meeting=False, kinds_checked=False)
        )
        folder_id = s.scalar(select(Message.folder_id).where(Message.account_id == acct))
        ghost = Message(
            account_id=acct,
            folder_id=folder_id,
            remote_id="999999",
            message_id_header="<ghost@t>",
            subject="Ghost",
            date=hub.clock.now(),
            kinds_checked=False,
        )
        s.add(ghost)

    async def fetch(account_id: int, folder: str, remote_ids: list[str]) -> list[tuple[str, bytes]]:
        return await hub.worker(account_id).fetch_headers(folder, remote_ids)

    backfill = KindsBackfill(hub.sessions, fetch, hub.bus, batch=2)
    changed, finished = await backfill.run_account(acct)
    assert (changed, finished) == (2, True)
    assert kinds(hub.sessions, acct) == {
        "Spring sale": (True, False, True),
        "Lab meeting": (False, True, True),
        "Paper draft": (False, False, True),
        "Ghost": (False, False, True),  # not on the server: checked as it is, never asked again
    }
    events = [e for e in hub.bus.history if e.kind == "mail.changed" and e.data.get("message_ids")]
    assert len(events[-1].data["message_ids"]) == 2
    assert await backfill.run_account(acct) == (0, True)


async def test_t_tab_08_backfill_stops_when_offline(hub: Hub, greenmail: GreenMail) -> None:
    from mailhub.domain.errors import ProviderUnavailable

    box = greenmail.new_mailbox()
    acct = await add(hub, box)
    deliver_kinds(hub, greenmail, box)
    await hub.sync(acct)
    with hub.sessions() as s, s.begin():
        s.execute(update(Message).where(Message.account_id == acct).values(kinds_checked=False))

    async def offline(
        account_id: int, folder: str, remote_ids: list[str]
    ) -> list[tuple[str, bytes]]:
        raise ProviderUnavailable("offline")

    assert await KindsBackfill(hub.sessions, offline, hub.bus).run_account(acct) == (0, False)
    assert all(not checked for _, _, checked in kinds(hub.sessions, acct).values())


async def test_t_tab_08_backfill_runs_after_a_sync_pass(hub: Hub) -> None:
    import asyncio

    from mailhub.events import Event

    calls: list[int] = []

    class Spy(KindsBackfill):
        async def run_account(self, account_id: int) -> tuple[int, bool]:
            calls.append(account_id)
            return 0, account_id == 1

    spy = Spy(hub.sessions, None, hub.bus)  # type: ignore[arg-type]
    spy.on_event(Event("sync.status", {"account_id": 1, "state": "syncing"}))
    spy.on_event(Event("mail.changed", {"account_id": 1}))
    spy.on_event(Event("sync.status", {"account_id": 1, "state": "idle"}))
    spy.on_event(Event("sync.status", {"account_id": 2, "state": "idle"}))
    await asyncio.sleep(0.05)
    assert calls == [1, 2]
    spy.on_event(Event("sync.status", {"account_id": 1, "state": "idle"}))  # finished: not again
    spy.on_event(Event("sync.status", {"account_id": 2, "state": "idle"}))
    await asyncio.sleep(0.05)
    assert calls == [1, 2, 2]
    await spy.stop()


# -- T-TAB-09 ----------------------------------------------------------------------------------


def test_t_tab_09_outlook_web_copies(app: Any, browser: TestClient) -> None:
    wid = _web(browser, app, "me@concordia.ca")
    api = _api(app)
    post(
        api,
        wid,
        [
            conv(
                "c1",
                "Lab meeting",
                "2026-03-01T10:00:00Z",
                item_class="IPM.Schedule.Meeting.Request",
            ),
            conv(
                "c2",
                "Weekly digest",
                "2026-03-01T09:00:00Z",
                **{"from": {"name": "Brand", "email": "newsletter@brand.com"}},
                to=[{"name": "Hussein Abdallah", "email": ""}, {"name": "Bob", "email": ""}],
            ),
            conv(
                "c3",
                "Accepted: Lab meeting",
                "2026-03-01T08:00:00Z",
                item_class="IPM.Schedule.Meeting.Resp.Pos",
            ),
            item(
                "i4",
                "c4",
                "Paper",
                "2026-03-01T07:00:00Z",
                "<p>hi</p>",
                to=[{"name": "Hussein Abdallah", "email": "ME@concordia.ca"}],
            ),
        ],
    )
    got = {m.subject: (m.is_ad, m.is_meeting, m.kinds_checked) for m in rows(app, wid)}
    assert got == {
        "Lab meeting": (False, True, True),
        "Weekly digest": (True, False, True),
        "Accepted: Lab meeting": (False, False, True),
        "Paper": (False, False, True),
    }
    with app.state.mh.sessions() as s:
        a = s.get(Account, wid)
        assert a is not None and a.config[SELF_NAMES_KEY] == ["Hussein Abdallah"]
    # the conversation that names me in its recipients is To me, by the learned name
    to_me = subjects(app.state.mh.sessions, AccountScope.all(), InboxTab.TO_ME)
    assert to_me == {"Weekly digest", "Paper"}
    # a later batch without the item class keeps the meeting flag
    post(api, wid, [conv("c1", "Lab meeting", "2026-03-01T10:00:00Z")])
    assert {m.subject: m.is_meeting for m in rows(app, wid)}["Lab meeting"] is True


def test_t_tab_09_web_batch_item_class_is_checked() -> None:
    from mailhub.domain.web_mail import parse_message as parse_web

    base = {"remote_id": "x", "subject": "s", "date": "2026-03-01T10:00:00Z"}
    assert parse_web({**base, "item_class": "IPM.Note  IPM.Note"}).item_class == "IPM.Note"
    assert parse_web({**base, "item_class": "<script>"}).item_class is None
    assert parse_web({**base, "item_class": 5}).item_class is None
    assert parse_web(base).item_class is None


# -- T-TAB-10 ----------------------------------------------------------------------------------


def test_t_tab_10_migration(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    engine = make_engine(settings.db_url)
    try:
        migrate(engine)
        sessions = make_sessionmaker(engine)
        with sessions() as s, s.begin():
            bind(s)
            inbox = FolderFactory()
            invite = MessageFactory(folder=inbox, subject="invite")
            plain = MessageFactory(folder=inbox, subject="plain")
            web = MessageFactory(
                folder=FolderFactory(account=AccountFactory(kind=AccountKind.WEB)), subject="web"
            )
            s.add(
                Attachment(
                    message_id=invite.id,
                    account_id=invite.account_id,
                    part_index=0,
                    filename="invite.ics",
                    content_type="application/octet-stream",
                )
            )
            ids = (invite.id, plain.id, web.id)
        cfg = alembic_config(str(engine.url))
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "0013")
        migrate(engine)
        with sessions() as s:
            got = [
                (m.is_ad, m.is_meeting, m.kinds_checked)
                for m in (s.get(Message, i) for i in ids)
                if m is not None
            ]
            assert s.scalar(select(Attachment.id)) is not None  # children kept
        assert got == [(False, True, False), (False, False, False), (False, False, True)]
    finally:
        engine.dispose()


def _db_at_0012(tmp_path: Path) -> Any:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    engine = make_engine(settings.db_url)
    cfg = alembic_config(str(engine.url))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0012")
    return engine, cfg


@pytest.mark.parametrize("ran", ["api_calendars", "inbox_tabs"])
def test_t_tab_10_database_stamped_0013_by_either_migration(tmp_path: Path, ran: str) -> None:
    """For a while main had two migrations numbered 0013. A database stamped 0013 by either
    of them upgrades to the head with both changes."""
    engine, cfg = _db_at_0012(tmp_path)
    try:
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            if ran == "api_calendars":
                command.upgrade(cfg, "0013")
            else:  # the old inbox tabs "0013": its columns, then the stamp
                for col in ("is_ad", "is_meeting", "kinds_checked"):
                    conn.exec_driver_sql(
                        f"ALTER TABLE message ADD COLUMN {col} BOOLEAN NOT NULL DEFAULT 0"
                    )
                conn.exec_driver_sql("UPDATE alembic_version SET version_num = '0013'")
        migrate(engine)
        with engine.connect() as conn:
            msg = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(message)")}
            cal = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(calendar)")}
            ev = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(calendar_event)")}
            version = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
        assert {"is_ad", "is_meeting", "kinds_checked"} <= msg
        assert {"remote_id", "can_write", "is_primary", "sync_token", "window_end"} <= cal
        assert {"remote_id", "etag", "series_id"} <= ev
        assert version == "0014"
    finally:
        engine.dispose()


def test_t_tab_10_api_calendars_migration_keeps_events(tmp_path: Path) -> None:
    """0013 adds calendar columns in place: copying the table used to delete every event
    through ON DELETE CASCADE."""
    engine, cfg = _db_at_0012(tmp_path)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO calendar (id, source, name, shown, created_at) "
                "VALUES (1, 'local', 'Mine', 1, '2026-01-01 00:00:00')"
            )
            conn.exec_driver_sql(
                "INSERT INTO calendar_event (calendar_id, uid, recurrence_id, summary, location,"
                ' description, start, "end", all_day, cancelled, organizer, updated_at) VALUES'
                " (1, 'u1', '', 'Dentist', '', '', '2026-01-02 10:00:00', '2026-01-02 11:00:00',"
                " 0, 0, '', '2026-01-01 00:00:00')"
            )
        migrate(engine)
        with engine.begin() as conn:
            assert conn.exec_driver_sql("SELECT summary FROM calendar_event").scalar() == "Dentist"
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "0012")
            assert conn.exec_driver_sql("SELECT count(*) FROM calendar_event").scalar() == 1
    finally:
        engine.dispose()
