"""CalendarService (CAL-1..6): one calendar of every account's events.

* MailHub's own calendar ("On this computer"): events are added, changed and deleted here.
* iCal links (Google's secret address, a published Outlook calendar, any .ics link): read
  only, fetched again on Refresh and when the calendar is opened after a while.
* Outlook on the web accounts: read only; the desktop window posts what the signed-in
  Outlook calendar page shows (``ingest_web``).

* API calendars (Sprint 5): a Gmail account signed in with Google and a Microsoft Graph
  account have their calendars read and written through the Google Calendar API and Graph
  (an injected ``remote`` factory gives a ``RemoteCalendars``; this service never imports an
  adapter). Discovered when the account is added and on Refresh; the main calendar is shown,
  the others are listed and can be turned on. Events are read for a window (60 days back, a
  year ahead), then incrementally where the API allows it (Google's sync token).

  Changes are written at once (awaited), not through the mail outbox: the outbox replays
  ``MailOperation``s through the account's mail sync worker, which holds no calendar client,
  and the person waits in the event dialog for the answer anyway. The local row changes first
  (optimistic) and is put back if the API refuses; an event changed elsewhere meanwhile
  (etag mismatch, HTTP 412) is a ``Conflict``: the latest version is read and shown.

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
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.calendar import (
    MAX_FEED,
    EventInput,
    Occurrence,
    ParsedEvent,
    RemoteChanges,
    RemoteEvent,
    clean_feed_url,
    expand,
    google_template_url,
    new_uid,
    outlook_compose_url,
    parse_feed,
    series_ical,
)
from mailhub.domain.errors import (
    AuthExpired,
    Conflict,
    MailhubError,
    NotFound,
    ProviderUnavailable,
    RateLimited,
    Rejected,
    ValidationError,
)
from mailhub.domain.scope import AccountScope
from mailhub.domain.web_mail import collect_base
from mailhub.events import Event, EventBus
from mailhub.security.secrets import SecretStore, new_secret_ref
from mailhub.storage.models import Account, AccountKind, Calendar, CalendarEvent, CalendarSource

if TYPE_CHECKING:  # the interface only: adapters are passed in by the app
    from mailhub.providers.calendar_base import RemoteCalendars

LOCAL_NAME = "On this computer"
READ_ONLY = "This calendar can only be read from MailHub. Add or change the event in its own app."
FEED_STALE = timedelta(minutes=30)  # opening the calendar fetches older iCal links again
FEED_TIMEOUT = 30.0
DEFAULT_LOCAL_COLOR = "#0f766e"

Fetch = Callable[[str], Awaitable[str]]
RemoteFactory = Callable[[Account], "RemoteCalendars"]

# API calendars (Google Calendar, Microsoft Graph)
API_SOURCES = {AccountKind.GMAIL: CalendarSource.GOOGLE, AccountKind.GRAPH: CalendarSource.GRAPH}
API_CALENDARS = (CalendarSource.GOOGLE, CalendarSource.GRAPH)
PROVIDER_NAME = {CalendarSource.GOOGLE: "Google", CalendarSource.GRAPH: "Microsoft"}
API_BACK = timedelta(days=60)  # events read from this long ago
API_AHEAD = timedelta(days=365)  # to this far ahead
API_REWINDOW = timedelta(days=7)  # the window is read in full again when it moved this much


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
    primary: bool = False
    # An iCal link of an account whose calendars now come through the API: "Google" or
    # "Microsoft" (the link is no longer needed and is hidden when the API calendars arrive).
    superseded_by: str | None = None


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
    remote: bool = False  # in a Google or Microsoft calendar (written through its API)
    series: bool = False  # one occurrence of a repeating series of an API calendar
    provider: str = ""  # "Google", "Microsoft"


@dataclass(frozen=True)
class AddTarget:
    """Where a new event can go: ``cal:<id>`` is saved here; ``outlook:<account>`` and
    ``google:<account>`` open that service's filled-in new-event form."""

    value: str
    label: str
    kind: str  # "local", "outlook", "google" (its form); "api" (a Google or Graph calendar)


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
        remote: RemoteFactory | None = None,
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
        # API calendars: the factory (None: no API calendars), when each account's calendars
        # were last listed, a listing failure per account (shown in the calendar list), and
        # discoveries started from the event bus (kept so they are not garbage collected).
        self._remote = remote
        self._discovered: dict[int, datetime] = {}
        self._discover_errors: dict[int, str] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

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
            api = {
                c.account_id: PROVIDER_NAME[c.source] for c, _ in rows if c.source in API_CALENDARS
            }
            return [
                self._view(c, a, api.get(c.account_id) if c.source is CalendarSource.ICS else None)
                for c, a in rows
            ]

    @staticmethod
    def _view(c: Calendar, a: Account | None, superseded_by: str | None = None) -> CalendarView:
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
            primary=c.is_primary,
            superseded_by=superseded_by,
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
                remote=cal.source in API_CALENDARS,
                series=ev.series_id is not None,
                provider=PROVIDER_NAME.get(cal.source, ""),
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
        api_writable: set[int] = set()
        for c in self.calendars():
            if not c.writable:
                continue
            if c.source == "local":
                out.append(AddTarget(f"cal:{c.id}", c.name, "local"))
            else:
                label = f"{c.name} · {c.account_name}" if c.name != c.account_name else c.name
                out.append(AddTarget(f"cal:{c.id}", label, "api"))
                if c.account_id is not None:
                    api_writable.add(c.account_id)
        with self._sessions() as s:
            accounts = s.scalars(select(Account).order_by(Account.id)).all()
            for a in accounts:
                name = a.display_name or a.email
                if a.id in api_writable:
                    continue  # saved straight into its own calendar instead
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

    # -- API calendars (Google Calendar, Microsoft Graph) -----------------------------------------

    @property
    def has_remote(self) -> bool:
        return self._remote is not None

    def _tz_name(self) -> str:
        return str(getattr(self.tz, "key", "") or "UTC")

    def _account(self, account_id: int) -> Account:
        """An API account, loaded (and detached) for the remote factory."""
        with self._sessions() as s:
            a = s.get(Account, account_id)
            if a is None or a.kind not in API_SOURCES:
                raise NotFound("API account not found")
            _ = (a.config, a.secret_ref, a.email, a.display_name)
            s.expunge(a)
            return a

    def _client(self, account: Account) -> RemoteCalendars:
        if self._remote is None:
            raise ValidationError("Calendars cannot be read through the API here.")
        return self._remote(account)

    def on_event(self, event: Event) -> None:
        """Event bus hook: list a new Google or Graph account's calendars."""
        if event.kind != "account.added" or self._remote is None:
            return
        if event.data.get("account_kind") not in {k.value for k in API_SOURCES}:
            return
        account_id = event.data.get("account_id")
        if not isinstance(account_id, int):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop (a script): the calendar page lists them when it is opened
        task = loop.create_task(self.discover(account_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def api_problems(self, scope: AccountScope | None = None) -> list[tuple[str, str]]:
        """(account, message) for API accounts whose calendars could not be listed."""
        scope = scope or AccountScope.all()
        if not self._discover_errors:
            return []
        with self._sessions() as s:
            rows = s.scalars(
                select(Account).where(
                    Account.id.in_(list(self._discover_errors)), scope.apply(Account.id)
                )
            ).all()
            return [
                (a.display_name or a.email, self._discover_errors[a.id])
                for a in rows
                if a.id in self._discover_errors
            ]

    async def discover(self, account_id: int, *, refresh: bool = True) -> list[int]:
        """List an API account's calendars and keep a row for each: new ones are shown when
        they are the account's main calendar. The first time, an iCal link already tied to the
        account is hidden (its events now come through the API; showing both would show every
        event twice). With ``refresh``, the shown calendars' events are read. Returns the ids
        of the account's API calendars."""
        account = self._account(account_id)
        source = API_SOURCES[account.kind]
        self._discovered[account_id] = self._clock.now()
        try:
            remote = self._client(account)
        except Exception as exc:
            self._discovery_failed(account_id, self._read_message(exc, source))
            return []
        try:
            infos = await remote.calendars()
        except Exception as exc:
            self._discovery_failed(account_id, self._read_message(exc, source))
            return []
        finally:
            await remote.close()
        self._discover_errors.pop(account_id, None)
        now = self._clock.now()
        with self._sessions() as s, s.begin():
            rows = {
                c.remote_id: c
                for c in s.scalars(
                    select(Calendar).where(
                        Calendar.account_id == account_id, Calendar.source == source
                    )
                )
            }
            first_time = not rows
            seen: set[str] = set()
            for info in infos:
                seen.add(info.id)
                cal = rows.get(info.id)
                if cal is None:
                    cal = Calendar(
                        account_id=account_id,
                        source=source,
                        remote_id=info.id,
                        shown=info.primary,
                        created_at=now,
                    )
                    s.add(cal)
                cal.name = info.name[:200] or "Calendar"
                cal.color = info.color
                cal.can_write = info.writable
                cal.is_primary = info.primary
            for rid, cal in rows.items():
                if rid not in seen:
                    s.delete(cal)  # removed in Google or Outlook: its events go with it
            if first_time and infos:
                for ics in s.scalars(
                    select(Calendar).where(
                        Calendar.account_id == account_id, Calendar.source == CalendarSource.ICS
                    )
                ):
                    ics.shown = False
            s.flush()
            ids = [
                int(c.id)
                for c in s.scalars(
                    select(Calendar).where(
                        Calendar.account_id == account_id, Calendar.source == source
                    )
                )
            ]
            shown = [
                int(c.id)
                for c in s.scalars(
                    select(Calendar).where(Calendar.id.in_(ids), Calendar.shown.is_(True))
                )
            ]
        self._bus.publish("calendar.changed", account_id=account_id)
        if refresh:
            await asyncio.gather(*(self.refresh_remote(i) for i in shown))
        return ids

    def _discovery_failed(self, account_id: int, message: str) -> None:
        self._discover_errors[account_id] = message
        with self._sessions() as s, s.begin():
            for cal in s.scalars(
                select(Calendar).where(
                    Calendar.account_id == account_id, Calendar.source.in_(API_CALENDARS)
                )
            ):
                cal.last_error = message
        self._bus.publish("calendar.changed", account_id=account_id)

    @staticmethod
    def _read_message(exc: BaseException, source: CalendarSource) -> str:
        who = PROVIDER_NAME.get(source, "the server")
        if isinstance(exc, AuthExpired):
            return f"Sign in with {who} again to read this calendar."
        if isinstance(exc, Rejected):
            return (
                f"{who} did not let MailHub read this calendar: sign in with {who} again "
                "and allow calendar access."
            )
        if isinstance(exc, RateLimited):
            return f"{who} asked MailHub to slow down; it tries again later."
        if isinstance(exc, ProviderUnavailable):
            return f"Could not reach {who}; MailHub tries again later."
        if isinstance(exc, NotFound):
            return f"This calendar no longer exists in {who}."
        if isinstance(exc, NotImplementedError):
            return f"Sign-in with {who} is not available in this version of MailHub."
        return f"Could not read the calendar ({type(exc).__name__})."

    async def refresh_remote(self, calendar_id: int) -> None:
        """Read an API calendar's events: the whole window the first time (and when it moved
        a week), otherwise only the changes since the last read where the API can say so. A
        failure is kept on the calendar and its events stay as they were."""
        with self._lock:
            if calendar_id in self._refreshing:
                return
            self._refreshing.add(calendar_id)
        try:
            with self._sessions() as s:
                cal = self._get(s, calendar_id)
                if cal.source not in API_CALENDARS or cal.account_id is None:
                    return
                source, remote_id = cal.source, cal.remote_id or ""
                token, window_end, account_id = cal.sync_token, cal.window_end, cal.account_id
            now = self._clock.now()
            start, end = now - API_BACK, now + API_AHEAD
            cursor = token if window_end is not None and window_end >= end - API_REWINDOW else None
            try:
                remote = self._client(self._account(account_id))
            except Exception as exc:
                self._feed_status(calendar_id, self._read_message(exc, source))
                return
            try:
                changes = await remote.events(remote_id, start, end, cursor)
            except Exception as exc:
                self._feed_status(calendar_id, self._read_message(exc, source))
                return
            finally:
                await remote.close()
            self._apply_remote(calendar_id, changes, end)
            self._feed_status(calendar_id, None)
        finally:
            with self._lock:
                self._refreshing.discard(calendar_id)

    def _store(self, row: CalendarEvent, e: RemoteEvent) -> None:
        row.remote_id, row.etag, row.series_id = e.id, e.etag, e.series_id
        row.summary, row.location, row.description = e.summary, e.location, e.description
        row.start, row.end, row.all_day = e.start, e.end, e.all_day
        row.organizer, row.cancelled = e.organizer, False
        row.rrule = row.ical = row.repeat_until = None
        row.updated_at = self._clock.now()

    def _apply_remote(self, calendar_id: int, changes: RemoteChanges, window_end: datetime) -> None:
        """Store what was read. Each event is one row keyed by its remote id (``uid`` too: an
        occurrence of a series has its own id)."""
        with self._sessions() as s, s.begin():
            cal = self._get(s, calendar_id)
            existing = {
                e.remote_id: e
                for e in s.scalars(
                    select(CalendarEvent).where(CalendarEvent.calendar_id == calendar_id)
                )
            }
            keep: set[str] = set()
            for e in changes.events:
                keep.add(e.id)
                row = existing.get(e.id)
                if row is None:
                    row = CalendarEvent(calendar_id=calendar_id, uid=e.id, recurrence_id="")
                    s.add(row)
                    existing[e.id] = row
                self._store(row, e)
            if changes.full:
                gone = [r.id for k, r in existing.items() if k not in keep and r.id is not None]
                cal.window_end = window_end
            else:
                gone = [existing[k].id for k in changes.removed if k in existing]
            if gone:
                s.execute(delete(CalendarEvent).where(CalendarEvent.id.in_(gone)))
            cal.sync_token = changes.cursor
        self._bus.publish("calendar.changed", calendar_id=calendar_id)

    async def refresh_api(self, *, stale_only: bool = False) -> int:
        """List API accounts' calendars (new accounts, or every one when not ``stale_only``)
        and read their shown calendars (those not read lately, or every one). Says how many
        calendars were read."""
        if self._remote is None:
            return 0
        now = self._clock.now()
        with self._sessions() as s:
            accounts = [
                a.id for a in s.scalars(select(Account).where(Account.kind.in_(list(API_SOURCES))))
            ]
            cals = s.scalars(
                select(Calendar).where(Calendar.source.in_(API_CALENDARS), Calendar.shown.is_(True))
            ).all()
            listed = {c.account_id for c in cals}
            stale = [
                (c.id, c.account_id)
                for c in cals
                if not stale_only
                or c.last_sync_at is None
                or c.last_error is not None
                or now - c.last_sync_at > FEED_STALE
            ]
        to_list = [
            a
            for a in accounts
            if not stale_only
            or (
                a not in listed
                and (a not in self._discovered or now - self._discovered[a] > FEED_STALE)
            )
        ]
        found = await asyncio.gather(*(self.discover(a, refresh=False) for a in to_list))
        listed_now = {i for ids in found for i in ids}
        ids = {c for c, _ in stale}
        if to_list:
            with self._sessions() as s:
                ids |= set(
                    s.scalars(
                        select(Calendar.id).where(
                            Calendar.id.in_(listed_now), Calendar.shown.is_(True)
                        )
                    )
                )
        await asyncio.gather(*(self.refresh_remote(i) for i in sorted(ids)))
        return len(ids)

    async def show(self, calendar_id: int, shown: bool) -> None:
        """Show or hide a calendar; an API calendar shown for the first time is read."""
        self.set_shown(calendar_id, shown)
        with self._sessions() as s:
            cal = self._get(s, calendar_id)
            read = shown and cal.source in API_CALENDARS and cal.last_sync_at is None
        if read and self._remote is not None:
            await self.refresh_remote(calendar_id)

    # -- changing events (MailHub's own calendar, or an API calendar) -----------------------------

    def _api_event(self, event_id: int) -> tuple[CalendarEvent, Calendar] | None:
        """The event and its calendar when it is in an API calendar (None: a local one)."""
        with self._sessions() as s:
            row = s.get(CalendarEvent, event_id)
            if row is None:
                raise NotFound("event not found")
            cal = self._writable(s, row.calendar_id)
            if cal.source not in API_CALENDARS:
                return None
            s.expunge_all()
            return row, cal

    def _write_error(self, exc: BaseException, source: CalendarSource) -> MailhubError:
        """A failed write as a clear error (the same kind, for the API's status codes)."""
        who = PROVIDER_NAME.get(source, "the server")
        if isinstance(exc, Conflict):
            return Conflict(
                f"{exc} MailHub now shows the latest version: check it and make your change again."
            )
        if isinstance(exc, AuthExpired):
            return AuthExpired(f"Sign in with {who} again to change this calendar.")
        if isinstance(exc, RateLimited):
            return RateLimited(f"{who} asked MailHub to slow down: try again in a moment.")
        if isinstance(exc, ProviderUnavailable):
            return ProviderUnavailable(f"Could not reach {who}: try again in a moment.")
        if isinstance(exc, NotFound):
            return NotFound(f"This event no longer exists in {who}.")
        if isinstance(exc, Rejected):
            return Rejected(f"{who} refused the change: {exc}")
        if isinstance(exc, MailhubError):
            return exc
        return ProviderUnavailable(f"{who} did not save the change ({type(exc).__name__}).")

    async def add_event(self, calendar_id: int, ev: EventInput) -> int | None:
        """Add an event: in MailHub's own calendar, or in a Google or Microsoft calendar
        through its API (shown at once, removed again if the API refuses it). A repeating
        event is read back as its occurrences. Returns the new row (None for a series)."""
        with self._sessions() as s:
            cal = self._writable(s, calendar_id)
            source, remote_id, account_id = cal.source, cal.remote_id or "", cal.account_id
        if source not in API_CALENDARS or account_id is None:
            return self.add(calendar_id, ev)
        with self._sessions() as s, s.begin():
            row = CalendarEvent(
                calendar_id=calendar_id, uid=f"pending:{new_uid()}", recurrence_id=""
            )
            row.summary, row.location, row.description = ev.summary, ev.location, ev.description
            row.start, row.end, row.all_day = ev.start, ev.end, ev.all_day
            row.updated_at = self._clock.now()
            s.add(row)
            s.flush()
            event_id = int(row.id)
        self._bus.publish("calendar.changed", calendar_id=calendar_id)
        try:
            remote = self._client(self._account(account_id))
            try:
                made = await remote.create(remote_id, ev, self._tz_name())
            finally:
                await remote.close()
        except Exception as exc:
            self._drop(event_id, calendar_id)
            raise self._write_error(exc, source) from exc
        if ev.repeat:
            self._drop(event_id, calendar_id)
            await self.refresh_remote(calendar_id)
            return None
        with self._sessions() as s, s.begin():
            saved = s.get(CalendarEvent, event_id)
            known = s.scalar(
                select(CalendarEvent).where(
                    CalendarEvent.calendar_id == calendar_id, CalendarEvent.remote_id == made.id
                )
            )
            if known is not None:  # already read back by a refresh meanwhile
                if saved is not None and saved.id != known.id:
                    s.delete(saved)
                row = known
            elif saved is not None:
                row = saved
            else:  # a full read removed the placeholder meanwhile: add it again
                row = CalendarEvent(calendar_id=calendar_id, uid=made.id, recurrence_id="")
                s.add(row)
            s.flush()
            row.uid = made.id
            self._store(row, made)
            s.flush()
            event_id = int(row.id)
        self._bus.publish("calendar.changed", calendar_id=calendar_id)
        return event_id

    def _drop(self, event_id: int, calendar_id: int) -> None:
        with self._sessions() as s, s.begin():
            s.execute(delete(CalendarEvent).where(CalendarEvent.id == event_id))
        self._bus.publish("calendar.changed", calendar_id=calendar_id)

    async def update_event(self, event_id: int, ev: EventInput) -> None:
        """Change an event. In an API calendar the change is sent with the version last read:
        one changed elsewhere meanwhile is a ``Conflict`` (the latest is read and shown).
        Only this occurrence of a series changes."""
        found = self._api_event(event_id)
        if found is None:
            self.update(event_id, ev)
            return
        old, cal = found
        if not old.remote_id:
            raise ValidationError("This event is still being saved: try again in a moment.")
        if cal.account_id is None:
            raise NotFound("calendar not found")
        before = (old.summary, old.location, old.description, old.start, old.end, old.all_day)
        with self._sessions() as s, s.begin():
            row = s.get(CalendarEvent, event_id)
            if row is None:
                raise NotFound("event not found")
            row.summary, row.location, row.description = ev.summary, ev.location, ev.description
            row.start, row.end, row.all_day = ev.start, ev.end, ev.all_day
        self._bus.publish("calendar.changed", calendar_id=cal.id)
        try:
            remote = self._client(self._account(cal.account_id))
            try:
                made = await remote.update(
                    cal.remote_id or "", old.remote_id, old.etag, ev, self._tz_name()
                )
            finally:
                await remote.close()
        except Exception as exc:
            with self._sessions() as s, s.begin():
                row = s.get(CalendarEvent, event_id)
                if row is not None:
                    (row.summary, row.location, row.description) = before[:3]
                    (row.start, row.end, row.all_day) = before[3:]
            self._bus.publish("calendar.changed", calendar_id=cal.id)
            if isinstance(exc, (Conflict, NotFound)):
                await self.refresh_remote(cal.id)  # show what the calendar holds now
            raise self._write_error(exc, cal.source) from exc
        with self._sessions() as s, s.begin():
            row = s.get(CalendarEvent, event_id)
            if row is not None:
                self._store(row, made)
        self._bus.publish("calendar.changed", calendar_id=cal.id)

    async def delete_event(self, event_id: int) -> None:
        """Delete an event (in an API calendar: only this occurrence of a series). Hidden at
        once and shown again if the API refuses; one already gone there is simply removed."""
        found = self._api_event(event_id)
        if found is None:
            self.delete(event_id)
            return
        old, cal = found
        if not old.remote_id:
            raise ValidationError("This event is still being saved: try again in a moment.")
        if cal.account_id is None:
            raise NotFound("calendar not found")
        with self._sessions() as s, s.begin():
            row = s.get(CalendarEvent, event_id)
            if row is not None:
                row.cancelled = True
        self._bus.publish("calendar.changed", calendar_id=cal.id)
        try:
            remote = self._client(self._account(cal.account_id))
            try:
                await remote.delete(cal.remote_id or "", old.remote_id, old.etag)
            finally:
                await remote.close()
        except NotFound:
            pass  # already deleted there
        except Exception as exc:
            with self._sessions() as s, s.begin():
                row = s.get(CalendarEvent, event_id)
                if row is not None:
                    row.cancelled = False
            self._bus.publish("calendar.changed", calendar_id=cal.id)
            if isinstance(exc, Conflict):
                await self.refresh_remote(cal.id)
            raise self._write_error(exc, cal.source) from exc
        self._drop(event_id, cal.id)


_REPEAT_NAMES = {"daily": "DAILY", "weekly": "WEEKLY", "monthly": "MONTHLY", "yearly": "YEARLY"}
