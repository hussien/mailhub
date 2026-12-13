"""SearchService on a seeded database (no mail server): T-SRCH-04 (filters against a Python
oracle), T-SRCH-05 (server search timeout), ranking, paging, snippets, tags, migration 0005."""

from __future__ import annotations

import asyncio
import itertools
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from mailhub.domain.errors import ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.domain.search_query import ServerQuery
from mailhub.services.search import SearchFilters, SearchService
from mailhub.storage import fts
from mailhub.storage.models import (
    AccountState,
    Folder,
    Message,
    MessageBody,
    MessageTag,
    Tag,
)
from tests.fixtures.factories import AccountFactory, FolderFactory, MessageFactory, bind

pytestmark = pytest.mark.integration

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
SENDERS = ["Alice <alice@example.com>", "Bob <bob@corp.test>", "Carol <carol@example.com>"]
RCPTS = ["me@home.test", "team@corp.test", "me@home.test, boss@corp.test"]
ATTS: list[list[dict[str, Any]] | None] = [
    None,  # body not cached
    [],  # cached, no attachments
    [{"filename": "q1.pdf", "content_type": "application/pdf", "inline": False}],
    [{"filename": "photo.PNG", "content_type": "image/png", "inline": False}],
    [{"filename": "scan.bin", "content_type": "application/pdf", "inline": False}],
    [{"filename": "logo.pdf", "content_type": "application/pdf", "inline": True}],
    [{"filename": "files.zip", "content_type": "application/zip", "inline": False}],
]


@dataclass
class Row:
    id: int
    account_id: int
    folder_id: int
    role: str
    from_addr: str
    to_addrs: str
    date: datetime
    is_read: bool
    is_flagged: bool
    has_attachments: bool
    atts: list[dict[str, Any]] | None
    tags: set[int]


@dataclass
class Corpus:
    sessions: sessionmaker[Session]
    accounts: list[int]
    rows: list[Row]
    tags: list[int]
    folders: dict[tuple[int, str], int]


def add_message(s: Session, folder: Folder, **kw: Any) -> Message:
    body_text = kw.pop("body", "")
    atts = kw.pop("atts", None)
    m = MessageFactory(folder=folder, account_id=folder.account_id, folder_id=folder.id, **kw)
    names = ""
    if atts is not None:
        s.add(
            MessageBody(message_id=m.id, text=body_text, html="", attachments=atts, fetched_at=T0)
        )
        m.body_fetched = True
        names = " ".join(a["filename"] for a in atts if not a.get("inline"))
    fts.index_message(
        s,
        m.id,
        subject=m.subject,
        sender=m.from_addr,
        recipients=f"{m.to_addrs} {m.cc_addrs}".strip(),
        body=body_text if atts is not None else "",
        attachment_names=names,
    )
    return m


