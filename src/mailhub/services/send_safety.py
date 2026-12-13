"""SendSafetyService: the Sending settings (undo delay, confirmation checks, sending disabled
globally or per account) and the Sent audit (every send attempt and its outcome).

Turning sending back on wakes the accounts' workers so held messages go out (once: the outbox
row and its idempotency key are unchanged)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import Text, cast, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.domain.send_safety import SendSettings
from mailhub.events import EventBus
from mailhub.services.activity import ActivityLog
from mailhub.storage.models import (
    Account,
    OperationStatus,
    PendingOperation,
    SendAudit,
    SendStatus,
)
from mailhub.storage.repos import AccountRepo, SettingsRepo
from mailhub.storage.send_audit import account_label

AUDIT_LIMIT = 500
STATUSES = tuple(s.value for s in SendStatus)


@dataclass(frozen=True)
class AuditEntry:
    id: int
    created_at: datetime
    updated_at: datetime
    account_id: int | None
    account: str
    from_addr: str
    to: list[str]
    cc: list[str]
    bcc: list[str]
    subject: str
    message_id: str
    trigger: str
    status: str
    note: str
    history: list[dict[str, Any]]

    @property
    def recipient_count(self) -> int:
        return len(self.to) + len(self.cc) + len(self.bcc)

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "account_id": self.account_id,
            "account": self.account,
            "from": self.from_addr,
            "to": self.to,
            "cc": self.cc,
            "bcc": self.bcc,
            "counts": {"to": len(self.to), "cc": len(self.cc), "bcc": len(self.bcc)},
            "subject": self.subject,
            "message_id": self.message_id,
            "trigger": self.trigger,
            "status": self.status,
            "note": self.note,
            "history": self.history,
        }


@dataclass(frozen=True)
class AuditFilters:
    status: str | None = None
    text: str | None = None
    since: datetime | None = None
    until: datetime | None = None

    def __post_init__(self) -> None:
        if self.status is not None and self.status not in STATUSES:
            raise ValidationError(f"unknown status {self.status!r}")
        for d in (self.since, self.until):
            if d is not None and d.tzinfo is None:
                raise ValidationError("dates must be timezone-aware")


def _entry(r: SendAudit) -> AuditEntry:
    return AuditEntry(
        id=r.id,
        created_at=r.created_at,
        updated_at=r.updated_at,
        account_id=r.account_id,
        account=r.account_label,
        from_addr=r.from_addr,
        to=list(r.to_addrs),
        cc=list(r.cc_addrs),
        bcc=list(r.bcc_addrs),
        subject=r.subject,
        message_id=r.message_id,
        trigger=r.trigger,
        status=r.status.value,
        note=r.note,
        history=list(r.history),
    )


class SendSafetyService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        clock: Clock,
        *,
        bus: EventBus | None = None,
        activity: ActivityLog | None = None,
        kick: Callable[[int], None] | None = None,
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._bus = bus
        self._activity = activity
        self._kick = kick

    # -- settings ------------------------------------------------------------------------------

    def settings(self) -> SendSettings:
        with self._sessions() as s:
            return SettingsRepo(s).send_settings()

    def save(self, new: SendSettings) -> SendSettings:
        new = new.validated()
        with self._sessions() as s, s.begin():
            repo = SettingsRepo(s)
            old = repo.send_settings()
            known = AccountRepo(s).ids()
            new = replace(new, disabled_accounts=new.disabled_accounts & frozenset(known))
            repo.put_send_settings(new)
            names = {a.id: account_label(a) for a in AccountRepo(s).list(AccountScope.all())}
            waiting = self._waiting_accounts(s)
        self._log_changes(old, new, names)
        reopened = [a for a in waiting if old.blocked(a) is not None and new.blocked(a) is None]
        if self._kick is not None:
            for a in reopened:
                self._kick(a)
        if self._bus is not None:
            self._bus.publish("send.settings", disabled=new.disabled)
        return new

    def set_disabled(self, disabled: bool) -> SendSettings:
        return self.save(replace(self.settings(), disabled=disabled))

    def set_account_disabled(self, account_id: int, disabled: bool) -> SendSettings:
        with self._sessions() as s:
            a = s.get(Account, account_id)
            if a is None or a.is_web:
                raise NotFound("account not found")
        cur = self.settings()
        ids = set(cur.disabled_accounts)
        if disabled:
            ids.add(account_id)
        else:
            ids.discard(account_id)
        return self.save(replace(cur, disabled_accounts=frozenset(ids)))

    @staticmethod
    def _waiting_accounts(s: Session) -> list[int]:
        return sorted(
            set(
                s.scalars(
                    select(PendingOperation.account_id).where(
                        PendingOperation.kind == "send",
                        PendingOperation.status == OperationStatus.QUEUED,
                    )
                ).all()
            )
        )

    def _log_changes(self, old: SendSettings, new: SendSettings, names: dict[int, str]) -> None:
        if self._activity is None:
            return
        if old.disabled != new.disabled:
            what = "turned OFF for all accounts" if new.disabled else "turned on again"
            self._activity.record("setting", f"Sending {what}")
        for aid in sorted(new.disabled_accounts - old.disabled_accounts):
            self._activity.record("setting", "Sending turned OFF", account=names.get(aid))
        for aid in sorted(old.disabled_accounts - new.disabled_accounts):
            if aid in names:
                self._activity.record("setting", "Sending turned on again", account=names[aid])
        if old.undo_seconds != new.undo_seconds:
            self._activity.record("setting", f"Undo send delay set to {new.undo_seconds} s")
        checks = ("check_external", "check_many", "check_attachment", "check_subject")
        changed = [
            c
            for c in (*checks, "check_account", "many_threshold")
            if getattr(old, c) != getattr(new, c)
        ]
        if changed:
            self._activity.record(
                "setting",
                "Confirm-before-sending checks changed: "
                + ", ".join(f"{c.removeprefix('check_')}={getattr(new, c)}" for c in changed),
            )

    # -- audit ---------------------------------------------------------------------------------

    def audit(
        self, scope: AccountScope, filters: AuditFilters | None = None, limit: int = AUDIT_LIMIT
    ) -> list[AuditEntry]:
        """Newest first. With "All", rows of removed accounts are included too."""
        f = filters or AuditFilters()
        q = select(SendAudit)
        if not scope.is_all:
            q = q.where(scope.apply(SendAudit.account_id))
        if f.status:
            q = q.where(SendAudit.status == SendStatus(f.status))
        if f.since:
            q = q.where(SendAudit.created_at >= f.since)
        if f.until:
            q = q.where(SendAudit.created_at < f.until)
        if f.text and f.text.strip():
            like = "%" + f.text.strip().lower().replace("%", "").replace("_", "") + "%"
            q = q.where(
                or_(
                    func.lower(SendAudit.subject).like(like),
                    func.lower(SendAudit.from_addr).like(like),
                    func.lower(cast(SendAudit.to_addrs, Text)).like(like),
                    func.lower(cast(SendAudit.cc_addrs, Text)).like(like),
                    func.lower(cast(SendAudit.bcc_addrs, Text)).like(like),
                    func.lower(SendAudit.message_id).like(like),
                )
            )
        with self._sessions() as s:
            rows = s.scalars(q.order_by(SendAudit.id.desc()).limit(limit)).all()
            return [_entry(r) for r in rows]

    def held(self, scope: AccountScope) -> int:
        """Messages waiting because sending is off."""
        with self._sessions() as s:
            return int(
                s.scalar(
                    select(func.count(SendAudit.id)).where(
                        SendAudit.status == SendStatus.HELD, scope.apply(SendAudit.account_id)
                    )
                )
                or 0
            )
