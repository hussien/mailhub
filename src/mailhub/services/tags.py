"""TagService (TAG-1..4): create, rename, recolour and delete tags; tag and untag messages.

Tags are local only: nothing goes to the server (IMAP keywords are out of scope), so there is no
outbox operation and no undo list. A tag sits on one message row: tagging a reply never tags
the rest of its conversation (TAG-2). Counts and lookups of message data take an
``AccountScope``; the tag list itself is global.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import TypeVar

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.errors import Conflict, NotFound, ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.domain.tags import (
    TagChip,
    TagSummary,
    default_color,
    name_key,
    normalize_color,
    normalize_name,
)
from mailhub.events import EventBus
from mailhub.services.activity import ActivityLog
from mailhub.services.mail_actions import AccountOutcome, BulkResult
from mailhub.storage.models import Folder, Message, MessageTag, Tag

MAX_TAG_BATCH = 5000
TAG_ACTIONS = frozenset({"tag", "untag"})
_CHUNK = 500


@dataclass
class TagChange:
    """What ``tag_messages``/``untag`` did. ``by_account`` lists the ids found, per account."""

    tag_id: int
    changed: list[int] = field(default_factory=list)
    missing: list[int] = field(default_factory=list)
    by_account: dict[int, list[int]] = field(default_factory=dict)


def _chunks(items: Sequence[int]) -> Iterable[Sequence[int]]:
    for i in range(0, len(items), _CHUNK):
        yield items[i : i + _CHUNK]


class TagOps:
    """Tag operations inside a caller's transaction. ``TagService`` wraps them."""

    def __init__(self, session: Session, clock: Clock) -> None:
        self.s = session
        self._clock = clock

    # -- tags -------------------------------------------------------------------------------

    def _tag(self, tag_id: int) -> Tag:
        tag = self.s.get(Tag, tag_id)
        if tag is None:
            raise NotFound("tag not found")
        return tag

    def _check_unique(self, key: str, except_id: int | None = None) -> None:
        q = select(Tag).where(Tag.name_key == key)
        other = self.s.scalar(q)
        if other is not None and other.id != except_id:
            raise Conflict(f"a tag named {other.name!r} already exists")

    def _summary(self, tag: Tag, count: int = 0) -> TagSummary:
        return TagSummary(tag.id, tag.name, tag.color, count)

    def get(self, tag_id: int, scope: AccountScope | None = None) -> TagSummary:
        tag = self._tag(tag_id)
        return self._summary(tag, self.usage(tag_id, scope))

    def create(self, name: str, color: str | None = None) -> TagSummary:
        clean = normalize_name(name)
        key = name_key(clean)
        self._check_unique(key)
        if color is None:
            chosen = default_color(self.s.scalars(select(Tag.color)).all())
        else:
            chosen = normalize_color(color)
        tag = Tag(name=clean, name_key=key, color=chosen, created_at=self._clock.now())
        self.s.add(tag)
        self.s.flush()
        return self._summary(tag)

    def find(self, name: str) -> TagSummary | None:
        """The tag whose name matches ignoring case and spacing, if any."""
        tag = self.s.scalar(select(Tag).where(Tag.name_key == name_key(name)))
        return None if tag is None else self._summary(tag)

    def create_or_get(self, name: str, color: str | None = None) -> TagSummary:
        """For "tag with a new name" controls: an existing tag of that name is reused."""
        return self.find(name) or self.create(name, color)

    def update(
        self, tag_id: int, *, name: str | None = None, color: str | None = None
    ) -> TagSummary:
        if name is None and color is None:
            raise ValidationError("nothing to change: send name and/or color")
        tag = self._tag(tag_id)
        if name is not None:
            clean = normalize_name(name)
            key = name_key(clean)
            self._check_unique(key, except_id=tag.id)
            tag.name, tag.name_key = clean, key
        if color is not None:
            tag.color = normalize_color(color)
        self.s.flush()
        return self.get(tag.id)

    def rename(self, tag_id: int, name: str) -> TagSummary:
        return self.update(tag_id, name=name)

    def recolor(self, tag_id: int, color: str) -> TagSummary:
        return self.update(tag_id, color=color)

    def usage(self, tag_id: int, scope: AccountScope | None = None) -> int:
        """How many messages carry the tag (all accounts unless a scope is given)."""
        sc = scope or AccountScope.all()
        q = (
            select(func.count())
            .select_from(MessageTag)
            .join(Message, Message.id == MessageTag.message_id)
            .join(Folder, Folder.id == Message.folder_id)
            .where(MessageTag.tag_id == tag_id, sc.apply(Message.account_id))
            .where(Folder.gone.is_(False))
        )
        return int(self.s.scalar(q) or 0)

    def delete(self, tag_id: int, *, confirm_usage: int | None = None) -> int:
        """Delete a tag and remove it from every message. Returns how many it was on.

        A tag still in use is only deleted when ``confirm_usage`` equals its current usage
        (what the user was warned about); otherwise ``Conflict`` names the count.
        """
        tag = self._tag(tag_id)
        n = self.usage(tag_id)
        if n and confirm_usage != n:
            raise Conflict(
                f"tag {tag.name!r} is used on {n} message{'s' if n != 1 else ''}; "
                f"confirm with confirm={n} to delete it"
            )
        self.s.execute(delete(MessageTag).where(MessageTag.tag_id == tag_id))
        self.s.delete(tag)  # tag_retained rows go with it (ON DELETE CASCADE)
        self.s.flush()
        return n

    def list_tags(self, scope: AccountScope | None = None) -> list[TagSummary]:
        """Every tag, by name, with how many messages in the scope carry it."""
        sc = scope or AccountScope.all()
        counts = dict(
            self.s.execute(
                select(MessageTag.tag_id, func.count())
                .join(Message, Message.id == MessageTag.message_id)
                .join(Folder, Folder.id == Message.folder_id)
                .where(sc.apply(Message.account_id), Folder.gone.is_(False))
                .group_by(MessageTag.tag_id)
            ).all()
        )
        tags = self.s.scalars(select(Tag).order_by(Tag.name_key, Tag.id)).all()
        return [self._summary(t, int(counts.get(t.id, 0))) for t in tags]

    # -- messages ---------------------------------------------------------------------------

    def _found(
        self, message_ids: Sequence[int], scope: AccountScope
    ) -> tuple[list[int], dict[int, list[int]]]:
        ids = list(dict.fromkeys(message_ids))
        if not ids:
            raise ValidationError("select at least one message")
        if len(ids) > MAX_TAG_BATCH:
            raise ValidationError(f"at most {MAX_TAG_BATCH} messages at once")
        by_account: dict[int, list[int]] = defaultdict(list)
        for chunk in _chunks(ids):
            for mid, account_id in self.s.execute(
                select(Message.id, Message.account_id).where(
                    Message.id.in_(chunk), scope.apply(Message.account_id)
                )
            ).all():
                by_account[account_id].append(mid)
        for v in by_account.values():
            v.sort()
        return ids, dict(sorted(by_account.items()))

    def _existing(self, ids: Sequence[int], tag_id: int) -> set[int]:
        have: set[int] = set()
        for chunk in _chunks(ids):
            have.update(
                self.s.scalars(
                    select(MessageTag.message_id).where(
                        MessageTag.tag_id == tag_id, MessageTag.message_id.in_(chunk)
                    )
                ).all()
            )
        return have

    def tag_messages(
        self,
        message_ids: Sequence[int],
        tag_id: int,
        scope: AccountScope | None = None,
        *,
        strict: bool = False,
    ) -> TagChange:
        """Put the tag on exactly these message rows. Already tagged rows are left alone.
        ``strict``: every id must exist in the scope, else ``NotFound`` and nothing changes."""
        self._tag(tag_id)
        ids, by_account = self._found(message_ids, scope or AccountScope.all())
        if strict and sum(len(v) for v in by_account.values()) != len(ids):
            raise NotFound("message not found")
        found = sorted(i for v in by_account.values() for i in v)
        have = self._existing(found, tag_id)
        now = self._clock.now()
        change = TagChange(tag_id, by_account=by_account)
        change.missing = [i for i in ids if i not in set(found)]
        for mid in found:
            if mid not in have:
                self.s.add(MessageTag(message_id=mid, tag_id=tag_id, created_at=now))
                change.changed.append(mid)
        self.s.flush()
        return change

    def untag(
        self,
        message_ids: Sequence[int],
        tag_id: int,
        scope: AccountScope | None = None,
        *,
        strict: bool = False,
    ) -> TagChange:
        self._tag(tag_id)
        ids, by_account = self._found(message_ids, scope or AccountScope.all())
        if strict and sum(len(v) for v in by_account.values()) != len(ids):
            raise NotFound("message not found")
        found = sorted(i for v in by_account.values() for i in v)
        have = self._existing(found, tag_id)
        change = TagChange(tag_id, by_account=by_account)
        change.missing = [i for i in ids if i not in set(found)]
        change.changed = sorted(have)
        for chunk in _chunks(change.changed):
            self.s.execute(
                delete(MessageTag).where(
                    MessageTag.tag_id == tag_id, MessageTag.message_id.in_(chunk)
                )
            )
        self.s.flush()
        return change

    def bulk(self, message_ids: Sequence[int], action: str, tag_id: int | None) -> BulkResult:
        """``tag``/``untag`` for the bulk endpoints, in the shape of ``MailActions.bulk``.

        Local only: no outbox operations, so ``op_ids`` stay empty.
        """
        if action not in TAG_ACTIONS:
            raise ValidationError(f"unknown action {action!r}")
        if tag_id is None:
            raise ValidationError("choose a tag")
        fn = self.tag_messages if action == "tag" else self.untag
        change = fn(message_ids, tag_id)
        return BulkResult(
            action,
            accounts=[AccountOutcome(a, ids) for a, ids in change.by_account.items()],
            missing=change.missing,
        )

    def tags_for(self, message_ids: Iterable[int]) -> dict[int, list[TagChip]]:
        return tags_for(self.s, message_ids)