@pytest.fixture
def corpus(sessions: sessionmaker[Session]) -> Corpus:
    rows: list[Row] = []
    with sessions() as s, s.begin():
        bind(s)
        tag_ids = []
        for name in ("work", "urgent"):
            t = Tag(name=name, name_key=name, color="#ff0000", created_at=T0)
            s.add(t)
            s.flush()
            tag_ids.append(t.id)
        accounts = [AccountFactory() for _ in range(3)]
        folders: dict[tuple[int, str], int] = {}
        for a in accounts:
            for role in ("inbox", "sent", "archive"):
                f = FolderFactory(account=a, remote_id=role.upper(), name=role.title(), role=role)
                folders[(a.id, role)] = f.id
        combos = itertools.product(range(3), ("inbox", "sent", "archive"), range(len(ATTS)))
        for n, (ai, role, att_i) in enumerate(combos):
            a = accounts[ai]
            folder = s.get(Folder, folders[(a.id, role)])
            assert folder is not None
            atts = ATTS[att_i]
            has = bool(atts and any(not x.get("inline") for x in atts)) or (
                atts is None and n % 2 == 0
            )
            m = add_message(
                s,
                folder,
                subject=f"budget review {n}",
                from_addr=SENDERS[n % 3],
                to_addrs=RCPTS[(n // 3) % 3],
                date=T0 - timedelta(days=n),
                is_read=n % 3 == 0,
                is_flagged=n % 4 == 0,
                has_attachments=has,
                body=f"numbers for period {n}",
                atts=atts,
            )
            tags = {t for i, t in enumerate(tag_ids) if n % (i + 2) == 0}
            for t in tags:
                s.add(MessageTag(message_id=m.id, tag_id=t, created_at=T0))
            rows.append(
                Row(
                    m.id,
                    a.id,
                    folder.id,
                    role,
                    m.from_addr,
                    m.to_addrs,
                    m.date,
                    m.is_read,
                    m.is_flagged,
                    has,
                    atts,
                    tags,
                )
            )
        ids = [a.id for a in accounts]
    return Corpus(sessions, ids, rows, tag_ids, folders)


def is_pdf(r: Row) -> bool:
    if r.atts is None:
        return r.has_attachments  # not cached: only the header guess is known
    return any(
        not a.get("inline")
        and (
            a["content_type"].startswith("application/pdf")
            or a["filename"].lower().endswith(".pdf")
        )
        for a in r.atts
    )


ORACLE: dict[str, tuple[dict[str, Any], Any]] = {
    "from": ({"from_": "example.com"}, lambda r: "example.com" in r.from_addr.lower()),
    "to": ({"to": "BOSS@"}, lambda r: "boss@" in r.to_addrs.lower()),
    "after": ({"after": T0 - timedelta(days=20)}, lambda r: r.date >= T0 - timedelta(days=20)),
    "before": ({"before": T0 - timedelta(days=10)}, lambda r: r.date < T0 - timedelta(days=10)),
    "folder": ({"folder": "sent"}, lambda r: r.role == "sent"),
    "unread": ({"unread": True}, lambda r: not r.is_read),
    "flagged": ({"flagged": True}, lambda r: r.is_flagged),
    "has_attachment": ({"has_attachment": True}, lambda r: r.has_attachments),
    "pdf": ({"attachment_type": "pdf"}, is_pdf),
}


def ids_of(svc: SearchService, scope: AccountScope, q: str, f: SearchFilters) -> list[int]:
    out: list[int] = []
    cursor = None
    while True:
        page = svc.search(scope, q, f, cursor=cursor, limit=7)
        out.extend(h.row.id for h in page.items)
        cursor = page.next_cursor
        if cursor is None:
            return out


@pytest.mark.parametrize("name", list(ORACLE))
def test_t_srch_04_each_filter_alone_matches_oracle(corpus: Corpus, name: str) -> None:
    kwargs, pred = ORACLE[name]
    svc = SearchService(corpus.sessions)
    for q in ("", "budget"):
        got = ids_of(svc, AccountScope.all(), q, SearchFilters(**kwargs))
        want = {r.id for r in corpus.rows if pred(r)}
        assert set(got) == want, (name, q)
        assert len(got) == len(set(got))  # paging gives no duplicates
        assert want and len(want) < len(corpus.rows)  # the filter really filters


COMBOS = [
    ("from", "after", "before", "folder", "unread", "flagged", "has_attachment", "pdf"),
    ("from", "before", "pdf"),
    ("after", "folder", "unread"),
    ("flagged", "has_attachment", "to"),
    ("from", "folder", "pdf", "unread"),
]


@pytest.mark.parametrize("combo", COMBOS)
def test_t_srch_04_combined_filters_are_the_intersection(
    corpus: Corpus, combo: tuple[str, ...]
) -> None:
    svc = SearchService(corpus.sessions)
    kwargs: dict[str, Any] = {}
    for name in combo:
        kwargs.update(ORACLE[name][0])
    scope = AccountScope.of(corpus.accounts[0], corpus.accounts[2])
    got = set(ids_of(svc, scope, "budget", SearchFilters(**kwargs)))
    want = {
        r.id
        for r in corpus.rows
        if scope.contains(r.account_id) and all(ORACLE[n][1](r) for n in combo)
    }
    assert got == want


def test_t_srch_04_folder_by_id_and_tags_intersection(corpus: Corpus) -> None:
    svc = SearchService(corpus.sessions)
    fid = corpus.folders[(corpus.accounts[1], "archive")]
    got = set(ids_of(svc, AccountScope.all(), "", SearchFilters(folder=str(fid))))
    assert got == {r.id for r in corpus.rows if r.folder_id == fid}
    work, urgent = corpus.tags
    one = set(ids_of(svc, AccountScope.all(), "", SearchFilters(tag_ids=(work,))))
    assert one == {r.id for r in corpus.rows if work in r.tags}
    both = set(ids_of(svc, AccountScope.all(), "budget", SearchFilters(tag_ids=(work, urgent))))
    assert both == {r.id for r in corpus.rows if {work, urgent} <= r.tags}
    assert both and both < one


def test_t_srch_04_attachment_type_variants(corpus: Corpus) -> None:
    svc = SearchService(corpus.sessions)

    def cached_ids(kind: str) -> set[int]:
        got = set(ids_of(svc, AccountScope.all(), "", SearchFilters(attachment_type=kind)))
        return {i for i in got if next(r for r in corpus.rows if r.id == i).atts is not None}

    def names(ids: set[int]) -> set[str]:
        rows = [r for r in corpus.rows if r.id in ids]
        return {a["filename"] for r in rows for a in (r.atts or [])}

    assert names(cached_ids("pdf")) == {"q1.pdf", "scan.bin"}  # inline logo.pdf not counted
    assert names(cached_ids("image")) == {"photo.PNG"}
    assert names(cached_ids("png")) == {"photo.PNG"}  # extension, case-insensitive
    assert names(cached_ids("application/zip")) == {"files.zip"}
    with pytest.raises(ValidationError):
        SearchFilters(attachment_type="not a type!")


def test_filters_validate_input() -> None:
    with pytest.raises(ValidationError):
        SearchFilters(folder="nope")
    with pytest.raises(ValidationError):
        SearchFilters(after=datetime(2026, 1, 1))  # naive
    assert SearchFilters().is_empty
    assert not SearchFilters(unread=True).is_empty


def test_search_scope_ranking_and_snippets(sessions: sessionmaker[Session]) -> None:
    with sessions() as s, s.begin():
        bind(s)
        f1 = FolderFactory()
        f2 = FolderFactory()
        a = add_message(s, f1, subject="Zebracorn sighting", date=T0, atts=[], body="plain")
        b = add_message(
            s, f1, subject="weekly", date=T0 + timedelta(hours=1), atts=[], body="a zebracorn"
        )
        c = add_message(s, f2, subject="zebracorn too", date=T0, atts=[], body="x")
        ids = (a.id, b.id, c.id, f1.account_id, f2.account_id)
    a_id, b_id, c_id, acc1, acc2 = ids
    svc = SearchService(sessions)
    page = svc.search(AccountScope.of(acc1), "zebra")
    assert [h.row.id for h in page.items] == [a_id, b_id]  # subject outranks body
    assert page.items[0].rank is not None and page.items[0].rank < (page.items[1].rank or 0)
    assert ("Zebracorn", True) in page.items[0].subject.segments
    assert ("zebracorn", True) in page.items[1].snippet.segments
    assert svc.search(AccountScope.of(acc2), "zebra").items[0].row.id == c_id
    assert svc.search(AccountScope.all(), "").items == []  # nothing asked
    assert svc.search(AccountScope.all(), "*").items == []
    with pytest.raises(ValidationError):
        svc.search(AccountScope.all(), "x", limit=0)
    with pytest.raises(ValidationError):
        svc.search(AccountScope.all(), "x", cursor="garbage!")


def test_search_snippet_from_attachment_names_and_preview(sessions: sessionmaker[Session]) -> None:
    with sessions() as s, s.begin():
        bind(s)
        f = FolderFactory()
        atts = [{"filename": "invoice-42.pdf", "content_type": "application/pdf", "inline": False}]
        m1 = add_message(s, f, subject="hello", atts=atts, body="nothing to see")
        m2 = add_message(s, f, subject="other", preview="the kumquat preview")
        fts.index_message(s, m2.id, subject="other", sender="", recipients="", body="kumquat")
        ids = (m1.id, m2.id)
    svc = SearchService(sessions)
    [hit] = svc.search(AccountScope.all(), "invoice").items
    assert hit.row.id == ids[0]
    assert hit.snippet.segments[0] == ("Attachment: ", False)
    assert ("invoice", True) in hit.snippet.segments
    [hit2] = svc.search(AccountScope.all(), "kumquat").items
    assert ("kumquat", True) in hit2.snippet.segments


def test_migration_0005_rebuilds_index_normalized(sessions: sessionmaker[Session]) -> None:
    import importlib

    with sessions() as s, s.begin():
        bind(s)
        f = FolderFactory()
        m = MessageFactory(folder=f, account_id=f.account_id, folder_id=f.id, subject="مَرْحَبًا")
        s.add(
            MessageBody(
                message_id=m.id,
                text="",
                html="<p>أهلاً</p>",
                attachments=[{"filename": "تقرير.pdf", "inline": False}],
                fetched_at=T0,
            )
        )
        # An index row written the old way (raw text).
        s.execute(
            text("INSERT INTO message_fts(rowid, subject) VALUES (:id, :s)"),
            {"id": m.id, "s": "مَرْحَبًا"},
        )
        mid = m.id
    mod = importlib.import_module("mailhub.storage.migrations.versions.0005_fts_normalized")
    with sessions() as s, s.begin():
        conn = s.connection()

        class FakeOp:
            @staticmethod
            def get_bind() -> Any:
                return conn

        mod.op = FakeOp  # type: ignore[attr-defined]
        mod.upgrade()
    svc = SearchService(sessions)
    for q in ("مرحبا", "اهلا", "تقرير"):
        assert [h.row.id for h in svc.search(AccountScope.all(), q).items] == [mid], q


# -- T-SRCH-05: server search timeout ------------------------------------------------------


async def test_t_srch_05_local_results_do_not_wait_for_slow_server(
    sessions: sessionmaker[Session],
) -> None:
    with sessions() as s, s.begin():
        bind(s)
        f1, f2 = FolderFactory(), FolderFactory()
        add_message(s, f1, subject="falafel order")
        a1, a2 = f1.account_id, f2.account_id
    calls: list[tuple[int, ServerQuery]] = []

    async def slow(
        account_id: int, query: ServerQuery, folders: frozenset[int] | None
    ) -> list[int]:
        calls.append((account_id, query))
        if account_id == a1:
            await asyncio.sleep(30)
        return []

    svc = SearchService(sessions, slow, server_timeout=2.0)
    started = time.monotonic()
    page = svc.search(AccountScope.all(), "falafel")
    local_elapsed = time.monotonic() - started
    assert [h.row.subject for h in page.items] == ["falafel order"]
    assert local_elapsed < 1.0  # local search never waits for the 2 s server timeout
    assert calls == []

    started = time.monotonic()
    res = await svc.search_server(AccountScope.all(), "falafel")
    elapsed = time.monotonic() - started
    assert 1.9 < elapsed < 5.0
    assert [u.account_id for u in res.unavailable] == [a1]
    assert "in time" in res.unavailable[0].reason
    assert res.searched == [a2]
    assert {c[0] for c in calls} == {a1, a2}
    assert calls[0][1].text == ("falafel",)


async def test_server_search_reports_failures_and_paused_accounts(
    sessions: sessionmaker[Session],
) -> None:
    from mailhub.domain.errors import AuthExpired, ProviderUnavailable

    with sessions() as s, s.begin():
        bind(s)
        accts = [AccountFactory() for _ in range(4)]
        accts[2].state = AccountState.PAUSED
        accts[3].state = AccountState.NEEDS_REAUTH
        a = [x.id for x in accts]

    async def failing(
        account_id: int, query: ServerQuery, folders: frozenset[int] | None
    ) -> list[int]:
        if account_id == a[0]:
            raise ProviderUnavailable("down")
        raise AuthExpired("nope")

    svc = SearchService(sessions, failing)
    res = await svc.search_server(AccountScope.all(), "x")
    reasons = {u.account_id: u.reason for u in res.unavailable}
    assert reasons == {
        a[0]: "the server cannot be reached",
        a[1]: "sign in again",
        a[2]: "sync is paused",
        a[3]: "sign in again",
    }
    # No text: no server search at all (a date-only search would list whole folders).
    assert await svc.search_server(AccountScope.all(), "", SearchFilters(unread=True)) == (
        type(res)()
    )
    assert await SearchService(sessions).search_server(AccountScope.all(), "x") == type(res)()


def test_server_query_from_filters() -> None:
    from mailhub.domain.search_query import parse_query

    q = SearchService.server_query(
        parse_query('from:ann subject:plan "big deal" x'),
        SearchFilters(
            to="bob",
            after=datetime(2026, 1, 2, tzinfo=UTC),
            before=datetime(2026, 2, 3, 10, tzinfo=UTC),
            unread=True,
        ),
    )
    assert q.text == ("big deal", "x")
    assert q.subject == ("plan",)
    assert q.from_ == ("ann",)
    assert q.to == ("bob",)
    assert str(q.since) == "2026-01-02"
    assert str(q.before) == "2026-02-04"  # a time inside the day widens to the next day
    assert q.unread
