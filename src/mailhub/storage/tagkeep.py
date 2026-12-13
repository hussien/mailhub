"""Keep tags when a message row is removed and the same message comes back (TAG-4).

Sync keeps the local row (and so its tags) when only the server id changes (UIDVALIDITY,
``sync/apply.py`` "rematched"). Some paths still delete rows and insert new ones later: a folder
that vanished and was recreated on the server, a message another client moved to a folder
synced after the old one, or a message deleted here and then seen again. Before such a delete
``retain_tags`` moves the row's tags to another live copy of the same message (same account and
Message-ID) or, if there is none, parks them in ``tag_retained``. ``restore_tags`` puts parked
tags back on newly inserted rows. A tag never lands twice on a row (the primary key forbids it),
and parked tags go to the first copy that appears, so they are not duplicated across copies.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta

from sqlalchemy import delete, select, tuple_
from sqlalchemy.orm import Session

from mailhub.storage.models import Message, MessageTag, TagRetained

# Parked tags of mail that never comes back are dropped after this long.
RETAIN_FOR = timedelta(days=90)
_CHUNK = 400


def _chunks[T](items: Sequence[T]) -> Iterable[Sequence[T]]:
    for i in range(0, len(items), _CHUNK):
        yield items[i : i + _CHUNK]


def retain_tags(s: Session, message_ids: Iterable[int], now: datetime) -> int:
    """Call before deleting these rows. Returns how many (message, tag) pairs were kept."""
    ids = sorted(set(message_ids))
    s.execute(delete(TagRetained).where(TagRetained.created_at < now - RETAIN_FOR))
    if not ids:
        return 0
    # (account, Message-ID) -> tag ids on the doomed rows
    tagged: dict[tuple[int, str], set[int]] = defaultdict(set)
    for chunk in _chunks(ids):
        for account_id, msgid, tag_id in s.execute(
            select(Message.account_id, Message.message_id_header, MessageTag.tag_id)
            .join(MessageTag, MessageTag.message_id == Message.id)
            .where(Message.id.in_(chunk))
        ).all():
            if msgid:
                tagged[(account_id, msgid)].add(tag_id)
    if not tagged:
        return 0
    doomed = set(ids)
    kept = 0
    for (account_id, msgid), tag_ids in tagged.items():
        copies = s.scalars(
            select(Message.id)
            .where(Message.account_id == account_id, Message.message_id_header == msgid)
            .order_by(Message.id)
        ).all()
        survivor = next((i for i in copies if i not in doomed), None)
        if survivor is not None:
            have = set(
                s.scalars(select(MessageTag.tag_id).where(MessageTag.message_id == survivor)).all()
            )
            for tag_id in sorted(tag_ids - have):
                s.add(MessageTag(message_id=survivor, tag_id=tag_id, created_at=now))
        else:
            have = set(
                s.scalars(
                    select(TagRetained.tag_id).where(
                        TagRetained.account_id == account_id,
                        TagRetained.message_id_header == msgid,
                    )
                ).all()
            )
            for tag_id in sorted(tag_ids - have):
                s.add(
                    TagRetained(
                        account_id=account_id,
                        message_id_header=msgid,
                        tag_id=tag_id,
                        created_at=now,
                    )
                )
        kept += len(tag_ids)
    s.flush()
    return kept


def restore_tags(s: Session, rows: Sequence[Message], now: datetime) -> int:
    """Call after inserting (and flushing) new rows. Returns how many tags were put back."""
    wanted = [(m.account_id, m.message_id_header) for m in rows if m.message_id_header]
    if not wanted:
        return 0
    first: dict[tuple[int, str], int] = {}
    for m in sorted(rows, key=lambda r: r.id):
        first.setdefault((m.account_id, m.message_id_header), m.id)
    parked: dict[tuple[int, str], set[int]] = defaultdict(set)
    for chunk in _chunks(sorted(set(wanted))):
        for r in s.execute(
            select(TagRetained.account_id, TagRetained.message_id_header, TagRetained.tag_id).where(
                tuple_(TagRetained.account_id, TagRetained.message_id_header).in_(list(chunk))
            )
        ).all():
            parked[(r[0], r[1])].add(r[2])
    restored = 0
    for key, tag_ids in parked.items():
        target = first[key]
        have = set(
            s.scalars(select(MessageTag.tag_id).where(MessageTag.message_id == target)).all()
        )
        for tag_id in sorted(tag_ids - have):
            s.add(MessageTag(message_id=target, tag_id=tag_id, created_at=now))
            restored += 1
        s.execute(
            delete(TagRetained).where(
                TagRetained.account_id == key[0], TagRetained.message_id_header == key[1]
            )
        )
    s.flush()
    return restored
