"""Inbox tabs as SQL: the clause that keeps the messages of the chosen tabs, and the tabs'
unread counts. The rules are in ``domain/mail_kinds.py``; the message list (``MailService``)
and search (``SearchService``) both use ``tabs_clause``, inside their ``AccountScope``.

``KindsBackfill`` classifies mail stored before the tabs existed, from its headers.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, case, false, func, literal, or_, select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.domain.errors import MailhubError, NotFound
from mailhub.domain.mail_kinds import InboxTab, is_answer
from mailhub.domain.mime import parse_message
from mailhub.domain.web_mail import SELF_NAMES_KEY
from mailhub.events import Event, EventBus
from mailhub.storage.models import Account, AccountKind, Folder, Message

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Me:
    """The user's own addresses (every account's), and per web account the names Outlook
    shows for it."""

    addresses: tuple[str, ...]
    names: tuple[tuple[int, str], ...] = ()


def who_am_i(s: Session) -> Me:
    addresses: list[str] = []
    names: list[tuple[int, str]] = []
    for a in s.scalars(select(Account).order_by(Account.id)).all():
        email = (a.email or "").strip().lower()
        if email and email not in addresses:
            addresses.append(email)
        if a.kind is AccountKind.WEB:
            for n in (a.config or {}).get(SELF_NAMES_KEY, []):
                if isinstance(n, str) and n.strip():
                    names.append((a.id, n.strip().lower()))
    return Me(tuple(addresses), tuple(names))


def to_me_clause(me: Me) -> Any:
    """One of the user's addresses (``<addr>`` or a bare entry) or, on a web account's copies,
    one of its names (a bare entry) in the To line. ``instr``, not LIKE: addresses often hold
    ``_``, which LIKE reads as a wildcard. Same test as ``domain.mail_kinds.is_to_me``."""
    norm = literal(", ") + func.lower(Message.to_addrs) + literal(",")
    conds: list[Any] = []
    for addr in me.addresses:
        conds.append(func.instr(norm, f"<{addr}>") > 0)
        conds.append(func.instr(norm, f", {addr},") > 0)
    for account_id, name in me.names:
        conds.append(and_(Message.account_id == account_id, func.instr(norm, f", {name},") > 0))
    return or_(*conds) if conds else false()


def tab_clause(tab: InboxTab, me: Me) -> Any:
    if tab is InboxTab.TO_ME:
        return to_me_clause(me)
    if tab is InboxTab.ADS:
        return Message.is_ad.is_(True)
    return Message.is_meeting.is_(True)


def tabs_clause(s: Session, tabs: Iterable[InboxTab]) -> Any | None:
    """Messages in ANY of ``tabs``; None (no filter) when no tab is chosen."""
    chosen = [t for t in InboxTab if t in set(tabs)]
    if not chosen:
        return None
    me = who_am_i(s) if InboxTab.TO_ME in chosen else Me(())
    return or_(*(tab_clause(t, me) for t in chosen))


def unread_counts(s: Session, base: Any) -> dict[InboxTab, int]:
    """Unread messages of each tab within ``base`` (a select of message ids already limited to
    the scope, folder and filters being shown), in one query."""
    me = who_am_i(s)
    tabs = list(InboxTab)
    sums = [func.coalesce(func.sum(case((tab_clause(t, me), 1), else_=0)), 0) for t in tabs]
    ids = base.subquery()
    row = s.execute(
        select(*sums).where(Message.id.in_(select(ids.c.id)), Message.is_read.is_(False))
    ).one()
    return {t: int(n) for t, n in zip(tabs, row, strict=True)}


# -- backfill: rows stored before the tabs existed ------------------------------------------

# (account_id, remote folder, remote ids) -> [(remote id, header bytes)] of those still there
FetchHeaders = Callable[[int, str, list[str]], Awaitable[list[tuple[str, bytes]]]]


class KindsBackfill:
    """Classifies the rows stored before the inbox tabs existed (``kinds_checked`` False): it
    reads their headers again from the server, newest first, ``batch`` at a time, and sets
    their Ads and Meetings flags. Runs after an account's sync pass (bus event ``sync.status``
    idle), one account at a time, until nothing is left. A row the server no longer returns is
    marked checked as it is, so it is never asked for again. Started by the app's lifespan
    only when sync runs."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        fetch: FetchHeaders,
        bus: EventBus,
        *,
        batch: int = 100,
        per_run: int = 2000,
    ) -> None:
        self._sessions = sessions
        self._fetch = fetch
        self._bus = bus
        self._batch = batch
        self._per_run = per_run
        self._queue: list[int] = []
        self._done: set[int] = set()
        self._task: asyncio.Task[None] | None = None

    def on_event(self, event: Event) -> None:
        if event.kind != "sync.status" or event.data.get("state") != "idle":
            return
        account_id = event.data.get("account_id")
        if not isinstance(account_id, int) or account_id in self._done:
            return
        if account_id in self._queue:
            return
        self._queue.append(account_id)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # published outside the event loop: the next event starts the run
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._run())

    async def _run(self) -> None:
        while self._queue:
            account_id = self._queue.pop(0)
            try:
                n, finished = await self.run_account(account_id)
                if finished:
                    self._done.add(account_id)
                if n:
                    log.info("inbox tabs: classified %s older messages (account %s)", n, account_id)
            except Exception:  # never let a background run take the app down
                log.exception("inbox tabs backfill failed for account %s", account_id)

    def _todo(self, account_id: int) -> list[tuple[int, str, str]]:
        with self._sessions() as s:
            rows = s.execute(
                select(Message.id, Folder.remote_id, Message.remote_id)
                .join(Folder, Folder.id == Message.folder_id)
                .where(
                    Message.account_id == account_id,
                    Message.kinds_checked.is_(False),
                    Folder.gone.is_(False),
                )
                .order_by(Message.date.desc(), Message.id.desc())
                .limit(self._batch)
            ).all()
        return [(r[0], r[1], r[2]) for r in rows]

    async def run_account(self, account_id: int) -> tuple[int, bool]:
        """Classify up to ``per_run`` rows of one account. Returns how many rows changed tab,
        and whether none is left. An account that is offline or signed out stops the run (the
        next sync pass tries again)."""
        changed: list[int] = []
        seen = 0
        while seen < self._per_run:
            todo = self._todo(account_id)
            if not todo:
                self._publish(account_id, changed)
                return len(changed), True
            by_folder: dict[str, list[tuple[int, str]]] = {}
            for message_id, folder, remote_id in todo:
                by_folder.setdefault(folder, []).append((message_id, remote_id))
            for folder, items in by_folder.items():
                try:
                    found = dict(await self._fetch(account_id, folder, [r for _, r in items]))
                except NotFound:
                    found = {}  # the folder is gone: the next sync removes its rows
                except MailhubError as exc:
                    log.info("inbox tabs: account %s skipped for now: %s", account_id, exc)
                    self._publish(account_id, changed)
                    return len(changed), False
                changed.extend(self._store(items, found))
            seen += len(todo)
        self._publish(account_id, changed)
        return len(changed), False

    def _store(self, items: list[tuple[int, str]], found: dict[str, bytes]) -> list[int]:
        changed: list[int] = []
        with self._sessions() as s, s.begin():
            for message_id, remote_id in items:
                m = s.get(Message, message_id)
                if m is None or m.kinds_checked:
                    continue
                raw = found.get(remote_id)
                if raw:
                    parsed = parse_message(raw, headers_only=True)
                    # A calendar part seen in a cached body (migration) stays a meeting.
                    meeting = parsed.is_meeting or (m.is_meeting and not is_answer(m.subject))
                    if (m.is_ad, m.is_meeting) != (parsed.is_ad, meeting):
                        changed.append(m.id)
                    m.is_ad, m.is_meeting = parsed.is_ad, meeting
                m.kinds_checked = True
        return changed

    def _publish(self, account_id: int, changed: list[int]) -> None:
        if changed:  # with message ids: a change of rows, not a sync pass
            self._bus.publish("mail.changed", account_id=account_id, message_ids=changed)

    async def stop(self) -> None:
        self._queue.clear()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
