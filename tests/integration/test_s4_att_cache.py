"""T-ATT-06: the attachment cache keeps under its limit, evicts least recently used files,
re-fetches them on demand, and never holds a partial file (failed or cancelled fetch).

The test plan says "limit 100 MB, open 150 MB"; the same proportions are used at a smaller
scale (a 100 KB limit, ten 15 KB attachments) so the test stays fast.
"""

from __future__ import annotations

import asyncio
import os
from email.message import EmailMessage
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import FakeClock
from mailhub.domain.errors import NotFound, ProviderUnavailable
from mailhub.domain.scope import AccountScope
from mailhub.services.attachments import AttachmentService
from mailhub.storage.blobs import TMP_DIR, BlobCache, entry_name
from mailhub.storage.models import Attachment
from tests.fixtures.factories import AccountFactory, FolderFactory, MessageFactory, bind

pytestmark = pytest.mark.integration

KB = 1024
LIMIT = 100 * KB
SIZE = 15 * KB  # ten of them: 150 % of the limit


def raw_with(data: bytes, name: str) -> bytes:
    m = EmailMessage()
    m["From"] = "sender@example.com"
    m["To"] = "me@example.org"
    m["Subject"] = name
    m.set_content("see attached")
    m.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return m.as_bytes()


class FakeServer:
    def __init__(self) -> None:
        self.raws: dict[str, bytes] = {}
        self.calls: list[str] = []
        self.fail: BaseException | None = None
        self.delay = 0.0

    async def fetch_raw(self, account_id: int, folder: str, remote_id: str) -> bytes:
        self.calls.append(remote_id)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        return self.raws[remote_id]


def seed(sessions: sessionmaker[Session], server: FakeServer, n: int) -> list[tuple[int, bytes]]:
    out = []
    with sessions() as s, s.begin():
        bind(s)
        folder = FolderFactory(account=AccountFactory())
        for i in range(n):
            data = os.urandom(SIZE)
            m = MessageFactory(folder=folder, remote_id=str(100 + i))
            server.raws[m.remote_id] = raw_with(data, f"file{i}.bin")
            a = Attachment(
                message_id=m.id,
                account_id=m.account_id,
                part_index=0,
                filename=f"file{i}.bin",
                content_type="application/octet-stream",
                size=SIZE,
            )
            s.add(a)
            s.flush()
            out.append((a.id, data))
    return out


def cache_files(root: Path) -> list[Path]:
    return [p for p in root.iterdir() if p.is_file()]


def cache_bytes(root: Path) -> int:
    return sum(p.stat().st_size for p in cache_files(root))


def tmp_files(root: Path) -> list[Path]:
    return list((root / TMP_DIR).iterdir())


async def test_t_att_06_lru_eviction_and_refetch(
    sessions: sessionmaker[Session], clock: FakeClock, tmp_path: Path
) -> None:
    server = FakeServer()
    items = seed(sessions, server, 10)
    root = tmp_path / "cache"
    svc = AttachmentService(sessions, clock, server.fetch_raw, root, cache_bytes=LIMIT)
    scope = AccountScope.all()

    for att_id, data in items:  # open 150 % of the limit
        c = await svc.content(att_id, scope)
        assert c.path.read_bytes() == data and c.size == SIZE and not c.temporary
        assert cache_bytes(root) <= LIMIT  # never exceeded, after every open
    assert len(server.calls) == 10
    assert len(cache_files(root)) == LIMIT // SIZE  # 6 newest kept
    assert svc.cache is not None and svc.cache.total == cache_bytes(root)

    # The oldest was evicted: reopening fetches it again, and it comes back intact.
    oldest_id, oldest_data = items[0]
    c = await svc.content(oldest_id, scope)
    assert c.path.read_bytes() == oldest_data
    assert len(server.calls) == 11
    assert cache_bytes(root) <= LIMIT

    # Cached now, oldest first: 5 6 7 8 9 0. Opening 5 is a hit (no fetch) and makes it most
    # recently used, so the next eviction takes 6 instead.
    await svc.content(items[5][0], scope)
    assert len(server.calls) == 11
    await svc.content(items[1][0], scope)  # a miss: evicts 6
    assert len(server.calls) == 12
    await svc.content(items[5][0], scope)
    assert len(server.calls) == 12  # still cached
    await svc.content(items[6][0], scope)
    assert len(server.calls) == 13  # evicted, re-fetched on demand
    assert cache_bytes(root) <= LIMIT
    assert tmp_files(root) == []

    # The LRU order survives a restart (kept in each file's mtime).
    again = AttachmentService(sessions, clock, server.fetch_raw, root, cache_bytes=LIMIT)
    assert again.cache is not None and again.cache.total == cache_bytes(root)


