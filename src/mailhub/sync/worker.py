"""AccountWorker: one per account, an independent asyncio task with its own provider,
cursors and back-off, so one failing account never stalls the others (T-SYNC-11)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.errors import AuthExpired, MailhubError, NotFound, RateLimited
from mailhub.domain.search_query import ServerQuery
from mailhub.events import EventBus
from mailhub.providers.base import ChangeSet, MailProvider, RemoteFolder
from mailhub.storage.models import Account, AccountState, Folder, Message, Notification
from mailhub.sync.apply import apply_changeset, remove_folder_messages
from mailhub.sync.backoff import CircuitBreaker
from mailhub.sync.outbox import Outbox

log = logging.getLogger(__name__)
ProviderFactory = Callable[[Account, str], MailProvider]
Sleeper = Callable[[float], Awaitable[None]]
OTHER_FOLDERS_POLL = 300.0
ERROR_RETRY = 30.0


class AccountWorker:
    def __init__(
        self,
        account_id: int,
        *,
        sessions: sessionmaker[Session],
        password_for: Callable[[Account], str | None],
        provider_factory: ProviderFactory,
        outbox: Outbox,
        bus: EventBus,
        clock: Clock,
        sync_window: timedelta = timedelta(days=365),
        sleeper: Sleeper = asyncio.sleep,
    ) -> None:
        self.account_id = account_id
        self._sessions = sessions
        self._password_for = password_for
        self._factory = provider_factory
        self._outbox = outbox
        self._bus = bus
        self._clock = clock
        self._window = sync_window
        self._sleep = sleeper
        self.breaker = CircuitBreaker(clock)
        self.provider: MailProvider | None = None
        self._hint: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    # -- state ----------------------------------------------------------------------------

    def _account(self, s: Session) -> Account:
        a = s.get(Account, self.account_id)
        if a is None:
            raise NotFound(f"account {self.account_id} no longer exists")
        return a

    def _set_state(self, state: AccountState, error: str | None = None) -> None:
        with self._sessions() as s, s.begin():
            a = s.get(Account, self.account_id)
            if a is None:
                return
            a.state = state
            if error is not None:
                a.last_error, a.last_error_at = error, self._clock.now()
            elif state is AccountState.IDLE:
                a.last_error, a.last_error_at = None, None
                a.last_sync_at = self._clock.now()
        self._bus.publish("sync.status", account_id=self.account_id, state=state.value, error=error)

    def _provider(self) -> MailProvider:
        if self.provider is None:
            with self._sessions() as s:
                account = self._account(s)
                password = self._password_for(account)
            if password is None:
                raise AuthExpired("no stored credentials")
            self.provider = self._factory(account, password)
        return self.provider

    async def fetch_body(self, folder: str, remote_id: str) -> bytes:
        """Download one full message (used by the reader to fill the body cache)."""
        return await self._provider().fetch_body(folder, remote_id)

    async def fetch_headers(self, folder: str, remote_ids: list[str]) -> list[tuple[str, bytes]]:
        """Headers of stored messages, again (the inbox tabs backfill): (remote id, bytes) of
        those the server still has."""
        found = await self._provider().fetch_headers(folder, remote_ids)
        return [(m.remote_id, m.header_bytes) for m in found]

    async def server_search(
        self, query: ServerQuery, folder_ids: frozenset[int] | None = None
    ) -> list[int]:
        """Search on the server (SRCH-3) and return the local message ids of the hits.

        Hits not stored locally yet (e.g. older than the sync window) are fetched (headers
        only) and inserted through the normal apply path, so they get ids, are indexed and can
        be opened. A known remote id maps to its existing row, so nothing is duplicated. Rows
        inserted here lie below the folder's sync range: later passes neither delete them nor
        move the folder cursor (the cursor is written back unchanged).
        """
        provider = self._provider()
        with self._sessions() as s:
            q = select(Folder.id, Folder.remote_id).where(
                Folder.account_id == self.account_id, Folder.gone.is_(False)
            )
            if folder_ids is not None:
                q = q.where(Folder.id.in_(sorted(folder_ids)))
            folders = list(s.execute(q.order_by(Folder.id)).all())
        found: list[int] = []
        inserted = False
        for folder_id, remote_folder in folders:
            try:
                remote_ids = await provider.search(remote_folder, query)
            except NotFound:  # folder deleted on the server meanwhile
                continue
            if not remote_ids:
                continue
            with self._sessions() as s:
                known = set(
                    s.scalars(
                        select(Message.remote_id).where(
                            Message.folder_id == folder_id, Message.remote_id.in_(remote_ids)
                        )
                    ).all()
                )
            missing = [r for r in remote_ids if r not in known]
            if missing:
                headers = await provider.fetch_headers(remote_folder, missing)
                with self._sessions() as s, s.begin():
                    f = s.get(Folder, folder_id)
                    if f is None or f.gone:
                        continue
                    cursor = f.cursor
                    stats = apply_changeset(
                        s, f, ChangeSet(cursor=cursor or {}, new=headers), self._clock.now()
                    )
                    f.cursor = cursor  # a search never moves the sync position
                    inserted |= stats.inserted > 0
            with self._sessions() as s:
                found.extend(
                    s.scalars(
                        select(Message.id).where(
                            Message.folder_id == folder_id, Message.remote_id.in_(remote_ids)
                        )
                    ).all()
                )
        if inserted:
            self._bus.publish("mail.changed", account_id=self.account_id)
        return found

    async def close(self) -> None:
        if self.provider is not None:
            with contextlib.suppress(Exception):
                await self.provider.close()
            self.provider = None

    # -- one pass ---------------------------------------------------------------------------

    async def sync_once(self) -> bool:
        """Sync every folder, then replay the outbox. Returns True if any data changed."""
        with self._sessions() as s:
            if self._account(s).state is AccountState.PAUSED:
                return False
        try:
            changed = await self._sync_folders()
            await self._outbox.replay(self.account_id, self._provider())
        except AuthExpired as exc:
            await self._needs_reauth(str(exc))
            raise
        except MailhubError as exc:
            self._set_state(AccountState.ERROR, str(exc))
            raise
        self._set_state(AccountState.IDLE)
        if changed:
            self._bus.publish("mail.changed", account_id=self.account_id)
        return changed

    async def _sync_folders(self) -> bool:
        provider = self._provider()
        remote = await provider.list_folders()
        changed = False
        with self._sessions() as s, s.begin():
            local = {
                f.remote_id: f
                for f in s.scalars(select(Folder).where(Folder.account_id == self.account_id)).all()
            }
            for rf in remote:
                f = local.get(rf.remote_id)
                if f is None:
                    s.add(
                        Folder(
                            account_id=self.account_id,
                            remote_id=rf.remote_id,
                            name=rf.name,
                            role=rf.role,
                        )
                    )
                else:
                    f.gone = False
                    f.name, f.role = rf.name, rf.role
            for rid, f in local.items():
                if rid not in {r.remote_id for r in remote} and not f.gone:
                    self._mark_gone(s, f)
                    changed = True
        since = self._clock.now() - self._window
        for rf in remote:
            changed |= await self._sync_folder(provider, rf, since)
        return changed

    def _mark_gone(self, s: Session, f: Folder) -> None:
        remove_folder_messages(s, f, self._clock.now())
        f.gone, f.cursor = True, None
        log.info("folder %s of account %s is gone on the server", f.name, self.account_id)

    async def _sync_folder(self, provider: MailProvider, rf: RemoteFolder, since: object) -> bool:
        changed = False
        while True:
            with self._sessions() as s:
                folder = s.scalar(
                    select(Folder).where(
                        Folder.account_id == self.account_id, Folder.remote_id == rf.remote_id
                    )
                )
                if folder is None or folder.gone:
                    return changed
                cursor = folder.cursor
            try:
                cs = await provider.fetch_changes(rf, cursor, since)  # type: ignore[arg-type]
            except NotFound:  # deleted between LIST and SELECT (T-SYNC-08)
                with self._sessions() as s, s.begin():
                    f = s.get(Folder, folder.id)
                    if f is not None:
                        self._mark_gone(s, f)
                return True
            with self._sessions() as s, s.begin():
                f = s.get(Folder, folder.id)
                if f is None:  # account removed meanwhile
                    return changed
                stats = apply_changeset(s, f, cs, self._clock.now())
            changed |= stats.changed
            if not cs.more:
                return changed

    async def _needs_reauth(self, reason: str) -> None:
        with self._sessions() as s, s.begin():
            a = s.get(Account, self.account_id)
            if a is None:
                return
            a.state, a.last_error, a.last_error_at = (
                AccountState.NEEDS_REAUTH,
                reason,
                self._clock.now(),
            )
            s.add(
                Notification(
                    account_id=a.id,
                    kind="account.needs_reauth",
                    message=f"{a.email}: sign in again to keep syncing.",
                    created_at=self._clock.now(),
                )
            )
        self._bus.publish("account.needs_reauth", account_id=self.account_id)
        await self.close()

    # -- loop -------------------------------------------------------------------------------

    async def run(self) -> None:
        """Sync, then wait for a change hint or the poll interval; back off on errors."""
        hint = self._hint = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        watcher: asyncio.Task[None] | None = None
        try:
            while True:
                if not self.breaker.allow():
                    await self._sleep(self.breaker.wait_time().total_seconds())
                    continue
                try:
                    await self.sync_once()
                    self.breaker.record_success()
                except AuthExpired:
                    return
                except RateLimited as exc:
                    await self._sleep(exc.retry_after or ERROR_RETRY)
                    continue
                except MailhubError:
                    self.breaker.record_failure()
                    await self.close()
                    await self._sleep(ERROR_RETRY)
                    continue
                if watcher is None or watcher.done():
                    watcher = asyncio.create_task(self._watch_inbox(hint))
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(hint.wait(), self._wait_seconds())
                hint.clear()
        finally:
            if watcher is not None:
                watcher.cancel()
                with contextlib.suppress(BaseException):
                    await watcher
            await self.close()

    def _wait_seconds(self) -> float:
        """Until the next poll, or until a queued send's undo window ends if that is sooner.
        Waking early never sends early: the outbox checks ``not_before`` itself."""
        due = self._outbox.next_wake(self.account_id)
        if due is None:
            return OTHER_FOLDERS_POLL
        until = (due - self._clock.now()).total_seconds()
        return min(OTHER_FOLDERS_POLL, max(0.05, until + 0.05))

    def kick(self) -> None:
        """Start a pass now (outbox work was queued). Safe to call from any thread."""
        hint, loop = self._hint, self._loop
        if hint is not None and loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(hint.set)

    async def _watch_inbox(self, hint: asyncio.Event) -> None:
        provider = self._provider()
        with self._sessions() as s:
            inbox = s.scalar(
                select(Folder).where(Folder.account_id == self.account_id, Folder.role == "inbox")
            )
        if inbox is None:
            return
        rf = RemoteFolder(inbox.remote_id, inbox.name, inbox.role)
        with contextlib.suppress(MailhubError):
            async for _ in provider.watch(rf):
                hint.set()
