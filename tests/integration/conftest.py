from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import FakeClock
from mailhub.events import EventBus
from mailhub.providers.base import MailProvider
from mailhub.providers.imap_smtp.adapter import ImapSmtpProvider, check_connection
from mailhub.providers.imap_smtp.config import ImapSmtpConfig
from mailhub.security.secrets import EncryptedFileSecretStore
from mailhub.services.accounts import AccountService
from mailhub.services.mail_actions import MailActions
from mailhub.storage.models import Account, AccountKind, Message
from mailhub.sync.engine import SyncEngine
from mailhub.sync.outbox import Outbox
from mailhub.sync.worker import AccountWorker
from tests.greenmail import GreenMail, start_greenmail


@pytest.fixture(scope="session")
def greenmail() -> Iterator[GreenMail]:
    yield from start_greenmail()


@dataclass
class Sleeps:
    calls: list[float] = field(default_factory=list)

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if len(self.calls) > 10_000:
            raise RuntimeError("runaway loop in a test: sleeper called 10,000 times")
        await asyncio.sleep(0)  # yield like a real sleep would


@dataclass
class Hub:
    """Everything Sprint 1 needs, wired like the app, with a fake clock and fake sleeper."""

    sessions: sessionmaker[Session]
    clock: FakeClock
    bus: EventBus
    secrets: EncryptedFileSecretStore
    outbox: Outbox
    engine: SyncEngine
    accounts: AccountService
    actions: MailActions
    sleeps: Sleeps
    providers: dict[int, list[MailProvider]]
    page_size: int = 500
    wrap: dict[int, type] = field(default_factory=dict)
    # Providers of other account kinds (Sprint 5: Gmail API, Graph), set by contract backends.
    builders: dict[AccountKind, Callable[[Account, str], MailProvider]] = field(
        default_factory=dict
    )

    def worker(self, account_id: int) -> AccountWorker:
        return self.engine.worker(account_id)

    async def sync(self, account_id: int) -> bool:
        return await self.worker(account_id).sync_once()

    def messages(self, account_id: int | None = None) -> list[Message]:
        with self.sessions() as s:
            q = select(Message).order_by(Message.date.desc())
            if account_id is not None:
                q = q.where(Message.account_id == account_id)
            return list(s.scalars(q).all())

    def count(self, sql: str, **params: object) -> int:
        with self.sessions() as s:
            return int(s.execute(text(sql), params).scalar_one())

    def account(self, account_id: int) -> Account | None:
        with self.sessions() as s:
            return s.get(Account, account_id)

    def fts_rows(self) -> int:
        with self.sessions() as s:
            return int(s.execute(text("SELECT count(*) FROM message_fts")).scalar_one())

    def message_count(self) -> int:
        with self.sessions() as s:
            return int(s.scalar(select(func.count(Message.id))) or 0)


@pytest.fixture
async def hub(
    sessions: sessionmaker[Session], clock: FakeClock, tmp_path: Path
) -> AsyncIterator[Hub]:
    bus = EventBus()
    secrets = EncryptedFileSecretStore(tmp_path / "secrets")
    outbox = Outbox(sessions, clock, bus)
    sleeps = Sleeps()
    providers: dict[int, list[MailProvider]] = {}
    holder: dict[str, Hub] = {}

    def make_provider(account: Account, password: str) -> MailProvider:
        h = holder["hub"]
        build = h.builders.get(account.kind)
        p: MailProvider
        if build is not None:
            p = build(account, password)
        else:
            p = ImapSmtpProvider(
                ImapSmtpConfig.from_json(dict(account.config)),
                password,
                sleeper=sleeps,
                page_size=h.page_size,
            )
        wrapper = h.wrap.get(account.id)
        if wrapper is not None:
            p = wrapper(p)
        providers.setdefault(account.id, []).append(p)
        return p

    def make_worker(account_id: int) -> AccountWorker:
        return AccountWorker(
            account_id,
            sessions=sessions,
            password_for=holder["hub"].accounts.password_for,
            provider_factory=make_provider,
            outbox=outbox,
            bus=bus,
            clock=clock,
            sync_window=timedelta(days=365),
            sleeper=sleeps,
        )

    engine = SyncEngine(sessions, make_worker)
    accounts = AccountService(sessions, secrets, engine, clock, bus, check_connection)
    h = Hub(
        sessions,
        clock,
        bus,
        secrets,
        outbox,
        engine,
        accounts,
        MailActions(sessions, clock),
        sleeps,
        providers,
    )
    holder["hub"] = h
    yield h
    await engine.stop_all()
    for w in list(engine.workers.values()):
        await w.close()
    for plist in providers.values():
        for p in plist:
            with contextlib.suppress(Exception):
                await p.close()


@pytest.fixture
def stop_engine() -> None:
    """Kept for readability in tests that start background workers; the hub stops them."""
