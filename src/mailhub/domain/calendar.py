"""Calendar events: reading iCal (RFC 5545) feeds, expanding recurring series for a range of
days, checking new events, and the addresses of Outlook's and Google's own new-event forms.

All stored times are UTC. All-day events keep their dates: they start at 00:00 UTC of their
first day and end at 00:00 UTC of the day after the last (exclusive), and are shown on those
dates whatever the local time zone. Times without a zone ("floating") are read in ``local``.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import icalendar
import recurring_ical_events

from mailhub.domain.errors import ValidationError

MAX_FEED = 20_000_000  # characters of one iCal link's answer
MAX_EVENTS = 20_000  # events of one feed
MAX_SUMMARY = 1000
MAX_LOCATION = 1000
MAX_DESCRIPTION = 100_000
MAX_SPAN = timedelta(days=366)  # how long one event may last
REPEATS = {"daily": "DAILY", "weekly": "WEEKLY", "monthly": "MONTHLY", "yearly": "YEARLY"}


def _utc(value: datetime, local: tzinfo) -> datetime:
    return (value if value.tzinfo else value.replace(tzinfo=local)).astimezone(UTC)


def _day(d: date) -> datetime:
    return datetime.combine(d, time(), UTC)


def _text(value: Any, limit: int) -> str:
    """One line of text (a title or a place)."""
    return " ".join(str(value or "").split())[:limit]


def _block(value: Any, limit: int) -> str:
    """Several lines of text (notes)."""
    return str(value or "").replace("\r\n", "\n").strip()[:limit]


@dataclass(frozen=True)
class ParsedEvent:
    """One VEVENT of a feed, ready to store."""

    uid: str
    recurrence_id: str  # "" unless this changes one occurrence of a series
    summary: str
    location: str
    description: str
    start: datetime
    end: datetime
    all_day: bool
    organizer: str = ""
    cancelled: bool = False
    rrule: str | None = None
    repeat_until: datetime | None = None
    ical: str | None = None  # for a series: VCALENDAR with its time zones and changed dates


@dataclass(frozen=True)
class Occurrence:
    """One event as shown on a day."""

    event_id: int
    calendar_id: int
    summary: str
    location: str
    start: datetime
    end: datetime
    all_day: bool
    recurring: bool = False
    occurrence: str = ""  # the start (ISO) of this occurrence of a series


def _times(component: Any, local: tzinfo) -> tuple[datetime, datetime, bool] | None:
    raw = component.get("DTSTART")
    if raw is None:
        return None
    start_v = raw.dt
    end_raw = component.get("DTEND")
    dur = component.get("DURATION")
    if isinstance(start_v, datetime):
        start = _utc(start_v, local)
        if end_raw is not None and isinstance(end_raw.dt, datetime):
            end = _utc(end_raw.dt, local)
        elif dur is not None:
            end = start + dur.dt
        else:
            end = start
        all_day = False
    elif isinstance(start_v, date):
        start = _day(start_v)
        if end_raw is not None and isinstance(end_raw.dt, date):
            end_d = end_raw.dt.date() if isinstance(end_raw.dt, datetime) else end_raw.dt
            end = _day(end_d)
        elif dur is not None:
            end = start + dur.dt
        else:
            end = start + timedelta(days=1)
        all_day = True
    else:
        return None
    if end < start:
        end = start
    if end - start > MAX_SPAN:
        end = start + MAX_SPAN
    return start, end, all_day


def _until(rrule: Any, local: tzinfo) -> datetime | None:
    until = rrule.get("UNTIL") if rrule is not None else None
    if not until:
        return None
    value = until[0]
    if isinstance(value, datetime):
        return _utc(value, local)
    if isinstance(value, date):
        return _day(value) + timedelta(days=1)
    return None


def _organizer(component: Any) -> str:
    org = str(component.get("ORGANIZER") or "")
    return org[7:] if org.lower().startswith("mailto:") else org


def _recurrence_key(component: Any, local: tzinfo) -> str:
    rid = component.get("RECURRENCE-ID")
    if rid is None:
        return ""
    value = rid.dt
    if isinstance(value, datetime):
        return _utc(value, local).strftime("%Y%m%dT%H%M%SZ")
    return str(value.strftime("%Y%m%d"))


def parse_feed(text: str, local: tzinfo = UTC) -> list[ParsedEvent]:
    """The events of an iCal feed. A recurring series is one event holding the whole series
    (with its changed and removed dates), expanded when shown."""
    if len(text) > MAX_FEED:
        raise ValidationError("the calendar is too large")
    try:
        cal = icalendar.Calendar.from_ical(text)
    except (ValueError, IndexError, KeyError) as exc:
        raise ValidationError("this link did not give an iCal calendar") from exc
    if cal.name != "VCALENDAR":
        raise ValidationError("this link did not give an iCal calendar")
    zones = [c for c in cal.walk("VTIMEZONE")]
    by_uid: dict[str, list[Any]] = {}
    for ev in cal.walk("VEVENT"):
        uid = str(ev.get("UID") or "").strip()
        if not uid:  # no UID: one made from its content keeps it stable between refreshes
            uid = "mh-" + hashlib.sha256(ev.to_ical()).hexdigest()[:32]
        by_uid.setdefault(uid[:500], []).append(ev)
        if sum(len(v) for v in by_uid.values()) > MAX_EVENTS:
            raise ValidationError("the calendar has too many events")
    out: list[dict[str, Any]] = []
    for uid, comps in by_uid.items():
        masters = [c for c in comps if c.get("RECURRENCE-ID") is None]
        changed = [c for c in comps if c.get("RECURRENCE-ID") is not None]
        master = masters[0] if masters else None
        if master is not None and master.get("RRULE") is not None:
            times = _times(master, local)
            if times is None:
                continue
            series = icalendar.Calendar()
            series.add("PRODID", "-//MailHub//calendar//EN")
            series.add("VERSION", "2.0")
            for z in zones:
                series.add_component(z)
            series.add_component(master)
            for c in changed:
                series.add_component(c)
            rrule = master.get("RRULE")
            out.append(
                _parsed(master, uid, "", times)
                | {
                    "rrule": rrule.to_ical().decode(),
                    "repeat_until": _until(rrule, local),
                    "ical": series.to_ical().decode(),
                }
            )
            continue
        for c in ([master] if master is not None else []) + changed:
            times = _times(c, local)
            if times is not None:
                out.append(_parsed(c, uid, _recurrence_key(c, local), times))
    return [ParsedEvent(**e) for e in out]


def _parsed(c: Any, uid: str, rid: str, times: tuple[datetime, datetime, bool]) -> dict[str, Any]:
    start, end, all_day = times
    return {
        "uid": uid,
        "recurrence_id": rid,
        "summary": _text(c.get("SUMMARY"), MAX_SUMMARY) or "(no title)",
        "location": _text(c.get("LOCATION"), MAX_LOCATION),
        "description": _block(c.get("DESCRIPTION"), MAX_DESCRIPTION),
        "start": start,
        "end": end,
        "all_day": all_day,
        "organizer": _organizer(c)[:320],
        "cancelled": str(c.get("STATUS") or "").upper() == "CANCELLED",
    }


def expand(
    ical: str, start: datetime, end: datetime, local: tzinfo = UTC
) -> list[tuple[datetime, datetime, bool, dict[str, str]]]:
    """The occurrences of a stored series between ``start`` and ``end`` (UTC):
    (start, end, all_day, {summary, location}) each, changed dates as changed."""
    cal = icalendar.Calendar.from_ical(ical)
    out: list[tuple[datetime, datetime, bool, dict[str, str]]] = []
    for occ in recurring_ical_events.of(cal).between(start, end):
        times = _times(occ, local)
        if times is None or str(occ.get("STATUS") or "").upper() == "CANCELLED":
            continue
        out.append(
            (
                *times,
                {
                    "summary": _text(occ.get("SUMMARY"), MAX_SUMMARY) or "(no title)",
                    "location": _text(occ.get("LOCATION"), MAX_LOCATION),
                },
            )
        )
        if len(out) >= 2000:
            break
    return out


# -- new events --------------------------------------------------------------------------------


@dataclass(frozen=True)
class EventInput:
    """A new or edited event, checked. ``start``/``end`` are UTC; for all-day events they are
    the first day and the day after the last at 00:00 UTC."""

    summary: str
    start: datetime
    end: datetime
    all_day: bool
    location: str = ""
    description: str = ""
    repeat: str = ""  # "", daily, weekly, monthly, yearly


def event_input(
    *,
    summary: str,
    start: str,
    end: str,
    all_day: bool,
    location: str = "",
    description: str = "",
    repeat: str = "",
    local: tzinfo = UTC,
) -> EventInput:
    """Check the add-event form. Dates are ``YYYY-MM-DD``, times ``YYYY-MM-DDTHH:MM`` (local)."""
    title = " ".join(summary.split())[:MAX_SUMMARY]
    if not title:
        raise ValidationError("Give the event a title.")
    if repeat not in ("", *REPEATS):
        raise ValidationError("Choose how the event repeats.")
    try:
        if all_day:
            first = date.fromisoformat(start[:10])
            last = date.fromisoformat((end or start)[:10])
            s, e = _day(first), _day(last) + timedelta(days=1)
        else:
            s = datetime.fromisoformat(start).replace(tzinfo=local).astimezone(UTC)
            e = (
                datetime.fromisoformat(end).replace(tzinfo=local).astimezone(UTC)
                if end
                else (s + timedelta(hours=1))
            )
    except ValueError as exc:
        raise ValidationError("Enter the start and end as a date and time.") from exc
    if e <= s if not all_day else e < s + timedelta(days=1):
        raise ValidationError("The event must end after it starts.")
    if e - s > MAX_SPAN:
        raise ValidationError("An event can last a year at most.")
    return EventInput(
        summary=title,
        start=s,
        end=e,
        all_day=all_day,
        location=" ".join(location.split())[:MAX_LOCATION],
        description=description.replace("\r\n", "\n")[:MAX_DESCRIPTION],
        repeat=repeat,
    )


def new_uid() -> str:
    return f"{uuid.uuid4()}@mailhub.local"


def series_ical(uid: str, ev: EventInput, local: tzinfo = UTC) -> str:
    """A repeating MailHub event as a VCALENDAR (expanded like a feed's series). Timed events
    repeat at the same local time (through daylight saving changes)."""
    cal = icalendar.Calendar()
    cal.add("PRODID", "-//MailHub//calendar//EN")
    cal.add("VERSION", "2.0")
    vev = icalendar.Event()
    vev.add("UID", uid)
    vev.add("SUMMARY", ev.summary)
    if ev.location:
        vev.add("LOCATION", ev.location)
    if ev.all_day:
        vev.add("DTSTART", ev.start.date())
        vev.add("DTEND", ev.end.date())
    else:
        vev.add("DTSTART", ev.start.astimezone(local))
        vev.add("DTEND", ev.end.astimezone(local))
    vev.add("RRULE", {"FREQ": REPEATS[ev.repeat]})
    cal.add_component(vev)
    if not ev.all_day:
        cal.add_missing_timezones()
    return str(cal.to_ical().decode())


# -- Outlook's and Google's own new-event forms --------------------------------------------------


def outlook_compose_url(base: str, ev: EventInput) -> str:
    """Outlook on the web's new-event form, filled in (the person checks it and clicks Save).
    ``base`` is the account's mail pages' address (``collect_base``)."""
    root = base[: -len("/mail")] if base.endswith("/mail") else base.rstrip("/")
    query: dict[str, str] = {
        "path": "/calendar/action/compose",
        "rru": "addevent",
        "subject": ev.summary,
        "startdt": _outlook_time(ev.start, ev.all_day),
        "enddt": _outlook_time(ev.end, ev.all_day),
    }
    if ev.all_day:
        query["allday"] = "true"
    if ev.location:
        query["location"] = ev.location
    if ev.description:
        query["body"] = ev.description
    return f"{root}/calendar/deeplink/compose?{urlencode(query, quote_via=quote)}"


def _outlook_time(value: datetime, all_day: bool) -> str:
    return value.strftime("%Y-%m-%d") if all_day else value.strftime("%Y-%m-%dT%H:%M:%SZ")


def google_template_url(ev: EventInput) -> str:
    """Google Calendar's new-event page, filled in (the person checks it and clicks Save)."""
    if ev.all_day:
        dates = f"{ev.start:%Y%m%d}/{ev.end:%Y%m%d}"
    else:
        dates = f"{ev.start:%Y%m%dT%H%M%SZ}/{ev.end:%Y%m%dT%H%M%SZ}"
    query = {"action": "TEMPLATE", "text": ev.summary, "dates": dates}
    if ev.location:
        query["location"] = ev.location
    if ev.description:
        query["details"] = ev.description
    return "https://calendar.google.com/calendar/render?" + urlencode(query, quote_via=quote)


_WEBCAL = re.compile(r"^webcals?://", re.I)


def clean_feed_url(raw: str) -> str:
    """An iCal link as typed or pasted: webcal:// becomes https://; only https is accepted
    (except http://localhost in tests, decided by the caller)."""
    url = _WEBCAL.sub("https://", raw.strip())
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.netloc or len(url) > 4000:
        raise ValidationError("Paste the calendar's iCal link (it starts with https://).")
    return url


def overlaps(
    items: Iterable[Occurrence], day_start: datetime, day_end: datetime
) -> list[Occurrence]:
    return [o for o in items if o.start < day_end and (o.end > day_start or o.start == day_start)]


# -- events Outlook on the web's calendar page showed (posted by the desktop window) ----------


MAX_WEB_EVENTS = 5000


def _web_time(raw: Any, local: tzinfo) -> datetime:
    if not isinstance(raw, str) or not raw:
        raise ValidationError("event time missing")
    text = raw.strip().replace("Z", "+00:00")
    try:
        return _utc(datetime.fromisoformat(text), local)
    except ValueError as exc:
        raise ValidationError(f"bad event time: {raw[:40]!r}") from exc


def parse_web_events(raw: Any, local: tzinfo = UTC) -> tuple[list[ParsedEvent], dict[str, str]]:
    """The events posted by the desktop window, and each one's Outlook item id (to open it).
    Every occurrence of a series comes as its own event (Outlook expands them)."""
    if not isinstance(raw, list) or len(raw) > MAX_WEB_EVENTS:
        raise ValidationError("events must be a list of at most 5000")
    out: dict[str, ParsedEvent] = {}
    open_ids: dict[str, str] = {}
    for e in raw:
        if not isinstance(e, dict):
            raise ValidationError("each event must be an object")
        rid = e.get("remote_id")
        if not isinstance(rid, str) or not rid or len(rid) > 500:
            raise ValidationError("event remote_id missing")
        all_day = e.get("all_day") is True
        if all_day:
            try:
                first = date.fromisoformat(str(e.get("start"))[:10])
                last = date.fromisoformat(str(e.get("end"))[:10])
            except ValueError as exc:
                raise ValidationError("bad all-day event date") from exc
            start, end = _day(first), max(_day(last), _day(first) + timedelta(days=1))
        else:
            start, end = _web_time(e.get("start"), local), _web_time(e.get("end"), local)
            end = max(end, start)
        if end - start > MAX_SPAN:
            end = start + MAX_SPAN
        uid = "owa:" + rid[:480]
        out[uid] = ParsedEvent(
            uid=uid,
            recurrence_id="",
            summary=_text(e.get("subject"), MAX_SUMMARY) or "(no title)",
            location=_text(e.get("location"), MAX_LOCATION),
            description=_block(e.get("preview"), MAX_DESCRIPTION),
            start=start,
            end=end,
            all_day=all_day,
            organizer=_text(e.get("organizer"), 320),
            cancelled=e.get("cancelled") is True,
        )
        open_ids[uid] = rid
    return list(out.values()), open_ids


# -- calendars read and written through an API (Google Calendar, Microsoft Graph) ----------


@dataclass(frozen=True)
class RemoteCalendarInfo:
    """One calendar of an API account."""

    id: str
    name: str
    color: str | None  # "#rrggbb", or None for the account's colour
    writable: bool
    primary: bool


@dataclass(frozen=True)
class RemoteEvent:
    """One event (or one occurrence of a series) of an API calendar, times in UTC (all-day
    events: 00:00 UTC of the first day to 00:00 UTC of the day after the last)."""

    id: str
    etag: str | None
    summary: str
    location: str
    description: str
    start: datetime
    end: datetime
    all_day: bool
    organizer: str = ""
    ical_uid: str = ""
    series_id: str | None = None
    cancelled: bool = False


@dataclass(frozen=True)
class RemoteChanges:
    """Events read from an API calendar. ``full``: every event of the window (others in it are
    gone); otherwise only the changed ones and the ids of ``removed`` ones. ``cursor`` reads
    only later changes next time (None: read the whole window again)."""

    events: list[RemoteEvent]
    removed: list[str]
    cursor: str | None
    full: bool


def remote_text(value: Any, limit: int) -> str:
    """One line of text from an API event (title, place)."""
    return _text(value, limit)


def remote_block(value: Any, limit: int = MAX_DESCRIPTION) -> str:
    return _block(value, limit)


def utc_day(d: date) -> datetime:
    """00:00 UTC of a day (how all-day events are stored)."""
    return _day(d)


def clamp_span(start: datetime, end: datetime) -> datetime:
    """An event's end, at or after its start and at most ``MAX_SPAN`` later."""
    end = max(end, start)
    return min(end, start + MAX_SPAN)
