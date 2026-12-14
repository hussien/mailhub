"""The rules of the web mail collector that need no browser (unit-tested on their own).

The collector page hands over what the Outlook page itself loaded, already reduced to message
fields by ``collector_hook.js``. Here those records are checked against the batch format of
:mod:`mailhub.domain.web_mail`, grouped into batches, and matched to the messages the server
still needs. Nothing here talks to the network or to Qt.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import Any, TypeGuard
from urllib.parse import urlsplit

from mailhub.domain.errors import ValidationError
from mailhub.domain.web_accounts import OUTLOOK_HOSTS
from mailhub.domain.web_mail import CONV_PREFIX, MAX_BATCH, MAX_ID, parse_message

FOLDER = "inbox"
MAX_PAYLOAD = 50_000_000  # characters of one capture from the page
MAX_RECORDS = 5000  # records of one capture
MAX_FOLDER_IDS = 500
MAX_NEED = 20
MAX_LABEL = 2000

STATUS_SIGN_IN = "Sign in to Outlook in mailhub's window to collect its mail"
STATUS_EMPTY = "No messages found on the Outlook page"
STATUS_FALLBACK = "Outlook's page changed; reading the page as a fallback"
STATUS_LOAD = "Could not open Outlook on the web"

# The only fields of a record that are ever posted (the batch format's message fields).
MESSAGE_FIELDS = (
    "remote_id",
    "conversation_id",
    "open_id",
    "internet_message_id",
    "subject",
    "from",
    "to",
    "cc",
    "date",
    "preview",
    "is_read",
    "is_flagged",
    "has_attachments",
    "body",
    "attachments",
)


@dataclass(frozen=True)
class Record:
    """One message (or ``conv:`` conversation row) as the page reported it."""

    message: dict[str, Any]  # only MESSAGE_FIELDS: what is posted
    date: datetime
    folder_item_ids: tuple[str, ...] = ()  # a conversation's items in this folder (kept here)

    @property
    def remote_id(self) -> str:
        return str(self.message["remote_id"])

    @property
    def sender_email(self) -> str:
        sender = self.message.get("from")
        return str(sender.get("email") or "").lower() if isinstance(sender, dict) else ""

    @property
    def has_body(self) -> bool:
        body = self.message.get("body")
        return isinstance(body, dict) and isinstance(body.get("content"), str)


@dataclass(frozen=True)
class Capture:
    kind: str  # "list" (folder listing), "items" (an opened message) or "events" (calendar)
    offset: int | None  # the listing's paging offset; None when unknown
    records: tuple[Record, ...]
    events: tuple[dict[str, Any], ...] = ()  # "events": calendar events, as posted


@dataclass(frozen=True)
class NeedItem:
    remote_id: str
    open_id: str


@dataclass(frozen=True)
class Target:
    id: int
    base: str
    interval: float


def _is_id(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and 0 < len(value) <= MAX_ID and value.isprintable()


def clean_record(raw: Any) -> Record | None:
    """The record reduced to the batch format's fields, or None when it would not validate."""
    if not isinstance(raw, dict):
        return None
    message = {k: raw[k] for k in MESSAGE_FIELDS if k in raw and raw[k] is not None}
    try:
        parsed = parse_message(message)
    except ValidationError:
        return None
    if parsed.attachments is None:
        message.pop("attachments", None)
    else:  # only the well-formed entries are posted
        message["attachments"] = [
            {
                "name": a.name,
                "size": a.size,
                "content_type": a.content_type,
                "inline": a.inline,
                "content_id": a.content_id,
                "ref": a.ref,
            }
            for a in parsed.attachments
        ]
    folder_ids = raw.get("folder_item_ids")
    ids: tuple[str, ...] = ()
    if isinstance(folder_ids, list):
        ids = tuple(i for i in folder_ids[:MAX_FOLDER_IDS] if _is_id(i))
    return Record(message, parsed.date, ids)


def parse_capture(payload: Any) -> Capture | None:
    """A capture string from the collector page, or None when it is not one."""
    if not isinstance(payload, str) or len(payload) > MAX_PAYLOAD:
        return None
    try:
        data = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("kind") not in ("list", "items", "events"):
        return None
    offset = data.get("offset")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        offset = None
    raw = data.get("records")
    if not isinstance(raw, list):
        return None
    if data["kind"] == "events":
        events = tuple(e for e in (clean_event(x) for x in raw[:MAX_RECORDS]) if e is not None)
        # offset 0: an answer for a whole range (GetCalendarView); 1: events found elsewhere
        return Capture("events", 0 if offset == 0 else 1, (), events)
    records = tuple(r for r in (clean_record(x) for x in raw[:MAX_RECORDS]) if r is not None)
    return Capture(str(data["kind"]), offset, records)