async def test_t_att_06_failed_or_cancelled_fetch_leaves_no_partial_entry(
    sessions: sessionmaker[Session], clock: FakeClock, tmp_path: Path
) -> None:
    server = FakeServer()
    [(att_id, data)] = seed(sessions, server, 1)
    root = tmp_path / "cache"
    svc = AttachmentService(sessions, clock, server.fetch_raw, root, cache_bytes=LIMIT)
    scope = AccountScope.all()

    server.fail = ProviderUnavailable("offline")
    with pytest.raises(ProviderUnavailable):
        await svc.content(att_id, scope)
    assert cache_files(root) == [] and tmp_files(root) == []

    server.fail, server.delay = None, 5.0
    task = asyncio.create_task(svc.content(att_id, scope))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cache_files(root) == [] and tmp_files(root) == []

    server.delay = 0.0
    c = await svc.content(att_id, scope)
    assert c.path.read_bytes() == data


async def test_t_att_06_cancel_during_write_leaves_no_partial_entry(tmp_path: Path) -> None:
    cache = BlobCache(tmp_path / "c", 10 * 1024 * 1024)
    big = os.urandom(8 * 1024 * 1024)
    task = asyncio.create_task(cache.put("k", big))
    await asyncio.sleep(0)  # the write is running in a thread
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.5)  # let the writer thread finish with its (unlinked) file
    assert "k" not in cache
    assert cache_files(tmp_path / "c") == [] and tmp_files(tmp_path / "c") == []
    assert cache.total == 0


async def test_t_att_06_concurrent_opens_fetch_once(tmp_path: Path) -> None:
    cache = BlobCache(tmp_path / "c", LIMIT)
    calls = 0
    data = os.urandom(SIZE)

    async def fetch() -> bytes:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return data

    blobs = await asyncio.gather(*(cache.open("same", fetch) for _ in range(8)))
    assert calls == 1
    assert {b.path for b in blobs} == {tmp_path / "c" / entry_name("same")}
    assert all(b.path.read_bytes() == data for b in blobs)
    assert cache.total == SIZE


async def test_t_att_06_file_bigger_than_limit_is_not_kept(tmp_path: Path) -> None:
    root = tmp_path / "c"
    cache = BlobCache(root, LIMIT)
    await cache.put("small", os.urandom(SIZE))
    data = os.urandom(LIMIT + 1)
    blob = await cache.open("huge", lambda: asyncio.sleep(0, data))
    assert blob.temporary and blob.path.read_bytes() == data
    assert "huge" not in cache and "small" in cache  # nothing evicted for it
    assert cache.total == SIZE <= LIMIT
    blob.discard()
    assert not blob.path.exists() and tmp_files(root) == []


async def test_t_att_06_cache_keys_are_hashes(tmp_path: Path) -> None:
    root = tmp_path / "c"
    cache = BlobCache(root, LIMIT)
    blob = await cache.put("../../etc/passwd", b"x")
    assert blob.path.parent == root
    assert blob.path.name == entry_name("../../etc/passwd")
    assert all(ch in "0123456789abcdef" for ch in blob.path.stem)


async def test_t_att_06_missing_part_is_not_found(
    sessions: sessionmaker[Session], clock: FakeClock, tmp_path: Path
) -> None:
    server = FakeServer()
    [(att_id, _)] = seed(sessions, server, 1)
    with sessions() as s, s.begin():
        a = s.get(Attachment, att_id)
        assert a is not None
        a.part_index = 7
    svc = AttachmentService(sessions, clock, server.fetch_raw, tmp_path / "c", cache_bytes=LIMIT)
    with pytest.raises(NotFound):
        await svc.content(att_id, AccountScope.all())
    assert cache_files(tmp_path / "c") == []
    with pytest.raises(NotFound):
        await svc.content(att_id, AccountScope.of(999))
