"""Search against GreenMail: T-SRCH-01 (fields and scope), T-SRCH-03 (Arabic), T-SRCH-06
(server results merged without duplicates), plus the IMAP adapter's UTF-8 server search."""

from __future__ import annotations

from datetime import timedelta
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

import pytest
from sqlalchemy import func, select
from starlette.testclient import TestClient

from mailhub.domain.scope import AccountScope
from mailhub.domain.search_query import ServerQuery
from mailhub.services.search import SearchService
from mailhub.storage.models import Folder, Message
from tests.fixtures.corpus import PDF_MIN
from tests.greenmail import GreenMail
from tests.integration.conftest import Hub
from tests.integration.test_s1_accounts import add
from tests.integration.test_s2_reader import service as reader_service

pytestmark = pytest.mark.integration


def raw_with(
    subject: str,
    body: str,
    *,
    sender: str = "Someone <someone@remote.test>",
    to: str = "me@local.test",
    attachment: str | None = None,
    when=None,  # type: ignore[no-untyped-def]
    msgid: str | None = None,
) -> bytes:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = to
    m["Subject"] = subject
    m["Message-ID"] = msgid or make_msgid(domain="test.local")
    if when is not None:
        m["Date"] = format_datetime(when)
    m.set_content(body)
    if attachment:
        m.add_attachment(PDF_MIN, maintype="application", subtype="pdf", filename=attachment)
    return m.as_bytes()


async def open_all(hub: Hub, account_id: int) -> None:
    svc = reader_service(hub)
    for m in hub.messages(account_id):
        await svc.open(m.id, AccountScope.all(), mark_read=False)


def searcher_for(hub: Hub):  # type: ignore[no-untyped-def]
    async def search(
        account_id: int, query: ServerQuery, folders: frozenset[int] | None
    ) -> list[int]:
        return await hub.worker(account_id).server_search(query, folders)

    return search


def subjects(page) -> list[str]:  # type: ignore[no-untyped-def]
    return sorted(h.row.subject for h in page.items)


async def test_t_srch_01_each_field_found_within_scope(hub: Hub, greenmail: GreenMail) -> None:
    box_a, box_b = greenmail.new_mailbox(), greenmail.new_mailbox()
    now = hub.clock.now()
    for raw in (
        raw_with("alphasubj meeting", "nothing special"),
        raw_with("plain two", "the betabody is here"),
        raw_with("plain three", "x", sender="Gamma Person <gammasender@remote.test>"),
        raw_with("plain four", "x", to="Delta <deltarcpt@remote.test>"),
        raw_with("plain five", "x", attachment="epsilonfile.pdf"),
    ):
        greenmail.append(box_a, raw, when=now)
    greenmail.append(
        box_b,
        raw_with(
            "alphasubj betabody gammasender deltarcpt epsilonfile",
            "x",
            sender="gammasender@b.test",
        ),
        when=now,
    )
    a, b = await add(hub, box_a), await add(hub, box_b)
    await hub.sync(a)
    await hub.sync(b)
    await open_all(hub, a)  # bodies and attachment names are indexed on first open
    await open_all(hub, b)
    svc = SearchService(hub.sessions)
    only_a = AccountScope.of(a)
    expected = {
        "alphasubj": "alphasubj meeting",
        "betabody": "plain two",
        "gammasender": "plain three",
        "deltarcpt": "plain four",
        "epsilonfile": "plain five",
    }
    for term, subject in expected.items():
        page = svc.search(only_a, term)
        assert subjects(page) == [subject], term
        assert all(h.row.account_id == a for h in page.items)
        both = svc.search(AccountScope.all(), term)
        assert {h.row.account_id for h in both.items} == {a, b}, term
        only_b = svc.search(AccountScope.of(b), term)
        assert [h.row.account_id for h in only_b.items] == [b], term
    body_hit = svc.search(only_a, "betabody").items[0]
    assert ("betabody", True) in body_hit.snippet.segments


ARABIC_SUBJECT = "مَرْحَبًا بِكُمْ في Mailhub 2026"
ARABIC_BODY = "نَصٌّ عَرَبِيٌّ مع English words: أهلاً وسهلاً بالمدرسة"


async def _arabic(hub: Hub, greenmail: GreenMail) -> tuple[int, int]:
    box = greenmail.new_mailbox()
    greenmail.append(
        box,
        raw_with(ARABIC_SUBJECT, ARABIC_BODY, sender="سارة <sara@remote.test>"),
        when=hub.clock.now(),
    )
    a = await add(hub, box)
    await hub.sync(a)
    await open_all(hub, a)
    [m] = hub.messages(a)
    return a, m.id


async def test_t_srch_03_arabic_without_diacritics_and_alef_forms(
    hub: Hub, greenmail: GreenMail
) -> None:
    _, mid = await _arabic(hub, greenmail)
    svc = SearchService(hub.sessions)
    for q in (
        "مرحبا",  # subject without tashkeel
        "مَرْحَبًا",  # with
        "بكم mailhub",  # mixed RTL/LTR
        "اهلا",  # plain alef for أ
        "إهلا",  # another alef form
        "آهلا",
        "عربي",
        "بالمدرسه",  # taa marbuta typed as heh
        "english",
        "ساره",  # sender
    ):
        assert [h.row.id for h in svc.search(AccountScope.all(), q).items] == [mid], q

    hit = svc.search(AccountScope.all(), "مرحبا").items[0]
    assert hit.subject.text == ARABIC_SUBJECT  # the original, diacritics kept
    assert ("مَرْحَبًا", True) in hit.subject.segments
    body = svc.search(AccountScope.all(), "اهلا").items[0]
    assert ("أهلاً", True) in body.snippet.segments
    assert body.snippet.text in ARABIC_BODY  # cut from the original body


