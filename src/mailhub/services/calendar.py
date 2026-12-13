"""CalendarService (CAL-1..6): one calendar of every account's events.

* MailHub's own calendar ("On this computer"): events are added, changed and deleted here.
* iCal links (Google's secret address, a published Outlook calendar, any .ics link): read
  only, fetched again on Refresh and when the calendar is opened after a while.
* Outlook on the web accounts: read only; the desktop window posts what the signed-in
  Outlook calendar page shows (``ingest_web``).

Adding an event to an account MailHub can only read gives the address of that service's own
new-event form, filled in: the person checks it and saves it there.

Every query of events takes an ``AccountScope``: calendars of accounts outside it are left
out; MailHub's own calendar (no account) is always in.
"""

from __future__ import annotations

import asyncio
import threading
import urllib.request
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.calendar import (
    MAX_FEED,
    EventInput,
    Occurrence,
    ParsedEvent,
    clean_feed_url,
    expand,
    google_template_url,
    new_uid,
    outlook_compose_url,
    parse_feed,
    series_ical,
)
from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.scope import AccountScope
from mailhub.domain.web_mail import collect_base
from mailhub.events import EventBus
from mailhub.security.secrets import SecretStore, new_secret_ref
from mailhub.storage.models import Account, AccountKind, Calendar, CalendarEvent, CalendarSource

LOCAL_NAME = "On this computer"
READ_ONLY = "This calendar can only be read from MailHub. Add or change the event in its own app."
FEED_STALE = timedelta(minutes=30)  # opening the calendar fetches older iCal links again
FEED_TIMEOUT = 30.0
DEFAULT_LOCAL_COLOR = "#0f766e"

Fetch = Callable[[str], Awaitable[str]]


async def fetch_feed(url: str) -> str:
    """GET an iCal link (in a thread; at most MAX_FEED characters)."""

    def get() -> str:
        # Only https (or loopback http in tests) reaches here: see _feed_url.
        req = urllib.request.Request(url, headers={"User-Agent": "MailHub calendar"})  # noqa: S310
        with urllib.request.urlopen(req, timeout=FEED_TIMEOUT) as resp:  # noqa: S310 - https
            data = resp.read(MAX_FEED + 1)
        if len(data) > MAX_FEED:
            raise ValidationError("the calendar is too large")
        return str(data.decode("utf-8", errors="replace"))

    return await asyncio.to_thread(get)


def is_google(account: Account) -> bool:
    host = str((account.config or {}).get("imap_host") or "").lower()
    email = account.email.lower()
    return (
        account.kind is AccountKind.GMAIL
        or host.endswith("gmail.com")
        or email.endswith(("@gmail.com", "@googlemail.com"))
    )


@dataclass(frozen=True)
class CalendarView:
    id: int
    name: str
    color: str
    source: str
    account_id: int | None
    account_name: str
    writable: bool
    shown: bool
    last_sync_at: datetime | None
    last_error: str | None


@dataclass(frozen=True)
class EventView:
    id: int
    calendar_id: int
    calendar_name: str
    color: str
    writable: bool
    source: str
    account_id: int | None
    summary: str
    location: str
    description: str
    start: datetime
    end: datetime
    all_day: bool
    repeat: str
    organizer: str
    web_open_id: str | None


@dataclass(frozen=True)
class AddTarget:
    """Where a new event can go: ``cal:<id>`` is saved here; ``outlook:<account>`` and
    ``google:<account>`` open that service's filled-in new-event form."""

    value: str
    label: str
    kind: str  # "local", "outlook", "google"


@dataclass(frozen=True)
class Shown(Occurrence):
    color: str = ""
    calendar_name: str = ""
    writable: bool = False


