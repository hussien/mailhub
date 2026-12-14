"""An in-process Microsoft Graph calendar (host ``graph.microsoft.com``), calendar paths only:
``/v1.0/me/calendars``, ``/v1.0/me/calendars/{id}/calendarView`` and ``/events``,
``/v1.0/me/calendarView`` and ``/v1.0/me/events/{id}``. Other paths answer 404 so it can be
chained with the Graph mail fake (``tests.fakes.router.Chain``).

Times are kept in UTC and returned as Graph does with ``Prefer: outlook.timezone="UTC"``;
all-day events keep their dates (midnight to midnight). A series is stored as its
occurrences (what ``calendarView`` returns). Writes check ``If-Match`` (412 on a mismatch).
"""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import httpx

PREFIX = "/v1.0/me/"
OCCURRENCES = 6
STEP = {
    "daily": timedelta(days=1),
    "weekly": timedelta(weeks=1),
    "absoluteMonthly": timedelta(days=30),
    "absoluteYearly": timedelta(days=365),
}


def _err(code: int, message: str, err: str = "ErrorItemNotFound") -> httpx.Response:
    return httpx.Response(code, json={"error": {"code": err, "message": message}})


def _fmt(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.0000000")


def _utc(raw: dict[str, Any]) -> datetime:
    value = datetime.fromisoformat(str(raw["dateTime"]).replace("Z", "+00:00"))
    if value.tzinfo is None:
        zone = raw.get("timeZone") or "UTC"
        value = value.replace(tzinfo=UTC if zone == "UTC" else ZoneInfo(zone))
    return value.astimezone(UTC)


class FakeGraphCalendar:
    def __init__(self, owner: str = "owner@example.test") -> None:
        self.owner = owner
        self.calendars: dict[str, dict[str, Any]] = {}
        self.events: dict[str, dict[str, Any]] = {}  # id -> event (with "_cal")
        self._ids = itertools.count(1)
        self._ver = itertools.count(1)
        self.page_size = 500
        self.fail_with: int | None = None
        self.requests: list[httpx.Request] = []
        self.prefer_seen: list[str] = []
        self.add_calendar("cal-main", "Calendar", default=True)

    def add_calendar(
        self, cid: str, name: str, *, default: bool = False, can_edit: bool = True
    ) -> str:
        self.calendars[cid] = {
            "id": cid,
            "name": name,
            "hexColor": "#d13438" if default else "",
            "canEdit": can_edit,
            "isDefaultCalendar": default,
        }
        return cid

    def _touch(self, ev: dict[str, Any]) -> dict[str, Any]:
        v = next(self._ver)
        ev["@odata.etag"] = f'W/"v{v}"'
        ev["changeKey"] = f"v{v}"
        return ev

    def put(
        self,
        cid: str,
        subject: str,
        start: datetime,
        end: datetime,
        *,
        all_day: bool = False,
        **fields: Any,
    ) -> dict[str, Any]:
        """Add an event as if made in Outlook (``start``/``end`` aware; all-day: midnights)."""
        eid = fields.pop("id", None) or f"AAMkEv{next(self._ids):04d}"
        ev: dict[str, Any] = {
            "id": eid,
            "_cal": cid,
            "subject": subject,
            "bodyPreview": fields.pop("preview", ""),
            "body": {"contentType": "html", "content": "<p>x</p>"},
            "location": {"displayName": fields.pop("location", "")},
            "start": {"dateTime": _fmt(start), "timeZone": "UTC"},
            "end": {"dateTime": _fmt(end), "timeZone": "UTC"},
            "isAllDay": all_day,
            "isCancelled": False,
            "iCalUId": f"uid-{eid}",
            "type": "singleInstance",
            "organizer": {"emailAddress": {"address": self.owner}},
            **fields,
        }
        self.events[eid] = self._touch(ev)
        return self._public(ev)

    def change(self, eid: str, **fields: Any) -> dict[str, Any]:
        ev = self.events[eid]
        ev.update(fields)
        return self._public(self._touch(ev))

    def live(self, cid: str = "cal-main") -> list[dict[str, Any]]:
        return [self._public(e) for e in self.events.values() if e["_cal"] == cid]

    @staticmethod
    def _public(ev: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in ev.items() if not k.startswith("_")}

    # -- the API --------------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().split("?")[0]
        if not path.startswith(PREFIX):
            return _err(404, "not a calendar path")
        parts = [unquote(p) for p in path[len(PREFIX) :].split("/")]
        if parts[0] not in ("calendars", "calendarView", "events"):
            return _err(404, "not a calendar path")
        self.requests.append(request)
        self.prefer_seen.append(request.headers.get("Prefer", ""))
        if not request.headers.get("Authorization", "").startswith("Bearer "):
            return _err(401, "no token", "InvalidAuthenticationToken")
        if self.fail_with is not None:
            return _err(self.fail_with, "refused by the fake", "ErrorAccessDenied")
        method = request.method
        if parts == ["calendars"] and method == "GET":
            return httpx.Response(200, json={"value": list(self.calendars.values())})
        if parts[0] == "calendarView" and method == "GET":
            default = next(c for c, v in self.calendars.items() if v["isDefaultCalendar"])
            return self._view(default, request)
        if parts[0] == "calendars" and len(parts) == 3:
            cid = parts[1]
            if cid not in self.calendars:
                return _err(404, "calendar not found")
            if parts[2] == "calendarView" and method == "GET":
                return self._view(cid, request)
            if parts[2] == "events" and method == "POST":
                return self._create(cid, json.loads(request.content))
        if parts[0] == "events" and len(parts) == 2:
            return self._one(parts[1], request)
        return _err(404, "no such calendar path")

    def _view(self, cid: str, request: httpx.Request) -> httpx.Response:
        q = request.url.params
        lo = datetime.fromisoformat(q["startDateTime"].replace("Z", "+00:00"))
        hi = datetime.fromisoformat(q["endDateTime"].replace("Z", "+00:00"))
        items = [
            e
            for e in self.events.values()
            if e["_cal"] == cid and _utc(e["start"]) < hi and _utc(e["end"]) > lo
        ]
        items.sort(key=lambda e: _utc(e["start"]))
        skip = int(q.get("$skip") or 0)
        size = min(int(q.get("$top") or 10), self.page_size)
        body: dict[str, Any] = {"value": [self._public(e) for e in items[skip : skip + size]]}
        if skip + size < len(items):
            nxt = request.url.copy_merge_params({"$skip": str(skip + size)})
            body["@odata.nextLink"] = str(nxt)
        return httpx.Response(200, json=body)

    def _times(self, body: dict[str, Any]) -> tuple[datetime, datetime]:
        return _utc(body["start"]), _utc(body["end"])

    def _create(self, cid: str, body: dict[str, Any]) -> httpx.Response:
        all_day = body.get("isAllDay") is True
        if all_day:  # all-day events keep their dates whatever the zone
            start = datetime.fromisoformat(body["start"]["dateTime"][:10]).replace(tzinfo=UTC)
            end = datetime.fromisoformat(body["end"]["dateTime"][:10]).replace(tzinfo=UTC)
        else:
            start, end = self._times(body)
        extra = {
            "location": body.get("location", {}).get("displayName", ""),
            "body": body.get("body") or {},
            "bodyPreview": (body.get("body") or {}).get("content", "")[:255],
        }
        rec = body.get("recurrence")
        if not rec:
            ev = self.put(cid, body["subject"], start, end, all_day=all_day, **extra)
            return httpx.Response(201, json=ev)
        master_id = f"AAMkSeries{next(self._ids):04d}"
        step = STEP[rec["pattern"]["type"]]
        zone = ZoneInfo(body["start"].get("timeZone") or "UTC")
        for n in range(OCCURRENCES):
            if all_day:
                s, e = start + step * n, end + step * n
            else:  # the same wall time in the event's zone
                s = (start.astimezone(zone).replace(tzinfo=None) + step * n).replace(tzinfo=zone)
                e = s + (end - start)
            self.put(
                cid,
                body["subject"],
                s,
                e,
                all_day=all_day,
                seriesMasterId=master_id,
                type="occurrence",
                **extra,
            )
        master = {
            "id": master_id,
            "subject": body["subject"],
            "start": {"dateTime": _fmt(start), "timeZone": "UTC"},
            "end": {"dateTime": _fmt(end), "timeZone": "UTC"},
            "isAllDay": all_day,
            "type": "seriesMaster",
            "@odata.etag": 'W/"series"',
            "recurrence": rec,
        }
        return httpx.Response(201, json=master)

    def _one(self, eid: str, request: httpx.Request) -> httpx.Response:
        ev = self.events.get(eid)
        if ev is None:
            return _err(404, "The specified object was not found in the store.")
        match = request.headers.get("If-Match")
        if match and match != ev["@odata.etag"]:
            return _err(412, "The change key passed does not match.", "ErrorIrresolvableConflict")
        if request.method == "GET":
            return httpx.Response(200, json=self._public(ev))
        if request.method == "PATCH":
            body = json.loads(request.content)
            if "subject" in body:
                ev["subject"] = body["subject"]
            if "location" in body:
                ev["location"] = body["location"]
            if "body" in body:
                ev["body"] = body["body"]
            if "isAllDay" in body:
                ev["isAllDay"] = body["isAllDay"]
            if "start" in body and "end" in body:
                if ev["isAllDay"]:
                    s = datetime.fromisoformat(body["start"]["dateTime"][:10]).replace(tzinfo=UTC)
                    e = datetime.fromisoformat(body["end"]["dateTime"][:10]).replace(tzinfo=UTC)
                else:
                    s, e = self._times(body)
                ev["start"] = {"dateTime": _fmt(s), "timeZone": "UTC"}
                ev["end"] = {"dateTime": _fmt(e), "timeZone": "UTC"}
            if ev.get("type") == "occurrence":
                ev["type"] = "exception"
            return httpx.Response(200, json=self._public(self._touch(ev)))
        if request.method == "DELETE":
            del self.events[eid]
            return httpx.Response(204)
        return _err(405, "Method not allowed")
