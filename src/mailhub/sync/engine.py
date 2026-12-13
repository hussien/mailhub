"""SyncEngine: starts and stops one AccountWorker task per active account.

Web accounts (``AccountKind.WEB``, Outlook on the web in the desktop window) have nothing to
sync: they never get a worker.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.storage.models import Account, AccountKind, AccountState
from mailhub.sync.worker import AccountWorker

WorkerFactory = Callable[[int], AccountWorker]


class SyncEngine:
    def __init__(self, sessions: sessionmaker[Session], worker_factory: WorkerFactory) -> None:
        self._sessions = sessions
        self._make = worker_factory
        self.workers: dict[int, AccountWorker] = {}
        self.tasks: dict[int, asyncio.Task[None]] = {}

    def worker(self, account_id: int) -> AccountWorker:
        if account_id not in self.workers:
            self.workers[account_id] = self._make(account_id)
        return self.workers[account_id]

    def _is_web(self, account_id: int) -> bool:
        with self._sessions() as s:
            return s.scalar(select(Account.kind).where(Account.id == account_id)) is AccountKind.WEB

    def start(self, account_id: int) -> None:
        task = self.tasks.get(account_id)
        if task is not None and not task.done():
            return
        if self._is_web(account_id):
            return
        self.tasks[account_id] = asyncio.create_task(
            self.worker(account_id).run(), name=f"sync-{account_id}"
        )

    def kick(self, account_id: int) -> None:
        """Wake a running worker so queued outbox work is sent without waiting for a poll."""
        task = self.tasks.get(account_id)
        worker = self.workers.get(account_id)
        if task is not None and not task.done() and worker is not None:
            worker.kick()

    async def stop(self, account_id: int) -> None:
        task = self.tasks.pop(account_id, None)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        worker = self.workers.pop(account_id, None)
        if worker is not None:
            await worker.close()

    def start_all(self) -> None:
        with self._sessions() as s:
            ids = s.scalars(
                select(Account.id).where(
                    Account.state.not_in([AccountState.PAUSED, AccountState.NEEDS_REAUTH]),
                    Account.kind != AccountKind.WEB,
                )
            ).all()
        for i in ids:
            self.start(i)

    async def stop_all(self) -> None:
        for i in list(self.tasks):
            await self.stop(i)
        for i in list(self.workers):  # workers used on demand only (e.g. body fetch)
            await self.stop(i)

    async def sync_all_once(self) -> dict[int, BaseException | bool]:
        """One pass for every active account, concurrently; failures stay per account."""
        with self._sessions() as s:
            ids = list(
                s.scalars(
                    select(Account.id).where(
                        Account.state != AccountState.PAUSED, Account.kind != AccountKind.WEB
                    )
                ).all()
            )
        results = await asyncio.gather(
            *(self.worker(i).sync_once() for i in ids), return_exceptions=True
        )
        return dict(zip(ids, results, strict=True))
