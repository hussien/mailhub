"""AccountService: add, configure, pause, resume, re-authenticate and remove accounts."""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.errors import NotFound, ValidationError
from mailhub.events import EventBus
from mailhub.providers.imap_smtp.config import ImapSmtpConfig
from mailhub.security.secrets import SecretStore, new_secret_ref
from mailhub.storage import fts
from mailhub.storage.models import (
    Account,
    AccountKind,
    AccountState,
    OperationStatus,
    PendingOperation,
)
from mailhub.sync.engine import SyncEngine

ConnectionTester = Callable[[ImapSmtpConfig, str], Awaitable[None]]


@dataclass(frozen=True)
class AccountStatus:
    id: int
    email: str
    state: str
    last_error: str | None
    last_error_at: datetime | None
    last_sync_at: datetime | None
    pending_operations: int


class AccountService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        secrets: SecretStore,
        engine: SyncEngine,
        clock: Clock,
        bus: EventBus,
        tester: ConnectionTester,
    ) -> None:
        self._sessions = sessions
        self._secrets = secrets
        self._engine = engine
        self._clock = clock
        self._bus = bus
        self._test = tester

    def password_for(self, account: Account) -> str | None:
        return self._secrets.get(account.secret_ref)

    async def add_imap_account(
        self,
        config: ImapSmtpConfig,
        password: str,
        *,
        display_name: str = "",
        color: str = "#3b82f6",
        start_sync: bool = True,
    ) -> int:
        """Test the connection first; on any failure nothing is stored (T-ACC-02)."""
        await self._test(config, password)
        ref = new_secret_ref()
        self._secrets.set(ref, password)
        try:
            with self._sessions() as s, s.begin():
                a = Account(
                    kind=AccountKind.IMAP,
                    email=config.email,
                    display_name=display_name or config.email,
                    color=color,
                    config=config.to_json(),
                    secret_ref=ref,
                    state=AccountState.SYNCING,
                    created_at=self._clock.now(),
                )
                s.add(a)
                s.flush()
                account_id = a.id
        except IntegrityError as exc:
            self._secrets.delete(ref)
            raise ValidationError(f"{config.email} is already added") from exc
        except BaseException:
            self._secrets.delete(ref)
            raise
        if start_sync:
            self._engine.start(account_id)
        return account_id

    def _get(self, s: Session, account_id: int) -> Account:
        a = s.get(Account, account_id)
        if a is None:
            raise NotFound(f"account {account_id} not found")
        return a

    def update(
        self,
        account_id: int,
        *,
        display_name: str | None = None,
        color: str | None = None,
        signature_html: str | None = None,
        notifications: bool | None = None,
    ) -> None:
        with self._sessions() as s, s.begin():
            a = self._get(s, account_id)
            if display_name is not None:
                a.display_name = display_name.strip() or a.email
            if color is not None:
                a.color = color
            if signature_html is not None:
                a.signature_html = signature_html
            if notifications is not None:
                a.notifications = notifications

    async def pause(self, account_id: int) -> None:
        with self._sessions() as s, s.begin():
            self._get(s, account_id).state = AccountState.PAUSED
        await self._engine.stop(account_id)
        self._bus.publish("sync.status", account_id=account_id, state="paused")

    async def resume(self, account_id: int, *, start_sync: bool = True) -> None:
        with self._sessions() as s, s.begin():
            a = self._get(s, account_id)
            if a.state is AccountState.PAUSED:
                a.state = AccountState.SYNCING
        if start_sync:
            self._engine.start(account_id)

    async def reauthenticate(
        self, account_id: int, password: str, *, start_sync: bool = True
    ) -> None:
        """Store new credentials and resume from the saved cursors (no full resync)."""
        with self._sessions() as s:
            a = self._get(s, account_id)
            config = ImapSmtpConfig.from_json(dict(a.config))
            ref = a.secret_ref
        await self._test(config, password)
        self._secrets.set(ref, password)
        with self._sessions() as s, s.begin():
            a = self._get(s, account_id)
            a.state, a.last_error, a.last_error_at = AccountState.SYNCING, None, None
        await self._engine.stop(account_id)  # drops the provider built with old credentials
        if start_sync:
            self._engine.start(account_id)

    async def remove(self, account_id: int) -> None:
        """Stop sync, then delete all local data and stored secrets (T-ACC-06, T-ACC-07)."""
        await self._engine.stop(account_id)
        with self._sessions() as s, s.begin():
            a = self._get(s, account_id)
            ref = a.secret_ref
            fts.delete_for_account(s, account_id)
            s.execute(delete(Account).where(Account.id == account_id))
        with contextlib.suppress(Exception):
            self._secrets.delete(ref)
        self._bus.publish("account.removed", account_id=account_id)

    def status(self, account_id: int) -> AccountStatus:
        with self._sessions() as s:
            a = self._get(s, account_id)
            pending = len(
                s.scalars(
                    select(PendingOperation.id).where(
                        PendingOperation.account_id == account_id,
                        PendingOperation.status.in_(
                            [OperationStatus.QUEUED, OperationStatus.IN_FLIGHT]
                        ),
                    )
                ).all()
            )
            return AccountStatus(
                a.id, a.email, a.state.value, a.last_error, a.last_error_at, a.last_sync_at, pending
            )