async def test_t_srch_03_arabic_snippet_rendered_rtl_safe(
    hub: Hub, greenmail: GreenMail, browser: TestClient
) -> None:
    await _arabic(hub, greenmail)
    r = browser.get("/ui/search", params={"q": "مرحبا"})
    assert r.status_code == 200
    html = r.text
    assert '<span class="subject-text" dir="auto">' in html
    assert "<mark>مَرْحَبًا</mark>" in html
    assert '<span class="snippet" dir="auto">' in html
    assert 'value="مرحبا"' in html  # the top bar keeps the query


async def test_t_srch_06_server_hits_merge_without_duplicates(
    hub: Hub, greenmail: GreenMail
) -> None:
    now = hub.clock.now()
    box_a, box_b = greenmail.new_mailbox(), greenmail.new_mailbox()
    shared = make_msgid(domain="shared.test")
    recent = raw_with("recent orchid", "fresh", when=now - timedelta(days=1), msgid=shared)
    ancient_when = now - timedelta(days=500)  # outside the 365-day sync window
    greenmail.append(box_a, recent, when=now - timedelta(days=1))
    greenmail.append(box_a, raw_with("ancient orchid", "old", when=ancient_when), when=ancient_when)
    greenmail.append(box_a, raw_with("unrelated", "a secretbodyword inside", when=now), when=now)
    greenmail.append(box_b, recent, when=now - timedelta(days=1))  # same Message-ID
    a, b = await add(hub, box_a), await add(hub, box_b)
    await hub.sync(a)
    await hub.sync(b)
    assert hub.message_count() == 3  # the ancient one is outside the window

    svc = SearchService(hub.sessions, searcher_for(hub))
    local = svc.search(AccountScope.all(), "orchid")
    assert sorted((h.row.account_id, h.row.subject) for h in local.items) == [
        (a, "recent orchid"),
        (b, "recent orchid"),
    ]

    res = await svc.search_server(AccountScope.all(), "orchid")
    assert res.unavailable == []
    assert sorted(res.searched) == sorted([a, b])
    assert [(h.row.account_id, h.row.subject, h.source) for h in res.items] == [
        (a, "ancient orchid", "server")
    ]
    assert hub.message_count() == 4
    assert "mail.changed" in hub.bus.kinds()

    def per_account_dupes() -> int:
        with hub.sessions() as s:
            q = (
                select(Message.account_id, Message.message_id_header, func.count())
                .group_by(Message.account_id, Message.message_id_header)
                .having(func.count() > 1)
            )
            return len(s.execute(q).all())

    assert per_account_dupes() == 0
    # Again: everything is local now, the server adds nothing and nothing is inserted twice.
    again = await svc.search_server(AccountScope.all(), "orchid")
    assert again.items == []
    assert hub.message_count() == 4
    now_local = svc.search(AccountScope.all(), "orchid")
    assert sorted((h.row.account_id, h.row.subject) for h in now_local.items) == sorted(
        [(a, "ancient orchid"), (a, "recent orchid"), (b, "recent orchid")]
    )
    # The same Message-ID in two accounts stays two rows.
    assert sum(1 for h in now_local.items if h.row.message_id_header == shared) == 2

    # A body word in a message whose body is not cached: only the server finds it, and the
    # existing row is returned, not a copy.
    assert svc.search(AccountScope.all(), "secretbodyword").items == []
    body_hits = await svc.search_server(AccountScope.of(a), "secretbodyword")
    assert [h.row.subject for h in body_hits.items] == ["unrelated"]
    assert hub.message_count() == 4
    assert per_account_dupes() == 0

    # The folder's sync position is untouched; the next sync keeps the old message.
    await hub.sync(a)
    assert hub.message_count() == 4
    with hub.sessions() as s:
        inbox = s.scalar(select(Folder).where(Folder.account_id == a, Folder.role == "inbox"))
        assert inbox is not None and inbox.cursor is not None
        assert inbox.cursor["initial_done"]


async def test_t_srch_06_server_search_utf8_and_filters(hub: Hub, greenmail: GreenMail) -> None:
    now = hub.clock.now()
    box = greenmail.new_mailbox()
    old = now - timedelta(days=600)
    greenmail.append(
        box, raw_with("تقرير قديم", "محتوى report", sender="bob@remote.test", when=old), when=old
    )
    greenmail.append(
        box, raw_with("report other", "محتوى", sender="ann@remote.test", when=old), when=old
    )
    a = await add(hub, box)
    await hub.sync(a)
    assert hub.message_count() == 0
    worker = hub.worker(a)
    # GreenMail's FROM matches whole addresses only (RFC 3501 servers match substrings).
    ids = await worker.server_search(
        ServerQuery(text=("محتوى", "report"), from_=("bob@remote.test",))
    )
    assert len(ids) == 1
    ids2 = await worker.server_search(ServerQuery(subject=("تقرير",), text=("محتوى",)))
    assert ids2 == ids
    assert await worker.server_search(ServerQuery(text=("محتوى",), since=now.date())) == []
    both = await worker.server_search(ServerQuery(text=("محتوى",)))
    assert len(both) == 2
    assert hub.message_count() == 2
    with hub.sessions() as s:
        inbox = s.scalar(select(Folder).where(Folder.account_id == a, Folder.role == "inbox"))
        assert inbox is not None
        none = await worker.server_search(ServerQuery(text=("محتوى",)), frozenset({inbox.id + 999}))
    assert none == []
