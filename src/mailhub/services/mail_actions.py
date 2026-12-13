"""Mail actions that change remote state: optimistic local change + outbox row.

Sprint 1 covers the outbox path (flag, read, move, delete, send). Sprint 2 builds the full
MailService (threads, compose UI, bulk actions) on top of this.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.activity import quoted
from mailhub.domain.compose import Draft, build_message, recipients
from mailhub.domain.errors import Conflict, NotFound, ValidationError
from mailhub.domain.recipients import parse_addresses
from mailhub.domain.send_safety import SendingDisabled, SendNotAuthorized, require_intent
from mailhub.services.activity import ActivityLog, recipients_text
from mailhub.storage import fts, send_audit
from mailhub.storage.models import (
    Account,
    AccountKind,
    Folder,
    Message,
    OperationStatus,
    PendingOperation,
    SendAudit,
    SendStatus,
)
from mailhub.storage.repos import SettingsRepo
from mailhub.storage.tagkeep import retain_tags
from mailhub.sync.apply import PENDING_PREFIX
from mailhub.sync.outbox import enqueue, send_payload

if TYPE_CHECKING:
    from mailhub.domain.send_safety import SendIntent

_FIELD = {
    "flag": ("is_flagged", True),
    "unflag": ("is_flagged", False),
    "mark_read": ("is_read", True),
    "mark_unread": ("is_read", False),
}
BULK_ACTIONS = frozenset({"archive", "delete", *_FIELD})
MAX_BULK = 5000


@dataclass
class AccountOutcome:
    """What a bulk action did for one account. ``error`` set: nothing changed there."""

    account_id: int
    message_ids: list[int] = field(default_factory=list)
    op_ids: list[int] = field(default_factory=list)
    error: str | None = None


@dataclass
class BulkResult:
    action: str
    accounts: list[AccountOutcome] = field(default_factory=list)
    missing: list[int] = field(default_factory=list)

    @property
    def applied(self) -> list[int]:
        return sorted(i for a in self.accounts if a.error is None for i in a.message_ids)

    @property
    def errors(self) -> list[AccountOutcome]:
        return [a for a in self.accounts if a.error is not None]


def _remote(msgs: Sequence[Message]) -> list[Message]:
    """Rows that exist on the server under their current id. Rows moved locally ("pending:")
    wait for their server copy; their local state still changes."""
    return [m for m in msgs if not m.remote_id.startswith(PENDING_PREFIX)]


READ_ONLY_TEXT = (
    "This is a read-only copy from Outlook on the web: change it in Outlook "
    "(mailhub follows at the next collection)."
)


class ReadOnlyCopy(ValidationError):
    """A change to a read-only copy of a web account's mail (only tags are mailhub's own)."""


def refuse_read_only(s: Session, msgs: Sequence[Message]) -> None:
    account_ids = {m.account_id for m in msgs}
    if account_ids and s.scalar(
        select(Account.id).where(Account.id.in_(account_ids), Account.kind == AccountKind.WEB)
    ):
        raise ReadOnlyCopy(READ_ONLY_TEXT)


class TooLateToUndo(Conflict):
    """Undo after the message left the undo window and is being sent (or was sent)."""


def _addresses(values: Sequence[str]) -> list[str]:
    return [a.email for a in parse_addresses(list(values))]


class MailActions:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        clock: Clock,
        on_queued: Callable[[int], None] | None = None,
        activity: ActivityLog | None = None,
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._on_queued = on_queued
        self.activity = activity

    def _log(self, action: str, message_ids: Sequence[int], extra: str = "") -> None:
        if self.activity is not None:
            self.activity.messages(action, message_ids, extra)

    def _queued(self, account_ids: Iterable[int]) -> None:
        """Called after commit: lets the account's worker send the new outbox rows now."""
        if self._on_queued is not None:
            for a in sorted(set(account_ids)):
                self._on_queued(a)

    def _messages(self, s: Session, ids: Sequence[int]) -> list[Message]:
        rows = list(s.scalars(select(Message).where(Message.id.in_(list(ids)))).all())
        if len(rows) != len(set(ids)):
            raise NotFound("some messages no longer exist")
        return rows

    def _set_state_in(
        self, s: Session, msgs: Sequence[Message], kind: str, *, only_changed: bool = False
    ) -> list[int]:
        field_name, value = _FIELD[kind]
        refuse_read_only(s, msgs)
        groups: dict[tuple[int, int], list[Message]] = defaultdict(list)
        for m in msgs:
            if only_changed and getattr(m, field_name) == value:
                continue
            groups[(m.account_id, m.folder_id)].append(m)
        op_ids = []
        for (account_id, folder_id), group in groups.items():
            folder = s.get(Folder, folder_id)
            assert folder is not None
            undo = [{"id": m.id, field_name: getattr(m, field_name)} for m in group]
            for m in group:
                setattr(m, field_name, value)
            remote = _remote(group)
            if not remote:
                continue
            op = enqueue(
                s,
                account_id=account_id,
                kind=kind,
                now=self._clock.now(),
                payload={
                    "folder": folder.remote_id,
                    "remote_ids": [m.remote_id for m in remote],
                    "undo": undo,
                },
            )
            assert op is not None
            op_ids.append(op.id)
        return op_ids

    def set_state(self, message_ids: Sequence[int], kind: str, *, quiet: bool = False) -> list[int]:
        """``quiet``: not written to the activity log (the caller logs it, e.g. "Read")."""
        if kind not in _FIELD:
            raise ValidationError(f"unknown action {kind!r}")
        with self._sessions() as s, s.begin():
            msgs = self._messages(s, message_ids)
            accounts = [m.account_id for m in msgs]
            op_ids = self._set_state_in(s, msgs, kind)
        if op_ids:
            self._queued(accounts)
        if not quiet:
            self._log(kind, message_ids)
        return op_ids

    def _move_in(self, s: Session, msgs: Sequence[Message], target: Folder) -> list[int]:
        refuse_read_only(s, msgs)
        groups: dict[int, list[Message]] = defaultdict(list)
        for m in msgs:
            if m.account_id != target.account_id:
                raise ValidationError("cannot move mail between accounts")
            if m.folder_id != target.id:
                groups[m.folder_id].append(m)
        op_ids = []
        for folder_id, group in groups.items():
            source = s.get(Folder, folder_id)
            assert source is not None
            remote = _remote(group)
            undo = [
                {"id": m.id, "folder_id": m.folder_id, "remote_id": m.remote_id} for m in remote
            ]
            remote_ids = [m.remote_id for m in remote]
            for m in group:
                m.folder_id = target.id
                if m in remote:
                    m.remote_id = f"{PENDING_PREFIX}{m.id}:{m.remote_id}"
            if not remote:
                continue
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

    def move(self, message_ids: Sequence[int], target_folder_id: int) -> list[int]:
        with self._sessions() as s, s.begin():
            target = s.get(Folder, target_folder_id)
            if target is None or target.gone:
                raise NotFound("target folder not found")
            account_id = target.account_id
            role, name = target.role, target.name
            op_ids = self._move_in(s, self._messages(s, message_ids), target)
        if op_ids:
            self._queued([account_id])
        if role == "archive":
            self._log("archive", message_ids)
        elif role == "trash":
            self._log("delete", message_ids)
        else:
            self._log("move", message_ids, f"to {name}")
        return op_ids

    def undo_delete(self, message_id: int, folder_id: int) -> None:
        """Bring a message deleted to Trash back to ``folder_id`` (the row's Undo).

        While the move to Trash is still waiting in the outbox it is simply taken out (nothing
        reaches the server). Once it has reached the server and the Trash copy is synced, the
        message is moved back like any move. In between, ``Conflict`` asks to try again."""
        with self._sessions() as s, s.begin():
            m = s.get(Message, message_id)
            if m is None:
                raise NotFound("This message was deleted for good.")
            if m.folder_id == folder_id:
                return
            refuse_read_only(s, [m])
            target = s.get(Folder, folder_id)
            if target is None or target.gone or target.account_id != m.account_id:
                raise NotFound("The folder it came from no longer exists.")
            if not m.remote_id.startswith(PENDING_PREFIX):
                ops = self._move_in(s, [m], target)
                undone_locally = False
            else:
                ops, undone_locally = [], self._cancel_queued_move(s, m)
                if not undone_locally:
                    raise Conflict("The delete is reaching the server. Try Undo again shortly.")
            account_id = m.account_id
        if ops:
            self._queued([account_id])
        self._log("undo_delete", [message_id], "" if undone_locally else "moved back from Trash")

    @staticmethod
    def _cancel_queued_move(s: Session, m: Message) -> bool:
        """Take ``m`` out of a move still queued (never tried) and put the row back as it
        was. False when no such move is waiting (it is running or done)."""
        ops = s.scalars(
            select(PendingOperation).where(
                PendingOperation.account_id == m.account_id,
                PendingOperation.kind == "move",
                PendingOperation.status == OperationStatus.QUEUED,
                PendingOperation.attempts == 0,
            )
        ).all()
        for op in ops:
            undo = [u for u in op.payload.get("undo", []) if u.get("id") == m.id]
            if not undo:
                continue
            entry = undo[0]
            rest_undo = [u for u in op.payload["undo"] if u.get("id") != m.id]
            rest_ids = [r for r in op.payload["remote_ids"] if r != entry["remote_id"]]
            if rest_ids:
                op.payload = {**op.payload, "undo": rest_undo, "remote_ids": rest_ids}
            else:
                s.delete(op)
            m.folder_id = int(entry["folder_id"])
            m.remote_id = str(entry["remote_id"])
            return True
        return False

    def _role_folder(self, s: Session, account_id: int, role: str) -> Folder | None:
        return s.scalar(
            select(Folder)
            .where(Folder.account_id == account_id, Folder.role == role, Folder.gone.is_(False))
            .order_by(Folder.id)
            .limit(1)
        )

    def _delete_in(self, s: Session, msgs: Sequence[Message], account_id: int) -> list[int]:
        """Move to Trash; mail already in Trash is deleted for good."""
        refuse_read_only(s, msgs)
        trash = self._role_folder(s, account_id, "trash")
        if trash is None:
            raise ValidationError("this account has no Trash folder")
        in_trash = [m for m in msgs if m.folder_id == trash.id]
        if len(_remote(in_trash)) != len(in_trash):
            # The move to Trash has not reached the server yet; deleting the local row now
            # would bring the message back when the server copy syncs.
            raise ValidationError("some messages are still moving to Trash; try again shortly")
        op_ids = self._move_in(s, [m for m in msgs if m.folder_id != trash.id], trash)
        remote = _remote(in_trash)
        if remote:
            op = enqueue(
                s,
                account_id=account_id,
                kind="delete",
                now=self._clock.now(),
                payload={"folder": trash.remote_id, "remote_ids": [m.remote_id for m in remote]},
            )
            assert op is not None
            op_ids.append(op.id)
        if in_trash:
            gone = [m.id for m in in_trash]
            retain_tags(s, gone, self._clock.now())  # if it is seen again, its tags come back
            fts.delete_messages(s, gone)
            s.execute(delete(Message).where(Message.id.in_(gone)))
        return op_ids

    def bulk(self, message_ids: Sequence[int], action: str) -> BulkResult:
        """Apply one action to messages of several accounts (MAIL-5).

        Each account is handled on its own: a problem with one (such as no Archive folder)
        is reported for that account and the others still change. Local state changes at once;
        the outbox gets one operation per (account, folder).
        """
        if action not in BULK_ACTIONS:
            raise ValidationError(f"unknown action {action!r}")
        ids = list(dict.fromkeys(message_ids))
        if not ids:
            raise ValidationError("select at least one message")
        if len(ids) > MAX_BULK:
            raise ValidationError(f"at most {MAX_BULK} messages at once")
        result = BulkResult(action)
        planned = self.activity.describe(action, ids) if self.activity is not None else []
        with self._sessions() as s, s.begin():
            rows = list(s.scalars(select(Message).where(Message.id.in_(ids))).all())
            found = {m.id for m in rows}
            result.missing = [i for i in ids if i not in found]
            by_account: dict[int, list[Message]] = defaultdict(list)
            for m in sorted(rows, key=lambda x: x.id):
                by_account[m.account_id].append(m)
            for account_id, msgs in sorted(by_account.items()):
                outcome = AccountOutcome(account_id, [m.id for m in msgs])
                result.accounts.append(outcome)
                try:
                    with s.begin_nested():
                        refuse_read_only(s, msgs)
                        if action == "archive":
                            target = self._role_folder(s, account_id, "archive")
                            if target is None:
                                raise ValidationError("this account has no Archive folder")
                            outcome.op_ids = self._move_in(s, msgs, target)
                        elif action == "delete":
                            outcome.op_ids = self._delete_in(s, msgs, account_id)
                        else:
                            outcome.op_ids = self._set_state_in(s, msgs, action, only_changed=True)
                except ValidationError as exc:
                    outcome.error = str(exc)
        self._queued(o.account_id for o in result.accounts if o.op_ids)
        if self.activity is not None:
            ok = {o.account_id for o in result.accounts if o.error is None}
            self.activity.record_many((a, d, n) for aid, a, d, n in planned if aid in ok)
        return result

    def send(
        self,
        account_id: int,
        draft: Draft,
        intent: SendIntent,
        *,
        draft_id: int | None = None,
    ) -> str:
        """Queue a message for sending from exactly this account. Returns its Message-ID.

        Only an explicit user action may send: ``intent`` must be the ``SendIntent`` the
        Send request handler made (``mailhub.web.send_intent``); anything else is refused.
        The row waits in the outbox for the undo delay (``not_before``). With sending turned
        off (globally or for this account) nothing is queued and ``SendingDisabled`` is
        raised. Repeating a send with the same Message-ID queues nothing new."""
        now = self._clock.now()
        checked = require_intent(intent, now)
        refused: str | None = None
        not_before = now
        label = ""
        with self._sessions() as s, s.begin():
            account = s.get(Account, account_id)
            if account is None or account.is_web:
                raise NotFound("sending account not found")
            if not draft.from_addr:
                draft.from_addr = account.email
            rcpts = recipients(draft)
            if not rcpts:
                raise ValidationError("add at least one recipient")
            msg = build_message(draft, now=now)
            mid = str(msg["Message-ID"])
            if s.scalar(
                select(PendingOperation.id).where(PendingOperation.idempotency_key == f"send:{mid}")
            ):
                return mid  # the same send again (double click, retry): nothing new
            settings = SettingsRepo(s).send_settings()
            refused = settings.blocked(account_id)
            audit_args: dict[str, Any] = {
                "account": account,
                "trigger": checked.trigger,
                "from_addr": account.email,
                "to": _addresses(draft.to),
                "cc": _addresses(draft.cc),
                "bcc": _addresses(draft.bcc),
                "subject": draft.subject,
                "message_id": mid,
                "draft_id": draft_id,
            }
            if refused is None:
                if s.scalar(select(SendAudit.id).where(SendAudit.intent_token == checked.token)):
                    raise SendNotAuthorized("this Send action was already used; press Send again")
                not_before = now + timedelta(seconds=settings.undo_seconds)
                del msg["Bcc"]
                op = enqueue(
                    s,
                    account_id=account_id,
                    kind="send",
                    now=now,
                    idempotency_key=f"send:{mid}",
                    payload=send_payload(msg.as_bytes(), account.email, rcpts, mid),
                    not_before=not_before,
                    intent_token=checked.token,
                )
                if op is None:
                    return mid  # a concurrent identical send queued it first
                send_audit.record(
                    s,
                    now=now,
                    status=SendStatus.QUEUED,
                    op_id=op.id,
                    intent_token=checked.token,
                    not_before=not_before,
                    note=f"undo window {settings.undo_seconds} s",
                    **audit_args,
                )
                label = send_audit.account_label(account)
        if refused is not None:
            with self._sessions() as s, s.begin():
                send_audit.record(
                    s,
                    now=now,
                    status=SendStatus.REFUSED,
                    note=refused,
                    **{**audit_args, "account": s.get(Account, account_id)},
                )
            if self.activity is not None:
                self.activity.record(
                    "send_refused",
                    f"{quoted(draft.subject)}  ({refused})",
                    account=self.activity.account_name(account_id),
                )
            raise SendingDisabled(refused)
        self._queued([account_id])
        if self.activity is not None:
            wait = int((not_before - now).total_seconds())
            when = f"  (goes out in {wait} s unless undone)" if wait else ""
            if draft.in_reply_to:
                when = "  (reply)" + when
            self.activity.record(
                "send",
                f"{quoted(draft.subject)}  "
                f"{recipients_text(audit_args['to'], audit_args['cc'], audit_args['bcc'])}{when}",
                account=label,
            )
        return mid

    def cancel_send_in(self, s: Session, message_id: str) -> SendAudit | None:
        """Take a queued send out of the outbox (Undo), in the caller's transaction.

        Allowed while the row is queued and was never tried: inside the undo window, or held
        because sending is off. Raises ``TooLateToUndo`` once it is in flight or done."""
        op = s.scalar(
            select(PendingOperation).where(PendingOperation.idempotency_key == f"send:{message_id}")
        )
        if op is None:
            raise NotFound("this message is not waiting to be sent")
        op_id, token = op.id, op.intent_token
        res = s.execute(
            delete(PendingOperation)
            .where(
                PendingOperation.id == op_id,
                PendingOperation.status == OperationStatus.QUEUED,
                PendingOperation.attempts == 0,
            )
            .execution_options(synchronize_session=False)
        )
        if res.rowcount != 1:  # type: ignore[attr-defined]
            s.refresh(op)
            if op.status == OperationStatus.DONE:
                raise TooLateToUndo("Too late to undo: the message was already sent.")
            if op.status in (OperationStatus.FAILED, OperationStatus.CONFLICT):
                raise TooLateToUndo("Too late to undo: sending already failed (see Sent audit).")
            raise TooLateToUndo("Too late to undo: the message is already being sent.")
        audit = (
            s.scalar(select(SendAudit).where(SendAudit.intent_token == token)) if token else None
        )
        if audit is not None:
            send_audit.transition(s, audit, SendStatus.UNDONE, self._clock.now(), "undo")
        return audit
