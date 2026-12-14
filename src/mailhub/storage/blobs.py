"""On-disk blob cache with a byte limit (Sprint 4: attachment bytes).

* Entries are files ``<root>/<sha256(key)[:40]>.bin``. Keys are built by the caller from
  database ids and remote ids; the file name is a hash of the key, so no path is ever built
  from a name that came in a mail or a request.
* A write goes to a temporary file in ``<root>/.tmp`` and is renamed into place only once it is
  complete (``os.replace`` is atomic). A failed or cancelled fetch removes its temporary file,
  so the cache never holds a partial entry.
* Least recently used entries (by ``get``/``open``; the order is kept in memory and mirrored in
  each file's mtime so it survives a restart) are evicted until the total is under the limit.
  After a ``put`` the total never exceeds the limit.
* A blob bigger than the whole limit is not kept: it is written to a temporary file that the
  caller serves once and then deletes (``Blob.temporary``).
* Concurrent opens of the same key share one fetch (a per-key ``asyncio.Lock``); the index is
  guarded by a ``threading.Lock`` so threads can read it too.

The cache is safe to delete at any time; files left in ``.tmp`` are removed on start.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

SUFFIX = ".bin"
TMP_DIR = ".tmp"


@dataclass(frozen=True)
class Blob:
    path: Path
    size: int
    temporary: bool = False  # bigger than the cache: serve once, then delete

    def discard(self) -> None:
        """Delete a temporary blob after it was served (cache entries stay)."""
        if self.temporary:
            with contextlib.suppress(OSError):
                self.path.unlink()


def entry_name(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:40] + SUFFIX


class BlobCache:
    def __init__(self, root: Path, limit_bytes: int) -> None:
        self.root = root
        self.limit = max(0, int(limit_bytes))
        self._tmp = root / TMP_DIR
        self._index: OrderedDict[str, int] = OrderedDict()  # name -> size, oldest first
        self._total = 0
        self._lock = threading.Lock()
        self._key_locks: dict[str, tuple[asyncio.Lock, int]] = {}
        self._load()

    # -- startup ----------------------------------------------------------------------------

    def _load(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._tmp.mkdir(parents=True, exist_ok=True)
        for leftover in self._tmp.iterdir():
            with contextlib.suppress(OSError):
                leftover.unlink()
        entries: list[tuple[int, str, int]] = []
        for p in self.root.iterdir():
            if p.suffix != SUFFIX or not p.is_file():
                continue
            with contextlib.suppress(OSError):
                st = p.stat()
                entries.append((st.st_mtime_ns, p.name, st.st_size))
        with self._lock:
            for _, name, size in sorted(entries):
                self._index[name] = size
                self._total += size
            self._evict_locked(keep=None)

    # -- reading ----------------------------------------------------------------------------

    @property
    def total(self) -> int:
        with self._lock:
            return self._total

    def __contains__(self, key: str) -> bool:
        return (self.root / entry_name(key)).is_file()

    def get(self, key: str) -> Blob | None:
        """The cached blob for ``key`` (marked most recently used), or None."""
        name = entry_name(key)
        path = self.root / name
        with self._lock:
            try:
                st = path.stat()
            except OSError:
                self._forget_locked(name)
                return None
            if name not in self._index:  # written by another process
                self._index[name] = st.st_size
                self._total += st.st_size
            self._index.move_to_end(name)
            now = time.time_ns()
            with contextlib.suppress(OSError):
                os.utime(path, ns=(now, now))
            self._evict_locked(keep=name)
            return Blob(path, st.st_size)

    # -- writing ----------------------------------------------------------------------------

    async def put(self, key: str, data: bytes) -> Blob:
        """Store ``data`` under ``key``; written off the event loop, renamed when complete."""
        tmp = self._new_tmp()
        writer = asyncio.ensure_future(asyncio.to_thread(_write, tmp, data))
        try:
            await asyncio.shield(writer)
            return self._commit(key, tmp, len(data))
        except BaseException:
            # Cancelled: let the writer thread close its file first (Windows cannot delete a
            # file that is still open), then remove it.
            with contextlib.suppress(BaseException):
                await writer
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise

    async def open(self, key: str, fetch: Callable[[], Awaitable[bytes]]) -> Blob:
        """``get(key)``, or on a miss ``fetch()`` and ``put`` it. Concurrent calls for one key
        share a single fetch. If ``fetch`` fails or is cancelled nothing is stored."""
        hit = self.get(key)
        if hit is not None:
            return hit
        lock = self._acquire_key_lock(key)
        try:
            async with lock:
                hit = self.get(key)
                if hit is not None:
                    return hit
                return await self.put(key, await fetch())
        finally:
            self._release_key_lock(key)

    def delete(self, key: str) -> None:
        name = entry_name(key)
        with self._lock:
            self._forget_locked(name)
            with contextlib.suppress(OSError):
                (self.root / name).unlink()

    # -- internals --------------------------------------------------------------------------

    def _new_tmp(self) -> Path:
        self._tmp.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self._tmp, suffix=".part")
        os.close(fd)
        return Path(name)

    def _commit(self, key: str, tmp: Path, size: int) -> Blob:
        if size > self.limit:
            # Never kept: the caller serves this file once and deletes it.
            return Blob(tmp, size, temporary=True)
        name = entry_name(key)
        path = self.root / name
        with self._lock:
            os.replace(tmp, path)
            self._forget_locked(name)
            self._index[name] = size
            self._total += size
            self._evict_locked(keep=name)
        return Blob(path, size)

    def _forget_locked(self, name: str) -> None:
        size = self._index.pop(name, None)
        if size is not None:
            self._total -= size

    def _evict_locked(self, keep: str | None) -> None:
        while self._total > self.limit and self._index:
            name = next(iter(self._index))
            if name == keep:
                if len(self._index) == 1:
                    break
                self._index.move_to_end(name)
                continue
            self._forget_locked(name)
            try:
                (self.root / name).unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:  # pragma: no cover - e.g. a file held open on Windows
                log.warning("attachment cache: could not evict %s: %s", name, exc)

    def _acquire_key_lock(self, key: str) -> asyncio.Lock:
        with self._lock:
            lock, users = self._key_locks.get(key, (None, 0))
            if lock is None:
                lock = asyncio.Lock()
            self._key_locks[key] = (lock, users + 1)
            return lock

    def _release_key_lock(self, key: str) -> None:
        with self._lock:
            lock, users = self._key_locks[key]
            if users <= 1:
                del self._key_locks[key]
            else:
                self._key_locks[key] = (lock, users - 1)


def _write(path: Path, data: bytes) -> None:
    with path.open("wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
