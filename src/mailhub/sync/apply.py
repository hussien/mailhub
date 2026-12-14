"""Apply one ChangeSet page to the database. Synchronous on purpose: it runs inside one
transaction with no await points, so cancelling a worker can never leave a partial write
(T-ACC-07), and the folder cursor is saved in the same transaction as the data (T-SYNC-05).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from mailhub.domain.mime import ParsedMessage, parse_message
from mailhub.providers.base import ChangeSet
from mailhub.storage import fts
from mailhub.storage.models import Folder, Message, OperationStatus, PendingOperation
from mailhub.storage.tagkeep import restore_tags, retain_tags

PENDING_PREFIX = "pending:"


@dataclass
class ApplyStats:
    inserted: int = 0
    rematched: int = 0
    updated: int = 0
    deleted: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.inserted or self.rematched or self.updated or self.deleted)


def set_kinds(m: Message, parsed: ParsedMessage) -> None:
    """The inbox-tab flags of a row from its parsed headers (``domain/mail_kinds.py``)."""
    m.is_ad, m.is_meeting, m.kinds_checked = parsed.is_ad, parsed.is_meeting, True


def _flag_state(flags: frozenset[str]) -> tuple[bool, bool]:
    lowered = {f.lower() for f in flags}
    return "\\seen" in lowered, "\\flagged" in lowered


FLAG_OPS = ("flag", "unflag", "mark_read", "mark_unread")


def _locally_pending(s: Session, folder: Folder) -> set[str]:
    """Remote ids in this folder with a flag change still waiting in the outbox. The server's
    flags for them are older than ours, so a sync pass must not overwrite the local state."""
    ops = s.scalars(
        select(PendingOperation).where(
            PendingOperation.account_id == folder.account_id,
            PendingOperation.kind.in_(FLAG_OPS),
            PendingOperation.status.in_((OperationStatus.QUEUED, OperationStatus.IN_FLIGHT)),
        )
    ).all()
    return {
        str(rid)
        for op in ops
        if op.payload.get("folder") == folder.remote_id
        for rid in op.payload.get("remote_ids", [])
    }


def apply_changeset(s: Session, folder: Folder, cs: ChangeSet, now: datetime) -> ApplyStats:
    stats = ApplyStats()
    gen = cs.generation
    pending = _locally_pending(s, folder)
    inserted: list[Message] = []

    rows = s.scalars(select(Message).where(Message.folder_id == folder.id)).all()
    by_remote = {m.remote_id: m for m in rows}
    stale_by_msgid: dict[str, list[Message]] = {}
    for m in rows:
        # Rows moved here locally ("pending:") wait for the server copy, which may come with a
        # new remote id (IMAP UID, Graph message id): matched by Message-ID, so the row and its
        # tags survive the move. With a generation, rows of older generations match too.
        if m.remote_id.startswith(PENDING_PREFIX) or (
            gen is not None and not m.remote_id.startswith(gen)
        ):
            stale_by_msgid.setdefault(m.message_id_header, []).append(m)

    for rm in cs.new:
        is_read, is_flagged = _flag_state(rm.flags)
        existing = by_remote.get(rm.remote_id)
        if existing is not None:
            if not existing.kinds_checked and rm.header_bytes:
                before = (existing.is_ad, existing.is_meeting)
                set_kinds(existing, parse_message(rm.header_bytes, headers_only=True))
                if (existing.is_ad, existing.is_meeting) != before:
                    stats.updated += 1
            if rm.remote_id in pending:
                continue
            if (existing.is_read, existing.is_flagged) != (is_read, is_flagged):
                existing.is_read, existing.is_flagged = is_read, is_flagged
                stats.updated += 1
            continue
        parsed = parse_message(rm.header_bytes, headers_only=True)
        stale = stale_by_msgid.get(parsed.message_id)
        if stale:
            # Same message under a new remote id (UIDVALIDITY change): keep the local row and
            # its id, so tags and task links survive (T-SYNC-06, TAG-4).
            m = stale.pop(0)
            m.remote_id = rm.remote_id
            m.is_read, m.is_flagged = is_read, is_flagged
            set_kinds(m, parsed)
            by_remote[rm.remote_id] = m
            stats.rematched += 1
            continue
        ctype = rm.header_bytes.lower()
        new_row = Message(
            account_id=folder.account_id,
            folder_id=folder.id,
            remote_id=rm.remote_id,
            message_id_header=parsed.message_id,
            thread_key=parsed.thread_root,
            in_reply_to=parsed.in_reply_to,
            references=" ".join(parsed.references) or None,
            subject=parsed.subject,
            from_addr=parsed.from_addr,
            to_addrs=", ".join(parsed.to_addrs),
            cc_addrs=", ".join(parsed.cc_addrs),
            date=parsed.date or rm.internal_date or now,
            preview="",
            is_read=is_read,
            is_flagged=is_flagged,
            has_attachments=b"multipart/mixed" in ctype,
            is_ad=parsed.is_ad,
            is_meeting=parsed.is_meeting,
            kinds_checked=True,
        )
        s.add(new_row)
        s.flush()
        fts.index_message(
            s,
            new_row.id,
            subject=new_row.subject,
            sender=new_row.from_addr,
            recipients=f"{new_row.to_addrs} {new_row.cc_addrs}".strip(),
        )
        by_remote[rm.remote_id] = new_row
        inserted.append(new_row)
        stats.inserted += 1
    if inserted:  # tags parked when this message was removed earlier (TAG-4)
        restore_tags(s, inserted, now)

    for rid, flags in cs.flags.items():
        row = by_remote.get(rid)
        if row is None or rid in pending:
            continue
        is_read, is_flagged = _flag_state(flags)
        if (row.is_read, row.is_flagged) != (is_read, is_flagged):
            row.is_read, row.is_flagged = is_read, is_flagged
            stats.updated += 1

    doomed: list[int] = []
    for rid in cs.deleted:
        row = by_remote.pop(rid, None)
        if row is not None:
            doomed.append(row.id)
    if cs.full_snapshot and cs.covers is not None:
        new_ids = {rm.remote_id for rm in cs.new}
        for rid, m in by_remote.items():
            if rid not in cs.flags and rid not in new_ids and cs.covers(rid):
                doomed.append(m.id)
    if gen is not None and cs.initial_done:
        # Resync finished: rows still on an old generation are gone from the server.
        # Rows marked "pending:" were moved here locally and wait for the server copy.
        doomed.extend(
            m.id
            for ms in stale_by_msgid.values()
            for m in ms
            if not m.remote_id.startswith(PENDING_PREFIX)
        )
    if doomed:
        retain_tags(s, doomed, now)
        fts.delete_messages(s, doomed)
        s.execute(delete(Message).where(Message.id.in_(doomed)))
        stats.deleted += len(doomed)

    folder.cursor = cs.cursor
    return stats


def remove_folder_messages(s: Session, folder: Folder, now: datetime) -> int:
    ids = list(s.scalars(select(Message.id).where(Message.folder_id == folder.id)).all())
    if ids:
        retain_tags(s, ids, now)
        fts.delete_messages(s, ids)
        s.execute(delete(Message).where(Message.id.in_(ids)))
    return len(ids)
