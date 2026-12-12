"""Mail actions that change remote state: optimistic local change + outbox row.

Sprint 1 covers the outbox path (flag, read, move, delete, send). Sprint 2 builds the full
MailService (threads, compose UI, bulk actions) on top of this.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.compose import Draft, build_message, recipients
from mailhub.domain.errors import NotFound, ValidationError
from mailhub.storage.models import Account, Folder, Message
from mailhub.sync.apply import PENDING_PREFIX
from mailhub.sync.outbox import enqueue, send_payload

_FIELD = {
    "flag": ("is_flagged", True),
    "unflag": ("is_flagged", False),
    "mark_read": ("is_read", True),
    "mark_unread": ("is_read", False),
}


class MailActions:
    def __init__(self, sessions: sessionmaker[Session], clock: Clock) -> None:
        self._sessions = sessions
        self._clock = clock

    def _messages(self, s: Session, ids: Sequence[int]) -> list[Message]:
        rows = list(s.scalars(select(Message).where(Message.id.in_(list(ids)))).all())
        if len(rows) != len(set(ids)):
            raise NotFound("some messages no longer exist")
        return rows

    def set_state(self, message_ids: Sequence[int], kind: str) -> list[int]:
        if kind not in _FIELD:
            raise ValidationError(f"unknown action {kind!r}")
        field, value = _FIELD[kind]
        op_ids = []
        with self._sessions() as s, s.begin():
            groups: dict[tuple[int, int], list[Message]] = defaultdict(list)
            for m in self._messages(s, message_ids):
                groups[(m.account_id, m.folder_id)].append(m)
            for (account_id, folder_id), msgs in groups.items():
                folder = s.get(Folder, folder_id)
                assert folder is not None
                undo = [{"id": m.id, field: getattr(m, field)} for m in msgs]
                for m in msgs:
                    setattr(m, field, value)
                op = enqueue(
                    s,
                    account_id=account_id,
                    kind=kind,
                    now=self._clock.now(),
                    payload={
                        "folder": folder.remote_id,
                        "remote_ids": [m.remote_id for m in msgs],
                        "undo": undo,
                    },
                )
                assert op is not None
                op_ids.append(op.id)
        return op_ids

    def move(self, message_ids: Sequence[int], target_folder_id: int) -> list[int]:
        op_ids = []
        with self._sessions() as s, s.begin():
            target = s.get(Folder, target_folder_id)
            if target is None or target.gone:
                raise NotFound("target folder not found")
            groups: dict[int, list[Message]] = defaultdict(list)
            for m in self._messages(s, message_ids):
                if m.account_id != target.account_id:
                    raise ValidationError("cannot move mail between accounts")
                if m.folder_id != target.id:
                    groups[m.folder_id].append(m)
            for folder_id, msgs in groups.items():
                source = s.get(Folder, folder_id)
                assert source is not None
                undo = [
                    {"id": m.id, "folder_id": m.folder_id, "remote_id": m.remote_id} for m in msgs
                ]
                remote_ids = [m.remote_id for m in msgs]
                for m in msgs:
                    m.folder_id = target.id
                    m.remote_id = f"{PENDING_PREFIX}{m.id}:{m.remote_id}"
                op = enqueue(
                    s,
                    account_id=target.account_id,
                    kind="move",
                    now=self._clock.now(),
                    payload={
                        "folder": source.remote_id,
                        "remote_ids": remote_ids,
                        "target": target.remote_id,
                        "undo": undo,
                    },
                )
                assert op is not None
                op_ids.append(op.id)
        return op_ids

    def send(self, account_id: int, draft: Draft) -> str:
        """Queue a message for sending from exactly this account. Returns its Message-ID."""
        with self._sessions() as s, s.begin():
            account = s.get(Account, account_id)
            if account is None:
                raise NotFound("sending account not found")
            if not draft.from_addr:
                draft.from_addr = account.email
            rcpts = recipients(draft)
            if not rcpts:
                raise ValidationError("add at least one recipient")
            msg = build_message(draft, now=self._clock.now())
            mid = str(msg["Message-ID"])
            del msg["Bcc"]
            enqueue(
                s,
                account_id=account_id,
                kind="send",
                now=self._clock.now(),
                idempotency_key=f"send:{mid}",
                payload=send_payload(msg.as_bytes(), account.email, rcpts, mid),
            )
        return mid
