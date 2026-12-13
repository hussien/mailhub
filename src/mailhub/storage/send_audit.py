"""Send audit rows (``send_audit``): one per send attempt, with its history of outcomes.

Used by ``MailActions.send`` (queued, refused), the compose service (undone) and the outbox
(held, sent, failed, refused for want of a user action). Each change appends to ``history``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from mailhub.domain.send_safety import VALID_TRIGGERS
from mailhub.storage.models import Account, PendingOperation, SendAudit, SendStatus


def account_label(a: Account | None) -> str:
    if a is None:
        return "(removed account)"
    if a.display_name and a.display_name != a.email:
        return a.display_name
    return a.email


def record(
    s: Session,
    *,
    now: datetime,
    account: Account | None,
    status: SendStatus,
    trigger: str,
    from_addr: str = "",
    to: list[str] | None = None,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    subject: str = "",
    message_id: str = "",
    draft_id: int | None = None,
    op_id: int | None = None,
    intent_token: str | None = None,
    not_before: datetime | None = None,
    note: str = "",
) -> SendAudit:
    row = SendAudit(
        created_at=now,
        updated_at=now,
        account_id=account.id if account is not None else None,
        account_label=account_label(account),
        draft_id=draft_id,
        op_id=op_id,
        from_addr=from_addr,
        to_addrs=list(to or []),
        cc_addrs=list(cc or []),
        bcc_addrs=list(bcc or []),
        subject=subject,
        message_id=message_id,
        trigger=trigger,
        intent_token=intent_token,
        status=status,
        note=note,
        not_before=not_before,
        history=[{"at": now.isoformat(), "status": status.value, "note": note}],
    )
    s.add(row)
    s.flush()
    return row


def transition(
    s: Session, row: SendAudit, status: SendStatus, now: datetime, note: str = ""
) -> None:
    row.status = status
    row.note = note
    row.updated_at = now
    row.history = [*row.history, {"at": now.isoformat(), "status": status.value, "note": note}]


def for_op(s: Session, op: PendingOperation) -> SendAudit | None:
    if not op.intent_token:
        return None
    return s.scalar(select(SendAudit).where(SendAudit.intent_token == op.intent_token))


def valid_user_action(s: Session, op: PendingOperation) -> SendAudit | None:
    """The audit row proving the user sent this outbox row, or None if there is none that
    matches (no token, unknown token, other account or message, or an unknown trigger)."""
    audit = for_op(s, op)
    if audit is None:
        return None
    if audit.trigger not in VALID_TRIGGERS:
        return None
    if audit.account_id != op.account_id or audit.op_id != op.id:
        return None
    if audit.message_id != str(op.payload.get("message_id", "")):
        return None
    return audit


def summary(row: SendAudit) -> dict[str, Any]:
    """What events about this send carry (for the activity log and the browser)."""
    return {
        "audit_id": row.id,
        "account_id": row.account_id,
        "account": row.account_label,
        "subject": row.subject,
        "to": list(row.to_addrs),
        "cc": list(row.cc_addrs),
        "bcc": list(row.bcc_addrs),
        "status": row.status.value,
        "note": row.note,
    }
