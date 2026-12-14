"""Google Calendar API v3 adapter (``RemoteCalendars``) for Gmail accounts signed in with Google
(scope ``https://www.googleapis.com/auth/calendar``).

* Calendars: ``users/me/calendarList`` (owner and writer access can add and change events).
* Events: ``calendars/{id}/events`` with ``singleEvents=true`` (series as occurrences). The
  first read covers a window (``timeMin``/``timeMax``) and gives a ``nextSyncToken``; later
  reads send only it and get what changed (deleted events as ``status: cancelled``). An expired
  token (HTTP 410) means a full read of the window again.
* Writes send the event's ``etag`` as ``If-Match``: HTTP 412 becomes ``Conflict``.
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
    REPEATS,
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
from mailhub.providers.http import ApiClient, Gone

BASE_URL = "https://www.googleapis.com/calendar/v3/"
MAX_PAGES = 50
CONFLICT = "This event was changed in Google Calendar since MailHub last read it."


def _cal(calendar_id: str) -> str:
    return f"calendars/{quote(calendar_id, safe='')}/events"


def _rfc3339(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _when(raw: Any) -> tuple[datetime, bool] | None:
    if not isinstance(raw, dict):
        return None
    if raw.get("date"):
        return utc_day(date.fromisoformat(str(raw["date"])[:10])), True
    if raw.get("dateTime"):
        value = datetime.fromisoformat(str(raw["dateTime"]).replace("Z", "+00:00"))
        if value.tzinfo is None:  # not expected from Google: read in the event's own zone
            try:
                value = value.replace(tzinfo=ZoneInfo(str(raw.get("timeZone") or "UTC")))
            except (ZoneInfoNotFoundError, ValueError):
                value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC), False
    return None


def parse_event(item: dict[str, Any]) -> RemoteEvent | None:
    """A Google event resource as a ``RemoteEvent`` (None if it has no usable times)."""
    eid = str(item.get("id") or "")
    if not eid:
        return None
    cancelled = item.get("status") == "cancelled"
    start = _when(item.get("start"))
    end = _when(item.get("end"))
    if start is None:
        if not cancelled:
            return None
        start = (datetime(1970, 1, 1, tzinfo=UTC), False)
    s, all_day = start
    e = end[0] if end is not None else s + (timedelta(days=1) if all_day else timedelta())
    organizer = item.get("organizer") or {}
    return RemoteEvent(
        id=eid[:500],
        etag=str(item["etag"])[:200] if item.get("etag") else None,
        summary=remote_text(item.get("summary"), MAX_SUMMARY) or "(no title)",
        location=remote_text(item.get("location"), MAX_LOCATION),
        description=remote_block(item.get("description")),
        start=s,
        end=clamp_span(s, e),
        all_day=all_day,
        organizer=remote_text(organizer.get("email") if isinstance(organizer, dict) else "", 320),
        ical_uid=str(item.get("iCalUID") or "")[:500],
        series_id=str(item["recurringEventId"])[:500] if item.get("recurringEventId") else None,
        cancelled=cancelled,
    )


def event_body(ev: EventInput, tz_name: str, *, with_repeat: bool = True) -> dict[str, Any]:
    """The event resource for an insert or patch."""
    body: dict[str, Any] = {
        "summary": ev.summary,
        "location": ev.location,
        "description": ev.description,
    }
    if ev.all_day:
        body["start"] = {"date": ev.start.date().isoformat()}
        body["end"] = {"date": ev.end.date().isoformat()}
    else:
        try:
            zone: Any = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            zone, tz_name = UTC, "UTC"
        body["start"] = {"dateTime": ev.start.astimezone(zone).isoformat(), "timeZone": tz_name}
        body["end"] = {"dateTime": ev.end.astimezone(zone).isoformat(), "timeZone": tz_name}
    if with_repeat and ev.repeat:
        body["recurrence"] = [f"RRULE:FREQ={REPEATS[ev.repeat]}"]
    return body


class GoogleCalendar:
    """``RemoteCalendars`` for one Google account."""

    def __init__(
        self, tokens: BearerTokens, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.api = ApiClient(BASE_URL, tokens, transport=transport, name="Google Calendar")

    async def close(self) -> None:
        await self.api.close()

    async def calendars(self) -> list[RemoteCalendarInfo]:
        out: list[RemoteCalendarInfo] = []
        params: dict[str, Any] = {"maxResults": 250}
        for _ in range(MAX_PAGES):
            data = await self.api.get_json("users/me/calendarList", params)
            for item in data.get("items") or []:
                if not isinstance(item, dict) or not item.get("id") or item.get("deleted"):
                    continue
                color = str(item.get("backgroundColor") or "")
                out.append(
                    RemoteCalendarInfo(
                        id=str(item["id"])[:500],
                        name=remote_text(item.get("summaryOverride") or item.get("summary"), 200)
                        or str(item["id"])[:200],
                        color=color if len(color) == 7 and color.startswith("#") else None,
                        writable=item.get("accessRole") in ("owner", "writer"),
                        primary=item.get("primary") is True,
                    )
                )
            token = data.get("nextPageToken")
            if not token:
                break
            params = {"maxResults": 250, "pageToken": token}
        return out

    async def events(
        self, calendar_id: str, start: datetime, end: datetime, cursor: str | None
    ) -> RemoteChanges:
        if cursor:
            try:
                return await self._read(calendar_id, {"syncToken": cursor}, full=False)
            except Gone:
                pass  # the sync token expired: read the whole window again
        window = {"timeMin": _rfc3339(start), "timeMax": _rfc3339(end), "showDeleted": "false"}
        return await self._read(calendar_id, window, full=True)

    async def _read(self, calendar_id: str, query: dict[str, str], *, full: bool) -> RemoteChanges:
        events: list[RemoteEvent] = []
        removed: list[str] = []
        page: str | None = None
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            params: dict[str, Any] = {"singleEvents": "true", "maxResults": 2500, **query}
            if page:
                params["pageToken"] = page
            data = await self.api.get_json(_cal(calendar_id), params)
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    ev = parse_event(item)
                except ValueError:
                    continue
                if ev is None:
                    continue
                if ev.cancelled:
                    removed.append(ev.id)
                else:
                    events.append(ev)
            page = data.get("nextPageToken")
            if not page:
                cursor = data.get("nextSyncToken")
                break
        return RemoteChanges(events, [] if full else removed, cursor, full)

    async def _send(
        self, method: str, url: str, etag: str | None, body: Any = None
    ) -> httpx.Response:
        headers = {"If-Match": etag} if etag else None
        resp = await self.api.request(
            method, url, json_body=body, headers=headers, ok_statuses=(412,)
        )
        if resp.status_code == 412:
            raise Conflict(CONFLICT)
        return resp

    async def create(self, calendar_id: str, ev: EventInput, tz_name: str) -> RemoteEvent:
        resp = await self._send("POST", _cal(calendar_id), None, event_body(ev, tz_name))
        return self._parsed(resp)

    async def update(
        self, calendar_id: str, event_id: str, etag: str | None, ev: EventInput, tz_name: str
    ) -> RemoteEvent:
        url = f"{_cal(calendar_id)}/{quote(event_id, safe='')}"
        body = event_body(ev, tz_name, with_repeat=False)
        return self._parsed(await self._send("PATCH", url, etag, body))

    async def delete(self, calendar_id: str, event_id: str, etag: str | None) -> None:
        await self._send("DELETE", f"{_cal(calendar_id)}/{quote(event_id, safe='')}", etag)

    @staticmethod
    def _parsed(resp: httpx.Response) -> RemoteEvent:
        ev = parse_event(resp.json())
        if ev is None:
            raise ValueError("Google Calendar answered without the event")
        return ev
