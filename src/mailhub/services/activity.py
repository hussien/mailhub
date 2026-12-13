"""ActivityLog: an easy-to-read record of what the user did, one plain-text file per ISO week
(``<data_dir>/activity/2026-W50.log``). The line format lives in ``domain/activity.py``.

Services call it explicitly (``record``, ``messages``, ``search``); outcomes that happen in the
background (a send went out, failed, was held or refused) arrive as ``EventBus`` events. Only
subjects and addresses are written: never message text, passwords or tokens.

Appends are serialized by a lock and each event is one ``write`` on a file opened in append
mode, so lines from several threads never interleave. A new week starts a new file; with
"keep N weeks" set, older files are deleted when a new week starts or the setting changes.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.activity import (
    APP,
    WeekId,
    day_header,
    describe_message,
    file_header,
    format_line,
    line_day,
    utc_offset,
    weeks_to_delete,
)
from mailhub.domain.errors import NotFound, ValidationError
from mailhub.events import Event, EventBus
from mailhub.storage.models import Account, Message
from mailhub.storage.repos import SettingsRepo
from mailhub.storage.send_audit import account_label

log = logging.getLogger(__name__)
ALL_ACCOUNTS = "All accounts"
MAX_KEEP_WEEKS = 520
# EventBus kinds written to the log (published by the outbox).
_SEND_EVENTS = {
    "send.sent": "sent",
    "send.failed": "send_failed",
    "send.held": "send_held",
    "send.alert": "send_refused",
}


@dataclass(frozen=True)
class WeekFile:
    week: WeekId
    path: Path
    size: int

    @property
    def name(self) -> str:
        return self.week.name

    @property
    def label(self) -> str:
        return self.week.label()


def recipients_text(to: Sequence[str], cc: Sequence[str] = (), bcc: Sequence[str] = ()) -> str:
    parts = []
    for name, items in (("to", to), ("cc", cc), ("bcc", bcc)):
        if items:
            parts.append(f"{name} {', '.join(items)}")
    return "; ".join(parts)


class ActivityLog:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        clock: Clock,
        directory: Path,
        *,
        tz: tzinfo | None = None,
        bus: EventBus | None = None,
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self.directory = directory
        self._tz = tz  # None: this computer's local time zone
        self._lock = threading.Lock()
        self._last_day: dict[Path, date | None] = {}
        self._settings: tuple[bool, int | None] | None = None
        self._pruned_for: WeekId | None = None
        if bus is not None:
            bus.subscribe(self._on_event)

    # -- settings ------------------------------------------------------------------------------

    def settings(self) -> tuple[bool, int | None]:
        if self._settings is None:
            with self._sessions() as s:
                self._settings = SettingsRepo(s).activity_settings()
        return self._settings

    @property
    def enabled(self) -> bool:
        return self.settings()[0]

    def configure(self, enabled: bool, keep_weeks: int | None) -> None:
        if keep_weeks is not None and not 1 <= keep_weeks <= MAX_KEEP_WEEKS:
            raise ValidationError(f"keep between 1 and {MAX_KEEP_WEEKS} weeks, or all")
        before = self.settings()
        with self._sessions() as s, s.begin():
            SettingsRepo(s).put_activity_settings(enabled, keep_weeks)
        if before[0] and not enabled:
            self.record("setting", "Activity log turned off")
        self._settings = (enabled, keep_weeks)
        if enabled and not before[0]:
            self.record("setting", "Activity log turned on")
        self.prune()

    # -- writing -------------------------------------------------------------------------------

    def _local(self, when: datetime) -> datetime:
        return when.astimezone(self._tz) if self._tz is not None else when.astimezone()

    def record(self, action: str, detail: str = "", *, account: str | None = None) -> None:
        """Write one event. Never raises: a full disk must not break reading mail."""
        if not self.enabled:
            return
        try:
            self._write([(action, detail, account or APP)])
        except OSError as exc:
            log.warning("activity log not written: %s", exc)

    def record_many(self, items: Iterable[tuple[str, str, str]]) -> None:
        """Several (action, detail, account) events written together."""
        batch = list(items)
        if not batch or not self.enabled:
            return
        try:
            self._write(batch)
        except OSError as exc:
            log.warning("activity log not written: %s", exc)

    def _write(self, batch: list[tuple[str, str, str]]) -> None:
        now = self._local(self._clock.now())
        week = WeekId.of(now.date())
        path = self.directory / week.filename
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            out: list[str] = []
            new_file = not path.exists()
            if new_file:
                out.append(file_header(week, utc_offset(now)))
                self._last_day[path] = None
            elif path not in self._last_day:
                self._last_day[path] = self._last_day_in(path)
            if self._last_day.get(path) != now.date():
                out.append("\n" + day_header(now.date()) + "\n")
                self._last_day[path] = now.date()
            for action, detail, account in batch:
                out.append(format_line(now, account, action, detail) + "\n")
            with path.open("a", encoding="utf-8", newline="\n") as f:
                f.write("".join(out))
                f.flush()
            if new_file and os.name == "posix":
                with contextlib.suppress(OSError):
                    path.chmod(0o600)
        if new_file and self._pruned_for != week:
            self._pruned_for = week
            self.prune()

    @staticmethod
    def _last_day_in(path: Path) -> date | None:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8192))
            tail = f.read().decode("utf-8", "replace")
        for line in reversed(tail.splitlines()):
            d = line_day(line)
            if d is not None:
                return d
        return None

    # -- helpers for services ------------------------------------------------------------------

    def account_name(self, account_id: int | None) -> str:
        if account_id is None:
            return APP
        with self._sessions() as s:
            return account_label(s.get(Account, account_id))

    def describe(
        self, action: str, message_ids: Sequence[int], extra: str = ""
    ) -> list[tuple[int, str, str, str]]:
        """(account id, action, detail, account name) per account: the message (subject and
        sender) when there is one, else a count. ``extra`` is appended (a tag, a folder).
        Call it before a change that removes the rows (delete for good)."""
        if not message_ids or not self.enabled:
            return []
        with self._sessions() as s:
            rows = s.execute(
                select(Message.account_id, Message.subject, Message.from_addr).where(
                    Message.id.in_(list(message_ids))
                )
            ).all()
            by_account: dict[int, list[tuple[str, str]]] = defaultdict(list)
            for aid, subject, sender in rows:
                by_account[aid].append((subject, sender))
            names = {aid: account_label(s.get(Account, aid)) for aid in by_account}
        out = []
        for aid in sorted(by_account):
            msgs = by_account[aid]
            text = describe_message(*msgs[0]) if len(msgs) == 1 else f"{len(msgs)} messages"
            out.append((aid, action, f"{text}{'  ' + extra if extra else ''}", names[aid]))
        return out

    def messages(self, action: str, message_ids: Sequence[int], extra: str = "") -> None:
        self.record_many((a, d, n) for _, a, d, n in self.describe(action, message_ids, extra))

    def scope_name(self, account_ids: Iterable[int] | None) -> str:
        if account_ids is None:
            return ALL_ACCOUNTS
        ids = sorted(set(account_ids))
        if len(ids) == 1:
            return self.account_name(ids[0])
        return f"{len(ids)} accounts"

    def _on_event(self, event: Event) -> None:
        action = _SEND_EVENTS.get(event.kind)
        if action is None or not self.enabled:
            return
        d = event.data
        detail = describe_message(str(d.get("subject", "")))
        rcpts = recipients_text(d.get("to", []), d.get("cc", []), d.get("bcc", []))
        if rcpts:
            detail += f"  {rcpts}"
        note = d.get("reason") or d.get("note")
        if action != "sent" and note:
            detail += f"  ({note})"
        self.record(action, detail, account=str(d.get("account") or APP))

    # -- reading -------------------------------------------------------------------------------

    def weeks(self) -> list[WeekFile]:
        """Week files, newest first."""
        if not self.directory.is_dir():
            return []
        out = []
        for p in self.directory.iterdir():
            w = WeekId.parse(p.name)
            if w is not None and p.is_file():
                out.append(WeekFile(w, p, p.stat().st_size))
        return sorted(out, key=lambda f: (f.week.year, f.week.week), reverse=True)

    def read_week(self, name: str) -> str:
        w = WeekId.parse(name)
        if w is None:
            raise NotFound("no such week")
        path = self.directory / w.filename
        if not path.is_file():
            raise NotFound("no activity recorded that week")
        return path.read_text(encoding="utf-8", errors="replace")

    def current_week(self) -> WeekId:
        return WeekId.of(self._local(self._clock.now()).date())

    def prune(self) -> list[str]:
        """Delete week files beyond the "keep N weeks" setting. Returns their names."""
        keep = self.settings()[1]
        doomed = weeks_to_delete([f.week for f in self.weeks()], self.current_week(), keep)
        removed = []
        for w in doomed:
            with contextlib.suppress(OSError):
                (self.directory / w.filename).unlink()
                removed.append(w.name)
        return removed
