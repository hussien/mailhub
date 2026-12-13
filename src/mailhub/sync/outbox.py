"""Outbox: queued remote changes replayed in order per account (T-OUT-01..05).

Local state changes at once (optimistically); the row carries an ``undo`` list to restore it if
the provider refuses the change or it fails for good. Sends carry an idempotency key (the
Message-ID); after a crash or any retry, the Sent folder is checked before sending again.
"""

from __future__ import annotations

import base64
import logging
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.errors import (
    AuthExpired,
    Conflict,
    NotFound,
    ProviderUnavailable,
    RateLimited,
    Rejected,
    ValidationError,
)
from mailhub.events import EventBus
from mailhub.providers.base import MailOperation, MailProvider, OutgoingMessage
from mailhub.storage.models import Message, Notification, OperationStatus, PendingOperation
from mailhub.sync.backoff import next_retry

log = logging.getLogger(__name__)
TERMINAL = (OperationStatus.DONE, OperationStatus.FAILED, OperationStatus.CONFLICT)
MAIL_OPS = {"flag", "unflag", "mark_read", "mark_unread", "move", "delete"}


def enqueue(
    s: Session,
    *,
    account_id: int,
    kind: str,
    payload: dict[str, Any],
    now: Any,
    idempotency_key: str | None = None,
) -> PendingOperation | None:
    """Add an operation in the caller's transaction. Returns None if the key already exists
    (a duplicate request, such as a double-clicked Send)."""
    key = idempotency_key or f"{kind}:{uuid.uuid4().hex}"
    if s.scalar(select(PendingOperation.id).where(PendingOperation.idempotency_key == key)):
        return None
    op = PendingOperation(
        account_id=account_id, kind=kind, payload=payload, idempotency_key=key, created_at=now
    )
    s.add(op)
    s.flush()
    return op


def send_payload(
    raw: bytes, from_addr: str, recipients: list[str], message_id: str
) -> dict[str, Any]:
    return {
        "raw": base64.b64encode(raw).decode("ascii"),
        "from": from_addr,
        "rcpts": recipients,
        "message_id": message_id,
    }


class Outbox:
    def __init__(self, sessions: sessionmaker[Session], clock: Clock, bus: EventBus) -> None:
        self._sessions = sessions
        self._clock = clock
        self._bus = bus

    def recover(self) -> int:
        """After a crash: in-flight rows go back to queued and must check Sent before sending."""
        with self._sessions() as s, s.begin():
            rows = s.scalars(
                select(PendingOperation).where(PendingOperation.status == OperationStatus.IN_FLIGHT)
            ).all()
            for r in rows:
                r.status = OperationStatus.QUEUED
                r.payload = {**r.payload, "check_sent": True}
            return len(rows)

    def _next_row(self, account_id: int) -> PendingOperation | None:
        with self._sessions() as s:
            return s.scalar(
                select(PendingOperation)
                .where(
                    PendingOperation.account_id == account_id,
                    PendingOperation.status.not_in(TERMINAL),
                )
                .order_by(PendingOperation.id)
                .limit(1)
            )

    async def replay(self, account_id: int, provider: MailProvider) -> int:
        """Replay due operations strictly in order. Stops at the first one that must wait."""
        done = 0
        while True:
            row = self._next_row(account_id)
            if row is None:
                return done
            now = self._clock.now()
            if row.next_attempt_at is not None and row.next_attempt_at > now:
                return done
            with self._sessions() as s, s.begin():
                live = s.get(PendingOperation, row.id)
                assert live is not None
                if live.status == OperationStatus.IN_FLIGHT:
                    # An earlier attempt was cut off (worker cancelled by pause or shutdown) and
                    # may have finished on the wire: a send must look in Sent first.
                    live.payload = {**live.payload, "check_sent": True}
                    row.payload = live.payload
                live.status = OperationStatus.IN_FLIGHT
            try:
                await self._execute(row, provider)
            except (ProviderUnavailable, RateLimited) as exc:
                self._retry_later(row.id, exc)
                return done
            except AuthExpired:
                self._set_status(row.id, OperationStatus.QUEUED)
                raise
            except Conflict as exc:
                self._fail(row.id, OperationStatus.CONFLICT, str(exc))
            except (Rejected, NotFound, ValidationError) as exc:
                self._fail(row.id, OperationStatus.FAILED, str(exc))
            else:
                self._set_status(row.id, OperationStatus.DONE)
                done += 1

    async def _execute(self, row: PendingOperation, provider: MailProvider) -> None:
        p = row.payload
        if row.kind == "send":
            mid = str(p["message_id"])
            if (p.get("check_sent") or row.attempts > 0) and await provider.sent_contains(mid):
                log.info("send %s already in Sent folder; not sending again", row.id)
                return
            await provider.send(
                OutgoingMessage(
                    raw=base64.b64decode(str(p["raw"])),
                    from_addr=str(p["from"]),
                    recipients=tuple(p["rcpts"]),
                    message_id=mid,
                )
            )
        elif row.kind in MAIL_OPS:
            await provider.apply(
                MailOperation(
                    kind=row.kind,
                    folder=str(p["folder"]),
                    remote_ids=tuple(p["remote_ids"]),
                    target=p.get("target"),
                )
            )
        else:
            raise ValidationError(f"unknown operation kind {row.kind!r}")

    def _set_status(self, op_id: int, status: OperationStatus) -> None:
        with self._sessions() as s, s.begin():
            r = s.get(PendingOperation, op_id)
            if r is not None:
                r.status = status

    def _retry_later(self, op_id: int, exc: Exception) -> None:
        now = self._clock.now()
        with self._sessions() as s, s.begin():
            r = s.get(PendingOperation, op_id)
            assert r is not None
            r.attempts += 1
            r.last_error = str(exc)
            retry_after = exc.retry_after if isinstance(exc, RateLimited) else None
            when = next_retry(r.attempts, now, retry_after)
            r.payload = {**r.payload, "check_sent": True}
            if when is None:
                self._fail_in(s, r, OperationStatus.FAILED, str(exc))
            else:
                r.status = OperationStatus.QUEUED
                r.next_attempt_at = when

    def _fail(self, op_id: int, status: OperationStatus, reason: str) -> None:
        with self._sessions() as s, s.begin():
            r = s.get(PendingOperation, op_id)
            assert r is not None
            r.last_error = reason
            self._fail_in(s, r, status, reason)

    def _fail_in(
        self, s: Session, r: PendingOperation, status: OperationStatus, reason: str
    ) -> None:
        r.status = status
        for u in r.payload.get("undo", []):
            m = s.get(Message, int(u["id"]))
            if m is not None:
                for key in ("is_read", "is_flagged", "folder_id", "remote_id"):
                    if key in u:
                        setattr(m, key, u[key])
        what = "Sending a message" if r.kind == "send" else f"The {r.kind.replace('_', ' ')} action"
        note = f"{what} failed and was undone: {reason}"
        s.add(
            Notification(
                account_id=r.account_id,
                kind=f"{r.kind}.failed",
                message=note,
                created_at=self._clock.now(),
            )
        )
        self._bus.publish(
            "send.failed" if r.kind == "send" else "op.failed",
            op_id=r.id,
            account_id=r.account_id,
            reason=reason,
        )
