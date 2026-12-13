"""Activity log format (pure): one plain-text file per ISO week, one action per line.

    mailhub activity log: week 50 of 2026 (Monday 7 December to Sunday 13 December 2026)
    Times are local time on this computer (UTC+01:00). Message text, passwords and tokens are
    never written here: only subjects and addresses.

    ── Saturday 13 December 2026 ──
    2026-12-13 Sat 10:42  [Concordia]       Read           "Grant report due" from Alice <a@x.org>
    2026-12-13 Sat 10:44  [All accounts]    Searched       "grant" → 3 results

Lines are aligned: time, account in brackets, action label, details. Times are local.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

# action key -> label written in the file
LABELS: dict[str, str] = {
    "read": "Read",
    "mark_read": "Marked read",
    "mark_unread": "Marked unread",
    "flag": "Flagged",
    "unflag": "Unflagged",
    "search": "Searched",
    "compose": "New message",
    "reply": "Reply",
    "reply_all": "Reply all",
    "forward": "Forward",
    "send": "Sending",
    "sent": "Sent",
    "undo_send": "Undo send",
    "send_held": "Send held",
    "send_failed": "Send failed",
    "send_refused": "Send refused",
    "tag": "Tagged",
    "untag": "Untagged",
    "archive": "Archived",
    "delete": "Deleted",
    "undo_delete": "Undo delete",
    "move": "Moved",
    "account_added": "Added",
    "account_removed": "Removed",
    "account_paused": "Paused",
    "account_resumed": "Resumed",
    "setting": "Setting",
}
LABEL_WIDTH = max(len(v) for v in LABELS.values())
ACCOUNT_WIDTH = 18  # "[name]" padded; longer names are shortened
MAX_DETAIL = 300
APP = "mailhub"
_CONTROL = re.compile("[\\x00-\\x1f\\x7f\\u2028\\u2029]+")
_WEEK_FILE = re.compile(r"^(\d{4})-W(\d{2})\.log$")


def clean(text: str, limit: int = MAX_DETAIL) -> str:
    """One line, no control characters, at most ``limit`` characters."""
    out = _CONTROL.sub(" ", text or "").strip()
    return out if len(out) <= limit else out[: limit - 1] + "…"


def quoted(subject: str) -> str:
    s = clean(subject, 120)
    return f'"{s}"' if s else "(no subject)"


def describe_message(subject: str, from_addr: str = "") -> str:
    sender = clean(from_addr, 120)
    return quoted(subject) + (f" from {sender}" if sender else "")


def account_tag(name: str) -> str:
    n = clean(name, 60) or APP
    if len(n) > ACCOUNT_WIDTH - 2:
        n = n[: ACCOUNT_WIDTH - 3] + "…"
    return f"[{n}]".ljust(ACCOUNT_WIDTH)


def format_line(when: datetime, account: str, action: str, detail: str = "") -> str:
    """One aligned line (no newline). ``when`` is already in local time."""
    label = LABELS.get(action, clean(action, LABEL_WIDTH))
    stamp = when.strftime("%Y-%m-%d %a %H:%M")
    text = clean(detail)
    return f"{stamp}  {account_tag(account)}  {label.ljust(LABEL_WIDTH)}  {text}".rstrip()


def day_header(day: date) -> str:
    return f"── {day.strftime('%A')} {day.day} {day.strftime('%B %Y')} ──"


@dataclass(frozen=True)
class WeekId:
    year: int
    week: int

    @classmethod
    def of(cls, day: date) -> WeekId:
        iso = day.isocalendar()
        return cls(iso.year, iso.week)

    @classmethod
    def parse(cls, name: str) -> WeekId | None:
        """From ``2026-W50`` or ``2026-W50.log``; None if it is not a week name."""
        m = _WEEK_FILE.match(name if name.endswith(".log") else name + ".log")
        if not m:
            return None
        year, week = int(m.group(1)), int(m.group(2))
        try:
            date.fromisocalendar(year, week, 1)
        except ValueError:
            return None
        return cls(year, week)

    @property
    def name(self) -> str:
        return f"{self.year}-W{self.week:02d}"

    @property
    def filename(self) -> str:
        return f"{self.name}.log"

    @property
    def monday(self) -> date:
        return date.fromisocalendar(self.year, self.week, 1)

    @property
    def sunday(self) -> date:
        return self.monday + timedelta(days=6)

    def label(self) -> str:
        a, b = self.monday, self.sunday
        return f"week {self.week} of {self.year}: {a.day} {a:%B} to {b.day} {b:%B %Y}"


def _long(d: date) -> str:
    return f"{d:%A} {d.day} {d:%B %Y}"


def file_header(week: WeekId, utc_offset: str) -> str:
    return (
        f"mailhub activity log: week {week.week} of {week.year} "
        f"({_long(week.monday)} to {_long(week.sunday)})\n"
        f"Times are local time on this computer (UTC{utc_offset}). Message text, passwords "
        "and tokens are never written here: only subjects and addresses.\n"
    )


def utc_offset(when: datetime) -> str:
    off = when.utcoffset() or timedelta(0)
    total = int(off.total_seconds() // 60)
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 60:02d}:{total % 60:02d}"


def line_day(line: str) -> date | None:
    """The date at the start of an event line, if it is one."""
    try:
        return date.fromisoformat(line[:10])
    except ValueError:
        return None


def weeks_to_delete(
    existing: list[WeekId], current: WeekId, keep_weeks: int | None
) -> list[WeekId]:
    """Files older than the newest ``keep_weeks`` weeks (counting the current one)."""
    if keep_weeks is None:
        return []
    oldest_kept = current.monday - timedelta(weeks=max(1, keep_weeks) - 1)
    return [w for w in existing if w.monday < oldest_kept]


def describe_search(text: str, filters: list[str], results: int, more: bool = False) -> str:
    parts = [f'"{clean(text, 120)}"' if text.strip() else "(no words)"]
    if filters:
        parts.append("filters: " + clean(", ".join(filters), 160))
    noun = "result" if results == 1 and not more else "results"
    return "  ".join(parts) + f"  → {results}{'+' if more else ''} {noun}"
