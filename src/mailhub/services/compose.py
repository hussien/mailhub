"""ComposeService: drafts (new, reply, reply-all, forward), optimistic-locking saves and
idempotent sending (MAIL-3, MAIL-4, T-MAIL-04, T-MAIL-06, T-OUT-04).

Sending reserves a Message-ID on the draft first (an atomic conditional update), then queues
the message through ``MailActions.send`` with that fixed Message-ID. The outbox idempotency key
is derived from it, so a double-clicked or retried send never creates a second outbox row.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from email import message_from_bytes, policy
from email.message import Message as EmailMessage
from email.utils import formataddr, make_msgid
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.compose import Draft as OutgoingDraft
from mailhub.domain.compose import quote_text, signature_block
from mailhub.domain.errors import Conflict, NotFound, ValidationError
from mailhub.domain.mime import html_to_text, parse_message
from mailhub.domain.recipients import (
    forward_subject,
    invalid_entries,
    parse_addresses,
    reply_recipients,
    reply_subject,
    threading_headers,
)
from mailhub.domain.scope import AccountScope
from mailhub.services.mail_actions import MailActions
from mailhub.storage.models import Account, Folder, Message, MessageBody
from mailhub.storage.models import Draft as DraftRow
from mailhub.storage.repos import AccountRepo, SettingsRepo

log = logging.getLogger(__name__)

MODES = ("new", "reply", "reply_all", "forward")
REPLY_MODES = ("reply", "reply_all", "forward")
MAX_FIELD_ENTRIES = 500
_COLOR = re.compile(r"#[0-9a-fA-F]{3,8}")
# (account_id, folder remote id, message remote id) -> raw RFC 822 bytes of the original.
RawFetcher = Callable[[int, str, str], Awaitable[bytes]]


@dataclass(frozen=True)
class DraftView:
    id: int
    account_id: int
    reply_to_message_id: int | None
    mode: str
    to: list[str]
    cc: list[str]
    bcc: list[str]
    subject: str
    body_text: str
    version: int
    sent_message_id: str | None
    updated_at: datetime

    @property
    def sent(self) -> bool:
        return self.sent_message_id is not None

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "account_id": self.account_id,
            "reply_to_message_id": self.reply_to_message_id,
            "mode": self.mode,
            "to": self.to,
            "cc": self.cc,
            "bcc": self.bcc,
            "subject": self.subject,
            "body_text": self.body_text,
            "version": self.version,
            "sent": self.sent,
            "sent_message_id": self.sent_message_id,
            "updated_at": self.updated_at.isoformat(),
        }


@dataclass(frozen=True)
class AccountChoice:
    id: int
    email: str
    display_name: str
    color: str

    @property
    def label(self) -> str:
        if self.display_name and self.display_name != self.email:
            return f"{self.display_name} <{self.email}>"
        return self.email


@dataclass(frozen=True)
class SendResult:
    draft_id: int
    account_id: int
    message_id: str
    status: str = "queued"

    def to_json(self) -> dict[str, Any]:
        return {
            "draft_id": self.draft_id,
            "account_id": self.account_id,
            "message_id": self.message_id,
            "status": self.status,
        }


@dataclass
class DraftChanges:
    """Fields to change; ``None`` leaves a field as it is."""

    account_id: int | None = None
    to: list[str] | None = None
    cc: list[str] | None = None
    bcc: list[str] | None = None
    subject: str | None = None
    body_text: str | None = None


@dataclass
class DraftFields(DraftChanges):
    mode: str = "new"
    reply_to_message_id: int | None = None


class DraftConflict(Conflict):
    """A save with a stale version, or a change to a draft that was already sent. Carries the
    server copy, which the caller shows next to the user's own text."""

    def __init__(self, message: str, current: DraftView) -> None:
        super().__init__(message, etag=str(current.version))
        self.current = current


@dataclass
class _Original:
    """What a reply or forward needs from the original message."""

    message_id: int
    account_id: int
    message_id_header: str
    references: str | None
    subject: str
    from_addr: str
    to_addrs: str
    cc_addrs: str
    date: datetime
    preview: str
    has_attachments: bool
    body_text: str | None = None
    attachment_names: list[str] | None = None
    reply_to: list[str] = field(default_factory=list)
    folder_remote_id: str = ""
    remote_id: str = ""


def _view(d: DraftRow) -> DraftView:
    return DraftView(
        id=d.id,
        account_id=d.account_id,
        reply_to_message_id=d.reply_to_message_id,
        mode=d.mode,
        to=list(d.to_addrs or []),
        cc=list(d.cc_addrs or []),
        bcc=list(d.bcc_addrs or []),
        subject=d.subject,
        body_text=d.body_text,
        version=d.version,
        sent_message_id=d.sent_message_id,
        updated_at=d.updated_at,
    )