T = TypeVar("T")


class TagService:
    """Each call is one transaction. Changes publish ``tags.changed`` after the commit, so
    a page that reloads on it sees the new state."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        clock: Clock,
        bus: EventBus | None = None,
        activity: ActivityLog | None = None,
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._bus = bus
        self._activity = activity

    def _log_tag(self, action: str, tag_id: int, ids: Sequence[int]) -> None:
        if self._activity is None or not ids:
            return
        with self._sessions() as s:
            tag = s.get(Tag, tag_id)
            name = tag.name if tag is not None else str(tag_id)
        self._activity.messages(action, ids, f"tag “{name}”")

    def _read(self, fn: Callable[[TagOps], T]) -> T:
        with self._sessions() as s:
            return fn(TagOps(s, self._clock))

    def _write(self, fn: Callable[[TagOps], T]) -> T:
        with self._sessions() as s, s.begin():
            out = fn(TagOps(s, self._clock))
        if self._bus is not None:
            self._bus.publish("tags.changed")
        return out

    def get(self, tag_id: int, scope: AccountScope | None = None) -> TagSummary:
        return self._read(lambda o: o.get(tag_id, scope))

    def usage(self, tag_id: int, scope: AccountScope | None = None) -> int:
        return self._read(lambda o: o.usage(tag_id, scope))

    def list_tags(self, scope: AccountScope | None = None) -> list[TagSummary]:
        return self._read(lambda o: o.list_tags(scope))

    def tags_for(self, message_ids: Iterable[int]) -> dict[int, list[TagChip]]:
        ids = list(message_ids)
        return self._read(lambda o: o.tags_for(ids))

    def create(self, name: str, color: str | None = None) -> TagSummary:
        return self._write(lambda o: o.create(name, color))

    def find(self, name: str) -> TagSummary | None:
        return self._read(lambda o: o.find(name))

    def create_or_get(self, name: str, color: str | None = None) -> TagSummary:
        return self._write(lambda o: o.create_or_get(name, color))

    def update(
        self, tag_id: int, *, name: str | None = None, color: str | None = None
    ) -> TagSummary:
        return self._write(lambda o: o.update(tag_id, name=name, color=color))

    def rename(self, tag_id: int, name: str) -> TagSummary:
        return self.update(tag_id, name=name)

    def recolor(self, tag_id: int, color: str) -> TagSummary:
        return self.update(tag_id, color=color)

    def delete(self, tag_id: int, *, confirm_usage: int | None = None) -> int:
        return self._write(lambda o: o.delete(tag_id, confirm_usage=confirm_usage))

    def tag_messages(
        self,
        message_ids: Sequence[int],
        tag_id: int,
        scope: AccountScope | None = None,
        *,
        strict: bool = False,
    ) -> TagChange:
        change = self._write(lambda o: o.tag_messages(message_ids, tag_id, scope, strict=strict))
        self._log_tag("tag", tag_id, change.changed)
        return change

    def untag(
        self,
        message_ids: Sequence[int],
        tag_id: int,
        scope: AccountScope | None = None,
        *,
        strict: bool = False,
    ) -> TagChange:
        change = self._write(lambda o: o.untag(message_ids, tag_id, scope, strict=strict))
        self._log_tag("untag", tag_id, change.changed)
        return change

    def bulk(self, message_ids: Sequence[int], action: str, tag_id: int | None) -> BulkResult:
        result = self._write(lambda o: o.bulk(message_ids, action, tag_id))
        if tag_id is not None:
            self._log_tag(action, tag_id, result.applied)
        return result


def tags_for(s: Session, message_ids: Iterable[int]) -> dict[int, list[TagChip]]:
    """Tags of many messages in one query per 500 ids (no N+1), each list by name."""
    ids = sorted(set(message_ids))
    out: dict[int, list[TagChip]] = {i: [] for i in ids}
    for chunk in _chunks(ids):
        rows = s.execute(
            select(MessageTag.message_id, Tag.id, Tag.name, Tag.color)
            .join(Tag, Tag.id == MessageTag.tag_id)
            .where(MessageTag.message_id.in_(chunk))
            .order_by(Tag.name_key, Tag.id)
        ).all()
        for mid, tid, name, color in rows:
            out[mid].append(TagChip(tid, name, color))
    return out