class CalendarService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        secrets: SecretStore,
        clock: Clock,
        bus: EventBus,
        *,
        tz: tzinfo = UTC,
        fetch: Fetch = fetch_feed,
        allow_loopback_http: bool = False,
    ) -> None:
        self._sessions = sessions
        self._secrets = secrets
        self._clock = clock
        self._bus = bus
        self.tz = tz
        self._fetch = fetch
        self._loopback = allow_loopback_http
        self._lock = threading.Lock()
        self._refreshing: set[int] = set()

    # -- calendars --------------------------------------------------------------------------------

    def ensure_local(self) -> int:
        """MailHub's own calendar (made the first time)."""
        with self._sessions() as s, s.begin():
            cal = s.scalar(select(Calendar).where(Calendar.source == CalendarSource.LOCAL))
            if cal is None:
                cal = Calendar(
                    source=CalendarSource.LOCAL,
                    name=LOCAL_NAME,
                    color=DEFAULT_LOCAL_COLOR,
                    shown=True,
                    created_at=self._clock.now(),
                )
                s.add(cal)
                s.flush()
            return int(cal.id)

    def _in_scope(self, scope: AccountScope) -> Any:
        return or_(Calendar.account_id.is_(None), scope.apply(Calendar.account_id))

    def calendars(self, scope: AccountScope | None = None) -> list[CalendarView]:
        self.ensure_local()
        scope = scope or AccountScope.all()
        with self._sessions() as s:
            rows = s.execute(
                select(Calendar, Account)
                .outerjoin(Account, Account.id == Calendar.account_id)
                .where(self._in_scope(scope))
                .order_by(Calendar.account_id.is_not(None), Calendar.id)
            ).all()
            return [self._view(c, a) for c, a in rows]

    @staticmethod
    def _view(c: Calendar, a: Account | None) -> CalendarView:
        return CalendarView(
            id=c.id,
            name=c.name,
            color=c.color or (a.color if a is not None else DEFAULT_LOCAL_COLOR),
            source=c.source.value,
            account_id=c.account_id,
            account_name=(a.display_name or a.email) if a is not None else "",
            writable=c.writable,
            shown=c.shown,
            last_sync_at=c.last_sync_at,
            last_error=c.last_error,
        )

    def set_shown(self, calendar_id: int, shown: bool) -> None:
        with self._sessions() as s, s.begin():
            self._get(s, calendar_id).shown = shown
        self._bus.publish("calendar.changed", calendar_id=calendar_id)

    def _get(self, s: Session, calendar_id: int) -> Calendar:
        cal = s.get(Calendar, calendar_id)
        if cal is None:
            raise NotFound("calendar not found")
        return cal

    # -- events in a range ------------------------------------------------------------------------

    def occurrences(self, scope: AccountScope, start: datetime, end: datetime) -> list[Shown]:
        """Every shown event between ``start`` and ``end`` (UTC), series expanded, sorted."""
        self.ensure_local()
        out: list[Shown] = []
        with self._sessions() as s:
            rows = s.execute(
                select(CalendarEvent, Calendar, Account)
                .join(Calendar, Calendar.id == CalendarEvent.calendar_id)
                .outerjoin(Account, Account.id == Calendar.account_id)
                .where(
                    Calendar.shown.is_(True),
                    self._in_scope(scope),
                    CalendarEvent.cancelled.is_(False),
                    CalendarEvent.start < end,
                    or_(
                        # a single event that touches the range
                        (CalendarEvent.rrule.is_(None))
                        & or_(CalendarEvent.end > start, CalendarEvent.start >= start),
                        # a series that may have occurrences in it
                        CalendarEvent.rrule.is_not(None)
                        & or_(
                            CalendarEvent.repeat_until.is_(None),
                            CalendarEvent.repeat_until >= start,
                        ),
                    ),
                )
            ).all()
            for ev, cal, acc in rows:
                view = self._view(cal, acc)
                base: dict[str, Any] = {
                    "event_id": ev.id,
                    "calendar_id": cal.id,
                    "color": view.color,
                    "calendar_name": view.name,
                    "writable": view.writable,
                }
                if ev.rrule and ev.ical:
                    try:
                        found = expand(ev.ical, start, end, self.tz)
                    except (ValueError, KeyError, IndexError):
                        found = []
                    for o_start, o_end, all_day, text in found:
                        out.append(
                            Shown(
                                summary=text["summary"],
                                location=text["location"],
                                start=o_start,
                                end=o_end,
                                all_day=all_day,
                                recurring=True,
                                occurrence=o_start.isoformat(),
                                **base,
                            )
                        )
                else:
                    out.append(
                        Shown(
                            summary=ev.summary,
                            location=ev.location,
                            start=ev.start,
                            end=ev.end,
                            all_day=ev.all_day,
                            **base,
                        )
                    )
        out.sort(key=lambda o: (o.start, not o.all_day, o.end, o.summary))
        return out

    def event(self, scope: AccountScope, event_id: int) -> EventView:
        with self._sessions() as s:
            row = s.execute(
                select(CalendarEvent, Calendar, Account)
                .join(Calendar, Calendar.id == CalendarEvent.calendar_id)
                .outerjoin(Account, Account.id == Calendar.account_id)
                .where(CalendarEvent.id == event_id, self._in_scope(scope))
            ).first()
            if row is None:
                raise NotFound("event not found")
            ev, cal, acc = row
            view = self._view(cal, acc)
            repeat = ""
            if ev.rrule:
                freq = ev.rrule.upper().split("FREQ=")[-1].split(";")[0]
                repeat = {v: k for k, v in _REPEAT_NAMES.items()}.get(freq, "custom")
            return EventView(
                id=ev.id,
                calendar_id=cal.id,
                calendar_name=view.name,
                color=view.color,
                writable=view.writable,
                source=view.source,
                account_id=cal.account_id,
                summary=ev.summary,
                location=ev.location,
                description=ev.description,
                start=ev.start,
                end=ev.end,
                all_day=ev.all_day,
                repeat=repeat,
                organizer=ev.organizer,
                web_open_id=ev.web_open_id,
            )

    # -- MailHub's own calendar -------------------------------------------------------------------

    def _writable(self, s: Session, calendar_id: int) -> Calendar:
        cal = self._get(s, calendar_id)
        if not cal.writable:
            raise ValidationError(READ_ONLY)
        return cal

    def add(self, calendar_id: int, ev: EventInput) -> int:
        with self._sessions() as s, s.begin():
            self._writable(s, calendar_id)
            row = CalendarEvent(calendar_id=calendar_id, uid=new_uid(), recurrence_id="")
            self._fill(row, ev)
            s.add(row)
            s.flush()
            event_id = int(row.id)
        self._bus.publish("calendar.changed", calendar_id=calendar_id)
        return event_id

    def update(self, event_id: int, ev: EventInput) -> None:
        with self._sessions() as s, s.begin():
            row = s.get(CalendarEvent, event_id)
            if row is None:
                raise NotFound("event not found")
            self._writable(s, row.calendar_id)
            self._fill(row, ev)
            calendar_id = row.calendar_id
        self._bus.publish("calendar.changed", calendar_id=calendar_id)

    def delete(self, event_id: int) -> None:
        with self._sessions() as s, s.begin():
            row = s.get(CalendarEvent, event_id)
            if row is None:
                raise NotFound("event not found")
            self._writable(s, row.calendar_id)
            calendar_id = row.calendar_id
            s.delete(row)
        self._bus.publish("calendar.changed", calendar_id=calendar_id)

    def _fill(self, row: CalendarEvent, ev: EventInput) -> None:
        row.summary = ev.summary
        row.location = ev.location
        row.description = ev.description
        row.start, row.end, row.all_day = ev.start, ev.end, ev.all_day
        row.cancelled = False
        row.updated_at = self._clock.now()
        if ev.repeat:
            row.rrule = f"FREQ={_REPEAT_NAMES[ev.repeat]}"
            row.ical = series_ical(row.uid, ev, self.tz)
            row.repeat_until = None
        else:
            row.rrule = row.ical = row.repeat_until = None

    # -- adding to accounts MailHub can only read -------------------------------------------------

    def add_targets(self) -> list[AddTarget]:
        out: list[AddTarget] = []
        for c in self.calendars():
            if c.writable:
                out.append(AddTarget(f"cal:{c.id}", c.name, "local"))
        with self._sessions() as s:
            accounts = s.scalars(select(Account).order_by(Account.id)).all()
            for a in accounts:
                name = a.display_name or a.email
                if a.kind is AccountKind.WEB and self._web_base(a) is not None:
                    out.append(AddTarget(f"outlook:{a.id}", f"{name} (opens Outlook)", "outlook"))
                elif is_google(a):
                    out.append(
                        AddTarget(f"google:{a.id}", f"{name} (opens Google Calendar)", "google")
                    )
        return out

    def _web_base(self, a: Account) -> str | None:
        return collect_base(
            str((a.config or {}).get("web_url") or ""), allow_loopback_http=self._loopback
        )

    def form_url(self, target: str, ev: EventInput) -> tuple[str, int]:
        """The filled-in new-event form of ``outlook:<id>`` or ``google:<id>``, and the account."""
        kind, _, raw = target.partition(":")
        if kind not in ("outlook", "google") or not raw.isdigit():
            raise ValidationError("Choose a calendar for the event.")
        with self._sessions() as s:
            a = s.get(Account, int(raw))
            if a is None:
                raise NotFound("account not found")
            if kind == "outlook":
                base = self._web_base(a) if a.kind is AccountKind.WEB else None
                if base is None:
                    raise ValidationError("This account has no Outlook calendar.")
                return outlook_compose_url(base, ev), a.id
            if not is_google(a):
                raise ValidationError("This account has no Google calendar.")
            return google_template_url(ev), a.id

    # -- iCal links -------------------------------------------------------------------------------

    async def add_feed(self, url: str, name: str, account_id: int | None) -> int:
        url = self._feed_url(url)
        with self._sessions() as s, s.begin():
            if account_id is not None and s.get(Account, account_id) is None:
                raise NotFound("account not found")
            ref = new_secret_ref()
            self._secrets.set(ref, url)
            cal = Calendar(
                account_id=account_id,
                source=CalendarSource.ICS,
                name=" ".join(name.split())[:200] or "Calendar",
                secret_ref=ref,
                shown=True,
                created_at=self._clock.now(),
            )
            s.add(cal)
            s.flush()
            calendar_id = int(cal.id)
        await self.refresh_feed(calendar_id)
        return calendar_id

    def _feed_url(self, raw: str) -> str:
        url = clean_feed_url(raw)
        if url.startswith("http://") and not (
            self._loopback and url.startswith(("http://127.0.0.1", "http://localhost"))
        ):
            raise ValidationError("Paste the calendar's iCal link (it starts with https://).")
        return url

    def remove_calendar(self, calendar_id: int) -> None:
        with self._sessions() as s, s.begin():
            cal = self._get(s, calendar_id)
            if cal.source is not CalendarSource.ICS:
                raise ValidationError("Only calendars added from a link can be removed here.")
            if cal.secret_ref:
                self._secrets.delete(cal.secret_ref)
            s.delete(cal)
        self._bus.publish("calendar.changed", calendar_id=calendar_id)

    async def refresh_feed(self, calendar_id: int) -> None:
        """Fetch an iCal link again and replace its events. A failure is kept on the calendar
        (shown in the list) and its events stay as they were."""
        with self._lock:
            if calendar_id in self._refreshing:
                return
            self._refreshing.add(calendar_id)
        try:
            with self._sessions() as s:
                cal = self._get(s, calendar_id)
                url = self._secrets.get(cal.secret_ref) if cal.secret_ref else None
            if not url:
                self._feed_status(calendar_id, "The calendar's link is missing: add it again.")
                return
            try:
                text = await self._fetch(url)
                events = parse_feed(text, self.tz)
            except ValidationError as exc:
                self._feed_status(calendar_id, str(exc))
                return
            except Exception as exc:
                self._feed_status(
                    calendar_id, f"Could not fetch the calendar ({type(exc).__name__})."
                )
                return
            self._replace(calendar_id, events, None, None)
            self._feed_status(calendar_id, None)
        finally:
            with self._lock:
                self._refreshing.discard(calendar_id)

    async def refresh_feeds(self, *, stale_only: bool = False) -> int:
        """Fetch every iCal link again (or only those not fetched lately). Says how many."""
        now = self._clock.now()
        with self._sessions() as s:
            cals = s.scalars(select(Calendar).where(Calendar.source == CalendarSource.ICS)).all()
            ids = [
                c.id
                for c in cals
                if not stale_only or c.last_sync_at is None or now - c.last_sync_at > FEED_STALE
            ]
        await asyncio.gather(*(self.refresh_feed(i) for i in ids))
        return len(ids)

    def _feed_status(self, calendar_id: int, error: str | None) -> None:
        with self._sessions() as s, s.begin():
            cal = s.get(Calendar, calendar_id)
            if cal is None:
                return
            cal.last_error = error
            if error is None:
                cal.last_sync_at = self._clock.now()
        self._bus.publish("calendar.changed", calendar_id=calendar_id)

    def _replace(
        self,
        calendar_id: int,
        events: Iterable[ParsedEvent],
        start: datetime | None,
        end: datetime | None,
        open_ids: dict[str, str] | None = None,
        *,
        prune: bool = True,
    ) -> int:
        """Make the calendar's events (between ``start`` and ``end``, or all) these ones; with
        ``prune`` False only add and update them."""
        now = self._clock.now()
        events = list(events)
        with self._sessions() as s, s.begin():
            existing = {
                (e.uid, e.recurrence_id): e
                for e in s.scalars(
                    select(CalendarEvent).where(CalendarEvent.calendar_id == calendar_id)
                )
            }
            keep: set[tuple[str, str]] = set()
            for p in events:
                key = (p.uid, p.recurrence_id)
                keep.add(key)
                row = existing.get(key)
                if row is None:
                    row = CalendarEvent(
                        calendar_id=calendar_id, uid=p.uid, recurrence_id=p.recurrence_id
                    )
                    s.add(row)
                row.summary, row.location, row.description = p.summary, p.location, p.description
                row.start, row.end, row.all_day = p.start, p.end, p.all_day
                row.organizer, row.cancelled = p.organizer, p.cancelled
                row.rrule, row.repeat_until, row.ical = p.rrule, p.repeat_until, p.ical
                if open_ids is not None:
                    row.web_open_id = open_ids.get(p.uid)
                row.updated_at = now
            gone = [
                e.id
                for k, e in existing.items()
                if prune
                and k not in keep
                and (start is None or end is None or (e.start < end and e.end > start))
            ]
            if gone:
                s.execute(delete(CalendarEvent).where(CalendarEvent.id.in_(gone)))
        self._bus.publish("calendar.changed", calendar_id=calendar_id)
        return len(events)

    # -- Outlook on the web (posted by the desktop window) ----------------------------------------

    def web_calendar(self, account_id: int) -> int:
        """The calendar of a web account (made the first time)."""
        with self._sessions() as s, s.begin():
            a = s.get(Account, account_id)
            if a is None or a.kind is not AccountKind.WEB:
                raise NotFound("web account not found")
            cal = s.scalar(
                select(Calendar).where(
                    Calendar.account_id == account_id, Calendar.source == CalendarSource.WEB
                )
            )
            if cal is None:
                cal = Calendar(
                    account_id=account_id,
                    source=CalendarSource.WEB,
                    name=a.display_name or a.email,
                    shown=True,
                    created_at=self._clock.now(),
                )
                s.add(cal)
                s.flush()
            return int(cal.id)

    def ingest_web(
        self,
        account_id: int,
        events: list[ParsedEvent],
        start: datetime,
        end: datetime,
        open_ids: dict[str, str],
        *,
        complete: bool = True,
    ) -> int:
        """What Outlook's calendar page showed between ``start`` and ``end``: those events,
        and (when ``complete``) none other in that range."""
        if end <= start or end - start > timedelta(days=400):
            raise ValidationError("bad calendar range")
        calendar_id = self.web_calendar(account_id)
        count = self._replace(calendar_id, events, start, end, open_ids, prune=complete)
        self._feed_status(calendar_id, None)
        return count

    def web_status(self, account_id: int, error: str | None) -> None:
        self._feed_status(self.web_calendar(account_id), error)


_REPEAT_NAMES = {"daily": "DAILY", "weekly": "WEEKLY", "monthly": "MONTHLY", "yearly": "YEARLY"}