def _clean_list(values: Sequence[str] | None, name: str) -> list[str] | None:
    if values is None:
        return None
    out = [" ".join(str(v).split()) for v in values]
    out = [v for v in out if v]
    if len(out) > MAX_FIELD_ENTRIES:
        raise ValidationError(f"too many {name} recipients")
    return out


def _safe_color(color: str) -> str:
    return color if _COLOR.fullmatch(color or "") else "#999999"


def _from_header(account: Account) -> str:
    name = account.display_name if account.display_name != account.email else ""
    return formataddr((name, account.email)) if name else account.email


class ComposeService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        clock: Clock,
        actions: MailActions,
        fetch_raw: RawFetcher | None = None,
        fetch_timeout: float = 8.0,
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._actions = actions
        self._fetch_raw = fetch_raw
        self._fetch_timeout = fetch_timeout

    # -- reading -----------------------------------------------------------------------------

    def accounts(self) -> list[AccountChoice]:
        """Every account the user can send from (the From picker)."""
        with self._sessions() as s:
            return [
                AccountChoice(a.id, a.email, a.display_name, _safe_color(a.color))
                for a in AccountRepo(s).list(AccountScope.all())
            ]

    def get(self, draft_id: int) -> DraftView:
        with self._sessions() as s:
            d = s.get(DraftRow, draft_id)
            if d is None:
                raise NotFound("draft not found")
            return _view(d)

    def list_drafts(self, scope: AccountScope, *, include_sent: bool = False) -> list[DraftView]:
        with self._sessions() as s:
            q = select(DraftRow).where(scope.apply(DraftRow.account_id))
            if not include_sent:
                q = q.where(DraftRow.sent_message_id.is_(None))
            return [_view(d) for d in s.scalars(q.order_by(DraftRow.updated_at.desc())).all()]

    # -- creating ----------------------------------------------------------------------------

    def default_account_id(self) -> int:
        """First account in the active scope (falls back to the first account at all)."""
        with self._sessions() as s:
            scope, _ = SettingsRepo(s).active_scope()
            accounts = AccountRepo(s).list(scope) or AccountRepo(s).list(AccountScope.all())
            if not accounts:
                raise ValidationError("add an account before writing mail")
            return accounts[0].id

    def new_draft(self, account_id: int | None = None) -> DraftView:
        return self._insert(DraftFields(account_id=account_id), original=None)

    async def reply_draft(
        self, message_id: int, mode: str, *, account_id: int | None = None
    ) -> DraftView:
        """A prefilled draft answering (or forwarding) a message. The From account defaults
        to the account that received the original."""
        if mode not in REPLY_MODES:
            raise ValidationError(f"unknown compose mode {mode!r}")
        original = await self._load_original(message_id)
        return self._insert(
            DraftFields(account_id=account_id, mode=mode, reply_to_message_id=message_id),
            original=original,
        )

    async def create(self, fields: DraftFields) -> DraftView:
        """API create: a reply prefill when a message is given, then explicit fields win."""
        if fields.mode not in MODES:
            raise ValidationError(f"unknown compose mode {fields.mode!r}")
        original = None
        if fields.mode in REPLY_MODES:
            if fields.reply_to_message_id is None:
                raise ValidationError(f"{fields.mode} needs reply_to_message_id")
            original = await self._load_original(fields.reply_to_message_id)
        elif fields.reply_to_message_id is not None:
            raise ValidationError("a new message cannot reply to another")
        return self._insert(fields, original=original)

    def _insert(self, fields: DraftFields, original: _Original | None) -> DraftView:
        now = self._clock.now()
        with self._sessions() as s, s.begin():
            account_id = fields.account_id
            if account_id is None:
                account_id = original.account_id if original else self.default_account_id()
            account = s.get(Account, account_id)
            if account is None:
                raise NotFound("sending account not found")
            to: list[str] = []
            cc: list[str] = []
            subject = ""
            body = signature_block(account.signature_html)
            if original is not None:
                own = [a.email for a in AccountRepo(s).list(AccountScope.all())]
                stored_in = s.get(Account, original.account_id)
                subject, to, cc, quoted = self._prefill(
                    fields.mode, original, own, stored_in.email if stored_in else None
                )
                body = f"{body}\n\n{quoted}" if body else f"\n\n{quoted}"
            d = DraftRow(
                account_id=account.id,
                reply_to_message_id=original.message_id if original else None,
                mode=fields.mode,
                to_addrs=_clean_list(fields.to, "To") if fields.to is not None else to,
                cc_addrs=_clean_list(fields.cc, "Cc") if fields.cc is not None else cc,
                bcc_addrs=_clean_list(fields.bcc, "Bcc") or [],
                subject=fields.subject if fields.subject is not None else subject,
                body_text=fields.body_text if fields.body_text is not None else body,
                body_html=None,
                version=1,
                created_at=now,
                updated_at=now,
            )
            s.add(d)
            s.flush()
            return _view(d)

    @staticmethod
    def _prefill(
        mode: str, o: _Original, own: list[str], account_address: str | None = None
    ) -> tuple[str, list[str], list[str], str]:
        when = o.date.strftime("%a, %d %b %Y %H:%M UTC")
        text = o.body_text if o.body_text is not None else o.preview
        sender = o.from_addr or "unknown sender"
        if mode == "forward":
            lines = [
                "---------- Forwarded message ----------",
                f"From: {o.from_addr}",
                f"Date: {when}",
                f"Subject: {o.subject}",
                f"To: {o.to_addrs}",
            ]
            if o.cc_addrs:
                lines.append(f"Cc: {o.cc_addrs}")
            lines += ["", text.rstrip("\n")]
            if o.attachment_names:
                lines += [
                    "",
                    "Attachments of the original message (not included): "
                    + ", ".join(o.attachment_names),
                ]
            elif o.has_attachments and o.attachment_names is None:
                lines += ["", "The original message has attachments (not included)."]
            return forward_subject(o.subject), [], [], "\n".join(lines)
        rcpts = reply_recipients(
            mode=mode,
            from_addr=o.from_addr,
            to=o.to_addrs,
            cc=o.cc_addrs,
            reply_to=o.reply_to or None,
            own_addresses=own,
            account_address=account_address,
        )
        quoted = f"On {when}, {sender} wrote:\n{quote_text(text)}"
        return reply_subject(o.subject), rcpts.to, rcpts.cc, quoted

    async def _load_original(self, message_id: int) -> _Original:
        with self._sessions() as s:
            m = s.get(Message, message_id)
            if m is None:
                raise NotFound("the original message no longer exists")
            folder = s.get(Folder, m.folder_id)
            o = _Original(
                message_id=m.id,
                account_id=m.account_id,
                message_id_header=m.message_id_header,
                references=m.references,
                subject=m.subject,
                from_addr=m.from_addr,
                to_addrs=m.to_addrs,
                cc_addrs=m.cc_addrs,
                date=m.date,
                preview=m.preview,
                has_attachments=m.has_attachments,
                folder_remote_id=folder.remote_id if folder else "",
                remote_id=m.remote_id,
            )
            body = s.get(MessageBody, m.id)
            if body is not None:
                o.body_text = body.text or html_to_text(body.html)
                o.attachment_names = [
                    str(a.get("filename") or "attachment")
                    for a in body.attachments
                    if not a.get("inline")
                ]
        await self._enrich_from_server(o)
        return o

    async def _enrich_from_server(self, o: _Original) -> None:
        """Reply-To is not stored locally; fetch the original (best effort) to honour it and
        to quote the full body when it is not cached. Offline, From and the preview are used."""
        if self._fetch_raw is None or not o.folder_remote_id:
            return
        try:
            raw = await asyncio.wait_for(
                self._fetch_raw(o.account_id, o.folder_remote_id, o.remote_id),
                self._fetch_timeout,
            )
        except Exception as exc:  # offline, stale id, timeout: fall back to what we have
            log.info("could not fetch original message %s: %s", o.message_id, exc)
            return
        headers: EmailMessage = message_from_bytes(raw, policy=policy.compat32)
        with contextlib.suppress(Exception):
            o.reply_to = [str(a) for a in parse_addresses(str(headers.get("Reply-To") or ""))]
        if o.body_text is None or o.attachment_names is None:
            parsed = parse_message(raw)
            if o.body_text is None:
                o.body_text = parsed.text_body or html_to_text(parsed.html_body)
            if o.attachment_names is None:
                o.attachment_names = [a.filename for a in parsed.attachments if not a.inline]

    # -- saving ------------------------------------------------------------------------------

    def update(self, draft_id: int, version: int, changes: DraftChanges) -> DraftView:
        """Save with optimistic locking. A stale ``version`` raises ``DraftConflict`` with the
        server copy and changes nothing, unless the change would not alter the server copy
        (e.g. the same save sent twice)."""
        to = _clean_list(changes.to, "To")
        cc = _clean_list(changes.cc, "Cc")
        bcc = _clean_list(changes.bcc, "Bcc")
        with self._sessions() as s, s.begin():
            d = s.get(DraftRow, draft_id)
            if d is None:
                raise NotFound("draft not found")
            current = _view(d)
            values: dict[str, Any] = {}
            if changes.account_id is not None and changes.account_id != d.account_id:
                new_acct = s.get(Account, changes.account_id)
                if new_acct is None:
                    raise NotFound("sending account not found")
                values["account_id"] = new_acct.id
                old_acct = s.get(Account, d.account_id)
                body = changes.body_text if changes.body_text is not None else d.body_text
                old_sig = signature_block(old_acct.signature_html) if old_acct else ""
                if old_sig and old_sig in body:
                    body = body.replace(old_sig, signature_block(new_acct.signature_html), 1)
                    values["body_text"] = body
            for key, val in (
                ("to_addrs", to),
                ("cc_addrs", cc),
                ("bcc_addrs", bcc),
                ("subject", changes.subject),
                ("body_text", changes.body_text),
            ):
                if val is not None:
                    values.setdefault(key, val)
            unchanged = all(getattr(d, k) == v for k, v in values.items())
            if d.sent_message_id is not None:
                raise DraftConflict("this draft was already sent", current)
            if version != d.version:
                if unchanged:
                    return current
                raise DraftConflict("this draft was changed somewhere else (another tab?)", current)
            if unchanged:
                return current
            values["version"] = d.version + 1
            values["updated_at"] = self._clock.now()
            res = s.execute(
                update(DraftRow)
                .where(
                    DraftRow.id == draft_id,
                    DraftRow.version == version,
                    DraftRow.sent_message_id.is_(None),
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            if res.rowcount != 1:  # type: ignore[attr-defined]  # lost a race with another save
                raise DraftConflict(
                    "this draft was changed somewhere else (another tab?)", self.get(draft_id)
                )
            s.expire(d)
            return _view(d)

    def delete(self, draft_id: int) -> None:
        with self._sessions() as s, s.begin():
            d = s.get(DraftRow, draft_id)
            if d is None:
                raise NotFound("draft not found")
            s.delete(d)

    # -- sending -----------------------------------------------------------------------------

    def send(self, draft_id: int) -> SendResult:
        """Queue the draft from exactly its chosen account. Idempotent: repeating it (double
        click, retry after a timeout) returns the same result and queues nothing new."""
        reserved_here = False
        with self._sessions() as s, s.begin():
            d = s.get(DraftRow, draft_id)
            if d is None:
                raise NotFound("draft not found")
            account = s.get(Account, d.account_id)
            if account is None:
                raise NotFound("sending account not found")
            if d.sent_message_id is None:
                self._validate_for_send(d)
                domain = account.email.rsplit("@", 1)[-1] or "mailhub.local"
                mid = make_msgid(domain=domain)
                res = s.execute(
                    update(DraftRow)
                    .where(DraftRow.id == draft_id, DraftRow.sent_message_id.is_(None))
                    .values(sent_message_id=mid, updated_at=self._clock.now())
                    .execution_options(synchronize_session=False)
                )
                reserved_here = res.rowcount == 1  # type: ignore[attr-defined]
        with self._sessions() as s:
            d = s.get(DraftRow, draft_id)
            account = s.get(Account, d.account_id) if d is not None else None
            if d is None or account is None or d.sent_message_id is None:
                raise NotFound("draft not found")
            mid = d.sent_message_id
            out = OutgoingDraft(
                from_addr=_from_header(account),
                to=[str(a) for a in parse_addresses(d.to_addrs)],
                cc=[str(a) for a in parse_addresses(d.cc_addrs)],
                bcc=[str(a) for a in parse_addresses(d.bcc_addrs)],
                subject=d.subject,
                text=d.body_text,
                message_id=mid,
            )
            if d.mode in ("reply", "reply_all") and d.reply_to_message_id is not None:
                orig = s.get(Message, d.reply_to_message_id)
                if orig is not None:
                    irt, refs = threading_headers(orig.message_id_header, orig.references)
                    out.in_reply_to = irt
                    out.references = refs
            account_id = account.id
        try:
            self._actions.send(account_id, out)
        except IntegrityError:
            # A concurrent identical send inserted the same outbox row first.
            log.info("draft %s: send already queued", draft_id)
        except Exception:
            if reserved_here:
                self._release(draft_id, mid)
            raise
        return SendResult(draft_id=draft_id, account_id=account_id, message_id=mid)

    @staticmethod
    def _validate_for_send(d: DraftRow) -> None:
        entries = [*(d.to_addrs or []), *(d.cc_addrs or []), *(d.bcc_addrs or [])]
        if not entries:
            raise ValidationError("add at least one recipient")
        bad = invalid_entries(entries)
        if bad:
            raise ValidationError("not a valid address: " + ", ".join(bad[:5]))

    def _release(self, draft_id: int, mid: str) -> None:
        with self._sessions() as s, s.begin():
            s.execute(
                update(DraftRow)
                .where(DraftRow.id == draft_id, DraftRow.sent_message_id == mid)
                .values(sent_message_id=None)
                .execution_options(synchronize_session=False)
            )
