"""The provider-neutral interface of a calendar API account (Google Calendar API v3, Microsoft
Graph). ``CalendarService`` gets one through an injected factory (it never imports an
adapter) and stores what it returns as ``Calendar`` and ``CalendarEvent`` rows.

Events come as single occurrences (Google ``singleEvents=true``, Graph ``calendarView``): a
recurring series arrives as its occurrences, each with its own id and ``series_id``; changing
or deleting one changes only that occurrence (a recurrence exception).

Writes carry the event's last seen version (Google ``etag``, Graph ``@odata.etag``) as
``If-Match``; an event changed elsewhere since raises ``Conflict`` (HTTP 412).
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from mailhub.domain.calendar import EventInput, RemoteCalendarInfo, RemoteChanges, RemoteEvent

__all__ = ["RemoteCalendarInfo", "RemoteCalendars", "RemoteChanges", "RemoteEvent"]


class RemoteCalendars(Protocol):
    """One account's calendars. Methods raise domain errors (``AuthExpired``, ``Rejected``,
    ``ProviderUnavailable``, ``RateLimited``, ``NotFound``, ``Conflict``)."""

    async def calendars(self) -> list[RemoteCalendarInfo]: ...

    async def events(
        self, calendar_id: str, start: datetime, end: datetime, cursor: str | None
    ) -> RemoteChanges:
        """With ``cursor`` None (or an expired one): every event between ``start`` and
        ``end`` (``full``). With a cursor: only what changed since (``full`` False)."""
        ...

    async def create(self, calendar_id: str, ev: EventInput, tz_name: str) -> RemoteEvent:
        """Add an event. Timed events are sent in ``tz_name`` (IANA) so repeats follow its
        daylight saving changes."""
        ...

    async def update(
        self, calendar_id: str, event_id: str, etag: str | None, ev: EventInput, tz_name: str
    ) -> RemoteEvent: ...

    async def delete(self, calendar_id: str, event_id: str, etag: str | None) -> None: ...

    async def close(self) -> None: ...
