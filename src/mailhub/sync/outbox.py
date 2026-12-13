"""Outbox: queued remote changes replayed in order per account (T-OUT-01..05).

Local state changes at once (optimistically); the row carries an ``undo`` list to restore it if
the provider refuses the change or it fails for good. Sends carry an idempotency key (the
Message-ID); after a crash or any retry, the Sent folder is checked before sending again.

Send safety (Sprint 4): a send row waits until ``not_before`` (the undo window) and is skipped
meanwhile, so other operations are not held up by it; while sending is turned off for its
account it is held (the user is told once). A send row needs a valid user action: an audit row
(``send_audit``) with the same intent token, account, outbox row and Message-ID, made by
``MailActions.send``. A row without one is never sent: it is marked failed and the user gets
an alert (``send.alert``).
"""

from __future__ import annotations

import base64
import logging
import uuid
from datetime import datetime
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
from mailhub.storage import send_audit
from mailhub.storage.models import (
    Account,
    Message,
    Notification,
    OperationStatus,
    PendingOperation,
    SendAudit,
    SendStatus,
)
from mailhub.storage.repos import SettingsRepo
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
    not_before: Any = None,
    intent_token: str | None = None,
) -> PendingOperation | None:
    """Add an operation in the caller's transaction. Returns None if the key already exists
    (a duplicate request, such as a double-clicked Send)."""
    key = idempotency_key or f"{kind}:{uuid.uuid4().hex}"
    if s.scalar(select(PendingOperation.id).where(PendingOperation.idempotency_key == key)):
        return None
    op = PendingOperation(
        account_id=account_id,
        kind=kind,
        payload=payload,
        idempotency_key=key,
        created_at=now,
        not_before=not_before,
        intent_token=intent_token,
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

    def next_wake(self, account_id: int) -> datetime | None:
        """The earliest future time a queued send of this account becomes due (end of its
        undo window), or None. The worker wakes then instead of waiting for its poll."""
        now = self._clock.now()
        with self._sessions() as s:
            times = s.scalars(
                select(PendingOperation.not_before).where(
                    PendingOperation.account_id == account_id,
                    PendingOperation.kind == "send",
                    PendingOperation.status.not_in(TERMINAL),
                    PendingOperation.not_before > now,
                )
            ).all()
        due = [t for t in times if t is not None]
        return min(due) if due else None

    def _claim(self, account_id: int) -> PendingOperation | None:
        """Pick the next operation to run and mark it in flight, in one transaction.

        Mail operations keep strict order: the first one that must wait (retry back-off)
        stops the replay. Sends inside their undo window, held sends (sending off) and sends
        without a valid user action are passed over; the last are refused for good."""
        now = self._clock.now()
        events: list[tuple[str, dict[str, Any]]] = []
        chosen: PendingOperation | None = None
        with self._sessions() as s, s.begin():
            settings = SettingsRepo(s).send_settings()
            rows = s.scalars(
                select(PendingOperation)
                .where(
                    PendingOperation.account_id == account_id,
                    PendingOperation.status.not_in(TERMINAL),
                )
                .order_by(PendingOperation.id)
            ).all()
            for r in rows:
                if r.kind == "send":
                    if r.not_before is not None and r.not_before > now:
                        continue  # undo window: never early, whatever woke the worker
                    audit = send_audit.valid_user_action(s, r)
                    if audit is None:
                        events.append(self._refuse(s, r, now))
                        continue
                    reason = settings.blocked(r.account_id)
                    if reason is not None:
                        if audit.status is not SendStatus.HELD:
                            events.append(self._hold(s, r, audit, reason, now))
                        continue
                    if audit.status is SendStatus.HELD:
                        send_audit.transition(
                            s, audit, SendStatus.QUEUED, now, "sending is on again"
                        )
                if r.next_attempt_at is not None and r.next_attempt_at > now:
                    break
                chosen = r
                break
            if chosen is not None:
                if chosen.status == OperationStatus.IN_FLIGHT:
                    # An earlier attempt was cut off (worker cancelled by pause or shutdown)
                    # and may have finished on the wire: a send must look in Sent first.
                    chosen.payload = {**chosen.payload, "check_sent": True}
                chosen.status = OperationStatus.IN_FLIGHT
        for kind, data in events:
            self._bus.publish(kind, **data)
        return chosen

    def _refuse(self, s: Session, r: PendingOperation, now: Any) -> tuple[str, dict[str, Any]]:
        """A send row nobody asked for: never sent, marked failed, the user is alerted."""
        r.status = OperationStatus.FAILED
        r.last_error = "refused: no valid user action (Send) for this message"
        audit = send_audit.for_op(s, r)
        p = r.payload
        if audit is None or audit.op_id != r.id:
            audit = send_audit.record(
                s,
                now=now,
                account=s.get(Account, r.account_id),
                status=SendStatus.REFUSED,
                trigger="unknown (no user action)",
                from_addr=str(p.get("from", "")),
                to=[str(x) for x in p.get("rcpts", [])],
                message_id=str(p.get("message_id", "")),
                op_id=r.id,
                note=r.last_error,
            )
        else:
            send_audit.transition(s, audit, SendStatus.REFUSED, now, r.last_error)
        log.error("outbox row %s: send without a valid user action refused", r.id)
        s.add(
            Notification(
                account_id=r.account_id,
                kind="send.alert",
                message=(
                    "Blocked: a message was waiting to be sent without your Send action "
                    f"(to {', '.join(map(str, p.get('rcpts', [])[:3])) or 'unknown'}). "
                    "It was not sent. See Settings → Sent audit."
                ),
                created_at=now,
            )
        )
        return "send.alert", {"op_id": r.id, **send_audit.summary(audit)}

    def _hold(
        self, s: Session, r: PendingOperation, audit: SendAudit, reason: str, now: Any
    ) -> tuple[str, dict[str, Any]]:
        send_audit.transition(s, audit, SendStatus.HELD, now, reason)
        s.add(
            Notification(
                account_id=r.account_id,
                kind="send.held",
                message=(
                    f"Not sent yet: “{audit.subject or '(no subject)'}” from "
                    f"{audit.account_label} waits because sending is turned off. "
                    "It goes out once sending is on again."
                ),
                created_at=now,
            )
        )
        return "send.held", {"op_id": r.id, **send_audit.summary(audit)}

    async def replay(self, account_id: int, provider: MailProvider) -> int:
        """Replay due operations strictly in order. Stops at the first one that must wait."""
        done = 0
        while True:
            row = self._claim(account_id)
            if row is None:
                return done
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
        event: dict[str, Any] | None = None
        with self._sessions() as s, s.begin():
            r = s.get(PendingOperation, op_id)
            if r is not None:
                r.status = status
                if r.kind == "send" and status == OperationStatus.DONE:
                    audit = send_audit.for_op(s, r)
                    if audit is not None:
                        send_audit.transition(s, audit, SendStatus.SENT, self._clock.now())
                        event = {"op_id": r.id, **send_audit.summary(audit)}
        if event is not None:
            self._bus.publish("send.sent", **event)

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
                audit = send_audit.for_op(s, r) if r.kind == "send" else None
                if audit is not None:
                    send_audit.transition(
                        s, audit, SendStatus.QUEUED, now, f"will try again: {exc}"
                    )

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
        audit = send_audit.for_op(s, r) if r.kind == "send" else None
        if audit is not None:
            send_audit.transition(s, audit, SendStatus.FAILED, self._clock.now(), reason)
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
        extra = send_audit.summary(audit) if audit is not None else {}
        self._bus.publish(
            "send.failed" if r.kind == "send" else "op.failed",
            **{**extra, "op_id": r.id, "account_id": r.account_id, "reason": reason},
        )
