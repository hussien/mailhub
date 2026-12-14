"""Microsoft Graph calendar adapter (``RemoteCalendars``) for Graph accounts signed in with
Microsoft (scope ``Calendars.ReadWrite``).

* Calendars: ``me/calendars`` (``canEdit``, ``isDefaultCalendar``).
* Events: ``me/calendars/{id}/calendarView`` for a window (series as occurrences), read in
  full each time (paged with ``@odata.nextLink``). Every request sends
  ``Prefer: outlook.timezone="UTC"`` so times come back in UTC.
* New events: ``me/calendars/{id}/events``; changes and deletes: ``me/events/{id}`` with the
  event's ``@odata.etag`` as ``If-Match`` (HTTP 412 becomes ``Conflict``).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from mailhub.domain.calendar import (
    MAX_LOCATION,
    MAX_SUMMARY,
    EventInput,
    RemoteCalendarInfo,
    RemoteChanges,
    RemoteEvent,
    clamp_span,
    remote_block,
    remote_text,
    utc_day,
)
from mailhub.domain.errors import Conflict
from mailhub.domain.oauth import BearerTokens
from mailhub.providers.http import ApiClient

BASE_URL = "https://graph.microsoft.com/v1.0/"
UTC_PREFER = {"Prefer": 'outlook.timezone="UTC"'}
MAX_PAGES = 50
CONFLICT = "This event was changed in Outlook since MailHub last read it."
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _graph_time(raw: Any) -> datetime | None:
    """``{"dateTime": "2026-01-07T15:00:00.0000000", "timeZone": "UTC"}`` in UTC."""
    if not isinstance(raw, dict) or not raw.get("dateTime"):
        return None
    value = datetime.fromisoformat(str(raw["dateTime"]).replace("Z", "+00:00"))
    if value.tzinfo is None:
        zone = str(raw.get("timeZone") or "UTC")
        try:
            value = value.replace(tzinfo=UTC if zone == "UTC" else ZoneInfo(zone))
        except (ZoneInfoNotFoundError, ValueError):
            value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def parse_event(item: dict[str, Any]) -> RemoteEvent | None:
    eid = str(item.get("id") or "")
    start = _graph_time(item.get("start"))
    if not eid or start is None:
        return None
    end = _graph_time(item.get("end")) or start
    all_day = item.get("isAllDay") is True
    if all_day:  # all-day events keep their dates
        first = utc_day(start.date())
        end = max(utc_day(end.date()), first + timedelta(days=1))
        start = first
    location = item.get("location") or {}
    body = item.get("body") or {}
    if isinstance(body, dict) and body.get("contentType") == "text" and body.get("content"):
        description = remote_block(body.get("content"))
    else:  # HTML bodies are not shown: their text preview is
        description = remote_block(item.get("bodyPreview"))
    organizer = ((item.get("organizer") or {}).get("emailAddress") or {}).get("address")
    return RemoteEvent(
        id=eid[:500],
        etag=str(item["@odata.etag"])[:200] if item.get("@odata.etag") else None,
        summary=remote_text(item.get("subject"), MAX_SUMMARY) or "(no title)",
        location=remote_text(
            location.get("displayName") if isinstance(location, dict) else "", MAX_LOCATION
        ),
        description=description,
        start=start,
        end=clamp_span(start, end),
        all_day=all_day,
        organizer=remote_text(organizer, 320),
        ical_uid=str(item.get("iCalUId") or "")[:500],
        series_id=str(item["seriesMasterId"])[:500] if item.get("seriesMasterId") else None,
        cancelled=item.get("isCancelled") is True,
    )


def _zone(tz_name: str) -> tuple[Any, str]:
    try:
        return ZoneInfo(tz_name), tz_name
    except (ZoneInfoNotFoundError, ValueError):
        return UTC, "UTC"


def event_body(ev: EventInput, tz_name: str, *, with_repeat: bool = True) -> dict[str, Any]:
    zone, name = _zone(tz_name)
    if ev.all_day:
        start = {"dateTime": f"{ev.start.date().isoformat()}T00:00:00", "timeZone": name}
        end = {"dateTime": f"{ev.end.date().isoformat()}T00:00:00", "timeZone": name}
    else:
        fmt = "%Y-%m-%dT%H:%M:%S"
        start = {"dateTime": ev.start.astimezone(zone).strftime(fmt), "timeZone": name}
        end = {"dateTime": ev.end.astimezone(zone).strftime(fmt), "timeZone": name}
    body: dict[str, Any] = {
        "subject": ev.summary,
        "body": {"contentType": "text", "content": ev.description},
        "location": {"displayName": ev.location},
        "start": start,
        "end": end,
        "isAllDay": ev.all_day,
    }
    if with_repeat and ev.repeat:
        first = ev.start.date() if ev.all_day else ev.start.astimezone(zone).date()
        body["recurrence"] = recurrence(ev.repeat, first)
    return body


def recurrence(repeat: str, first: date) -> dict[str, Any]:
    """Graph's recurrence for MailHub's simple repeats, starting on ``first`` (local date)."""
    pattern: dict[str, Any] = {"interval": 1}
    if repeat == "daily":
        pattern["type"] = "daily"
    elif repeat == "weekly":
        pattern.update(type="weekly", daysOfWeek=[_DAYS[first.weekday()]], firstDayOfWeek="sunday")
    elif repeat == "monthly":
        pattern.update(type="absoluteMonthly", dayOfMonth=first.day)
    else:
        pattern.update(type="absoluteYearly", dayOfMonth=first.day, month=first.month)
    return {"pattern": pattern, "range": {"type": "noEnd", "startDate": first.isoformat()}}


def _rfc3339(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class GraphCalendar:
    """``RemoteCalendars`` for one Microsoft Graph account."""

    def __init__(
        self, tokens: BearerTokens, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.api = ApiClient(BASE_URL, tokens, transport=transport, name="Microsoft Graph")

    async def close(self) -> None:
        await self.api.close()

    async def _pages(self, url: str, params: dict[str, Any] | None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        next_url: str | None = url
        for _ in range(MAX_PAGES):
            if next_url is None:
                break
            resp = await self.api.request("GET", next_url, params=params, headers=UTC_PREFER)
            data = resp.json() if resp.content else {}
            out.extend(x for x in data.get("value") or [] if isinstance(x, dict))
            link = data.get("@odata.nextLink")
            next_url, params = (str(link), None) if link else (None, None)
        return out

    async def calendars(self) -> list[RemoteCalendarInfo]:
        out: list[RemoteCalendarInfo] = []
        for item in await self._pages("me/calendars", {"$top": 100}):
            if not item.get("id"):
                continue
            color = str(item.get("hexColor") or "")
            out.append(
                RemoteCalendarInfo(
                    id=str(item["id"])[:500],
                    name=remote_text(item.get("name"), 200) or "Calendar",
                    color=color if len(color) == 7 and color.startswith("#") else None,
                    writable=item.get("canEdit") is not False,
                    primary=item.get("isDefaultCalendar") is True,
                )
            )
        return out

    async def events(
        self, calendar_id: str, start: datetime, end: datetime, cursor: str | None
    ) -> RemoteChanges:
        url = f"me/calendars/{quote(calendar_id, safe='')}/calendarView"
        params = {"startDateTime": _rfc3339(start), "endDateTime": _rfc3339(end), "$top": 500}
        events: list[RemoteEvent] = []
        for item in await self._pages(url, params):
            try:
                ev = parse_event(item)
            except ValueError:
                continue
            if ev is not None and not ev.cancelled:
                events.append(ev)
        return RemoteChanges(events, [], None, True)

    async def _send(
        self, method: str, url: str, etag: str | None, body: Any = None
    ) -> httpx.Response:
        headers = dict(UTC_PREFER)
        if etag:
            headers["If-Match"] = etag
        resp = await self.api.request(
            method, url, json_body=body, headers=headers, ok_statuses=(412,)
        )
        if resp.status_code == 412:
            raise Conflict(CONFLICT)
        return resp

    async def create(self, calendar_id: str, ev: EventInput, tz_name: str) -> RemoteEvent:
        url = f"me/calendars/{quote(calendar_id, safe='')}/events"
        return self._parsed(await self._send("POST", url, None, event_body(ev, tz_name)))

    async def update(
        self, calendar_id: str, event_id: str, etag: str | None, ev: EventInput, tz_name: str
    ) -> RemoteEvent:
        url = f"me/events/{quote(event_id, safe='')}"
        body = event_body(ev, tz_name, with_repeat=False)
        return self._parsed(await self._send("PATCH", url, etag, body))

    async def delete(self, calendar_id: str, event_id: str, etag: str | None) -> None:
        await self._send("DELETE", f"me/events/{quote(event_id, safe='')}", etag)

    @staticmethod
    def _parsed(resp: httpx.Response) -> RemoteEvent:
        ev = parse_event(resp.json())
        if ev is None:
            raise ValueError("Microsoft Graph answered without the event")
        return ev