EVENT_TEXT = {
    "remote_id": 500,
    "uid": 500,
    "subject": 1000,
    "start": 40,
    "end": 40,
    "location": 1000,
    "organizer": 320,
    "preview": 2000,
    "series": 40,
}


_ISO_TIME = re.compile(r"^\d{4}-\d\d-\d\d(T\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:?\d\d)?)?$")


def clean_event(raw: Any) -> dict[str, Any] | None:
    """One calendar event from the page: only the known fields, as text of bounded size."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key, limit in EVENT_TEXT.items():
        value = raw.get(key)
        if value is not None and not isinstance(value, str):
            return None
        out[key] = (value or "")[:limit]
    if not out["remote_id"] or not _ISO_TIME.match(out["start"]) or not _ISO_TIME.match(out["end"]):
        return None
    out["all_day"] = raw.get("all_day") is True
    out["cancelled"] = raw.get("cancelled") is True
    return out


def merge_events(captures: list[Capture]) -> list[dict[str, Any]]:
    """The events of the captures, one per remote id (the last wins)."""
    out: dict[str, dict[str, Any]] = {}
    for c in captures:
        for e in c.events:
            out[e["remote_id"]] = e
    return list(out.values())


def merge(captures: list[Capture], kind: str) -> list[Record]:
    """The records of the captures of one kind, one per remote id (the last wins), newest
    first."""
    by_id: dict[str, Record] = {}
    for c in captures:
        if c.kind == kind:
            for r in c.records:
                by_id[r.remote_id] = r
    return sorted(by_id.values(), key=lambda r: r.date, reverse=True)


def batch(messages: list[dict[str, Any]], source: str, oldest: datetime | None) -> dict[str, Any]:
    return {
        "folder": FOLDER,
        "source": source,
        "listing": {"oldest": oldest.isoformat()} if oldest is not None else None,
        "messages": messages,
    }


def list_batches(captures: list[Capture]) -> list[dict[str, Any]]:
    """Batches for the folder listing the page loaded.

    Only the first batch can carry ``listing`` (the server removes copies in its range that the
    batch lacks), and only when the newest record came from a first page (offset 0), so the
    range from the top of the folder down to ``oldest`` is known to be complete.
    """
    records = merge(captures, "list")
    if not records:
        return []
    first_page = {
        r.remote_id for c in captures if c.kind == "list" and c.offset == 0 for r in c.records
    }
    first_dates = [r.date for r in records if r.remote_id in first_page]
    chunks = [records[i : i + MAX_BATCH] for i in range(0, len(records), MAX_BATCH)]
    out = []
    for n, chunk in enumerate(chunks):
        oldest = None
        if n == 0 and records[0].remote_id in first_page and first_dates:
            oldest = max(min(first_dates), chunk[-1].date)
        out.append(batch([r.message for r in chunk], "json", oldest))
    return out


def item_records(
    captures: list[Capture], need: NeedItem, folder_ids: tuple[str, ...], own_email: str
) -> list[Record]:
    """The records an opened message or conversation brought that belong in the folder."""
    records = [r for r in merge(captures, "items") if not r.remote_id.startswith(CONV_PREFIX)]
    if not need.remote_id.startswith(CONV_PREFIX):
        return [r for r in records if r.remote_id == need.remote_id]
    if folder_ids:
        keep = set(folder_ids)
        return [r for r in records if r.remote_id in keep]
    own = own_email.lower()
    return [r for r in records if not own or r.sender_email != own]


def page_body_batch(known: Record, html: str) -> dict[str, Any]:
    """A message whose text was read off the reading pane (the page's data was not seen)."""
    message = dict(known.message)
    message["body"] = {"type": "html", "content": html}
    return batch([message], "page", None)


def row_record(convid: Any, label: Any, now: datetime) -> Record | None:
    """A conversation row read off the message list (``data-convid`` and its ``aria-label``)."""
    if not _is_id(convid) or not isinstance(label, str):
        return None
    text = " ".join(label.split())[:MAX_LABEL]
    if not text:
        return None
    lower = text.lower()
    return clean_record(
        {
            "remote_id": CONV_PREFIX + convid,
            "conversation_id": convid,
            "subject": text[:300],
            "preview": text,
            "date": now.isoformat(),
            "is_read": not lower.startswith("unread"),
            "has_attachments": "has attachment" in lower,
            "is_flagged": "flagged" in lower,
        }
    )


def row_records(rows: Any, now: datetime) -> list[Record]:
    """The conversation rows read off the message list (first copy of an id wins)."""
    records: dict[str, Record] = {}
    for row in rows[:MAX_BATCH] if isinstance(rows, list) else []:
        if isinstance(row, dict):
            r = row_record(row.get("convid"), row.get("label"), now)
            if r is not None:
                records.setdefault(r.remote_id, r)
    return list(records.values())


def parse_need_items(response: Any) -> list[NeedItem]:
    """``need_items`` of the server's answer to a batch (newest first, at most 20)."""
    raw = response.get("need_items") if isinstance(response, dict) else None
    out: list[NeedItem] = []
    seen: set[str] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        rid, oid = item.get("remote_id"), item.get("open_id")
        if _is_id(rid) and _is_id(oid) and rid not in seen:
            seen.add(rid)
            out.append(NeedItem(rid, oid))
    return out[:MAX_NEED]


def parse_targets(response: Any) -> list[Target]:
    out: list[Target] = []
    for item in response if isinstance(response, list) else []:
        if not isinstance(item, dict):
            continue
        aid, base, interval = item.get("id"), item.get("base"), item.get("interval")
        if isinstance(aid, bool) or not isinstance(aid, int) or not isinstance(base, str):
            continue
        if isinstance(interval, bool) or not isinstance(interval, int | float):
            interval = 900
        out.append(Target(aid, base, float(interval)))
    return out


def site_hosts(base: str, extra: tuple[str, ...] = ()) -> tuple[frozenset[str], list[str]]:
    """The hosts and origins that are the account's site. Outlook on the web moves between its
    hosts (outlook.office.com sends work and school accounts on to outlook.cloud.microsoft), so
    for Outlook all of them count. ``extra``: more hosts that count (tests)."""
    p = urlsplit(base)
    host = (p.hostname or "").lower()
    hosts = {host, *(h.lower() for h in extra)}
    if host in OUTLOOK_HOSTS:
        hosts |= OUTLOOK_HOSTS
    port = f":{p.port}" if p.port else ""
    origins = sorted(
        f"https://{h}" if h in OUTLOOK_HOSTS else f"{p.scheme}://{h}{port}" for h in hosts if h
    )
    return frozenset(h for h in hosts if h), origins


# -- the calendar as the page shows it -----------------------------------------------------------

_MONTHS = {
    m: i + 1
    for i, names in enumerate(
        [
            ("january", "jan", "janvier", "janv"),
            ("february", "feb", "février", "fevrier", "févr"),
            ("march", "mar", "mars"),
            ("april", "apr", "avril", "avr"),
            ("may", "mai"),
            ("june", "jun", "juin"),
            ("july", "jul", "juillet", "juil"),
            ("august", "aug", "août", "aout"),
            ("september", "sep", "sept", "septembre"),
            ("october", "oct", "octobre"),
            ("november", "nov", "novembre"),
            ("december", "dec", "décembre", "decembre", "déc"),
        ]
    )
    for m in names
}
_MONTH_RE = "|".join(sorted((re.escape(m) for m in _MONTHS), key=len, reverse=True))
# "December 15, 2026" (US) or "15 December 2026" / "15 décembre 2026", or 2026-12-15
_DATE = re.compile(
    rf"\b(?:(?P<m1>{_MONTH_RE})\.?\s+(?P<d1>\d{{1,2}}),?\s+(?P<y1>\d{{4}})"
    rf"|(?P<d2>\d{{1,2}})\s+(?P<m2>{_MONTH_RE})\.?,?\s+(?P<y2>\d{{4}})"
    r"|(?P<y3>\d{4})-(?P<m3>\d\d)-(?P<d3>\d\d))\b",
    re.IGNORECASE,
)
# What is left of a date when the label is cut at its commas ("December 18", "2026").
_DATE_PART = re.compile(
    rf"^(?:(?:{_MONTH_RE})\.?\s+\d{{1,2}}|\d{{1,2}}\s+(?:{_MONTH_RE})\.?|\d{{4}})$", re.IGNORECASE
)
_TIME = re.compile(r"\b(\d{1,2})[:h](\d\d)\s*([ap])?\.?\s*(?:m\b\.?)?", re.IGNORECASE)
_ALL_DAY = re.compile(r"all[ -]day|toute la journée|ganztägig|todo el día", re.IGNORECASE)
_WEEKDAY = re.compile(
    r"^(mon|tue|wed|thu|fri|sat|sun|lun|mar|mer|jeu|ven|sam|dim)\w*$", re.IGNORECASE
)
_NOT_TITLE = re.compile(
    r"^(event|events|meeting|appointment|busy|free|tentative|out of office|working elsewhere"
    r"|event shown as .*|canceled|cancelled|recurring|series|private)$",
    re.IGNORECASE,
)


def _label_dates(label: str) -> list[date]:
    out: list[date] = []
    for m in _DATE.finditer(label):
        g = m.groupdict()
        try:
            if g["y1"]:
                d = date(int(g["y1"]), _MONTHS[g["m1"].lower()], int(g["d1"]))
            elif g["y2"]:
                d = date(int(g["y2"]), _MONTHS[g["m2"].lower()], int(g["d2"]))
            else:
                d = date(int(g["y3"]), int(g["m3"]), int(g["d3"]))
        except (KeyError, ValueError):
            continue
        out.append(d)
    return out


def _label_times(label: str) -> list[dtime]:
    out: list[dtime] = []
    for m in _TIME.finditer(_DATE.sub(" ", label)):
        hour, minute, half = int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower()
        if half == "p" and hour < 12:
            hour += 12
        elif half == "a" and hour == 12:
            hour = 0
        if hour < 24 and minute < 60:
            out.append(dtime(hour, minute))
    return out


def _label_title(label: str) -> str:
    for part in label.split(","):
        text = part.strip()
        if (
            not text
            or _NOT_TITLE.match(text)
            or _WEEKDAY.match(text)
            or _DATE.search(text)
            or _DATE_PART.match(text)
            or _TIME.search(text)
            or _ALL_DAY.search(text)
        ):
            continue
        return text
    return ""


def parse_calendar_labels(labels: Any) -> list[dict[str, Any]]:
    """Events read off the labels the Outlook calendar page gives screen readers (a title, a
    time and a date, as in "Lunch, 12:00 PM to 1:00 PM, Wednesday, December 17, 2026"). Times
    are the computer's local time. Labels that are not events are left out."""
    if not isinstance(labels, list):
        return []
    out: dict[str, dict[str, Any]] = {}
    for label in labels[:400]:
        if not isinstance(label, str) or len(label) > 2000:
            continue
        dates = _label_dates(label)
        if not dates:
            continue
        first, last = dates[0], dates[-1] if len(dates) > 1 else dates[0]
        all_day = bool(_ALL_DAY.search(label))
        times = _label_times(label)
        if all_day:
            start, end = first.isoformat(), (max(last, first) + timedelta(days=1)).isoformat()
        elif len(times) >= 2:
            begin = datetime.combine(first, times[0])
            finish = datetime.combine(last, times[1])
            if finish < begin:
                finish += timedelta(days=1)
            start, end = begin.isoformat(), finish.isoformat()
        else:
            continue
        title = _label_title(label)
        rid = "dom:" + hashlib.sha256(f"{title}|{start}|{end}".encode()).hexdigest()[:24]
        out[rid] = {
            "remote_id": rid,
            "uid": "",
            "subject": title[:1000],
            "start": start,
            "end": end,
            "all_day": all_day,
            "location": "",
            "organizer": "",
            "cancelled": bool(re.search(r"\bcancel", label, re.IGNORECASE)),
            "preview": "",
            "series": "",
        }
    return list(out.values())


def label_shapes(labels: Any, limit: int = 2) -> str:
    """How the page's event labels are written, with every word and number masked, so the
    status can say why they were not read without showing what they say."""
    if not isinstance(labels, list):
        return ""
    masked = []
    for label in labels[:limit]:
        if isinstance(label, str):
            text = re.sub(r"[^\W\d_]+", "w", label)
            masked.append(re.sub(r"\d", "9", text)[:160])
    return " | ".join(masked)
