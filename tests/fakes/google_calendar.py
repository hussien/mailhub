"""An in-process Google Calendar API v3 (host ``www.googleapis.com``, ``/calendar/v3/...``):
calendar list, events with ``singleEvents=true`` (windowed reads and sync tokens, deleted
events as ``status: cancelled``), insert, patch and delete with ``If-Match`` etags (412 on a
mismatch). A series is stored as its occurrences (what ``singleEvents=true`` returns).

Only fake data: no real ids or addresses.
"""

from __future__ import annotations

import itertools
import json
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import httpx

PREFIX = "/calendar/v3/"
STEP = {
    "DAILY": timedelta(days=1),
    "WEEKLY": timedelta(weeks=1),
    "MONTHLY": timedelta(days=30),
    "YEARLY": timedelta(days=365),
}
OCCURRENCES = 6  # a new series gets this many occurrences in the fake


def _err(code: int, message: str, reason: str = "") -> httpx.Response:
    body: dict[str, Any] = {"error": {"code": code, "message": message}}
    if reason:
        body["error"]["errors"] = [{"reason": reason, "message": message}]
    return httpx.Response(code, json=body)


def _instant(raw: dict[str, Any]) -> datetime:
    if "date" in raw:
        return datetime.combine(date.fromisoformat(raw["date"]), datetime.min.time(), UTC)
    value = datetime.fromisoformat(str(raw["dateTime"]).replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo(raw.get("timeZone") or "UTC"))
    return value.astimezone(UTC)


def _shift(raw: dict[str, Any], by: timedelta) -> dict[str, Any]:
    if "date" in raw:
        return {"date": (date.fromisoformat(raw["date"]) + by).isoformat()}
    zone = ZoneInfo(raw.get("timeZone") or "UTC")
    local = datetime.fromisoformat(str(raw["dateTime"]).replace("Z", "+00:00")).astimezone(zone)
    moved = (local.replace(tzinfo=None) + by).replace(tzinfo=zone)  # same wall time
    return {"dateTime": moved.isoformat(), "timeZone": raw.get("timeZone") or "UTC"}


class FakeGoogleCalendar:
    def __init__(self, owner: str = "owner@example.test") -> None:
        self.owner = owner
        self.calendars: dict[str, dict[str, Any]] = {}
        self.events: dict[str, dict[str, dict[str, Any]]] = {}
        self._seq = itertools.count(1)
        self._ids = itertools.count(1)
        self.seq = 0
        self.page_size = 2500
        self.expired_tokens: set[str] = set()
        self.fail_with: int | None = None  # answer every request with this status
        self.requests: list[httpx.Request] = []
        self.add_calendar("primary-cal", "Main", primary=True, color="#039be5")

    # -- setting up -----------------------------------------------------------------------------

    def add_calendar(
        self,
        cid: str,
        name: str,
        *,
        primary: bool = False,
        role: str = "owner",
        color: str = "#33b679",
    ) -> str:
        self.calendars[cid] = {
            "kind": "calendar#calendarListEntry",
            "id": cid,
            "summary": name,
            "backgroundColor": color,
            "accessRole": role,
            "primary": primary,
        }
        self.events.setdefault(cid, {})
        return cid

    def _touch(self, ev: dict[str, Any]) -> dict[str, Any]:
        self.seq = next(self._seq)
        ev["_seq"] = self.seq
        ev["etag"] = f'"{self.seq:016d}"'
        ev["updated"] = datetime.now(UTC).isoformat()
        return ev

    def put(self, cid: str, **fields: Any) -> dict[str, Any]:
        """Add an event as if made in Google Calendar (fields as the API's resource)."""
        eid = fields.pop("id", None) or f"ev{next(self._ids):04d}"
        ev = {
            "kind": "calendar#event",
            "id": eid,
            "status": "confirmed",
            "iCalUID": f"{eid}@google.test",
            "organizer": {"email": self.owner},
            **fields,
        }
        self.events[cid][eid] = self._touch(ev)
        return self._public(ev)

    def change(self, cid: str, eid: str, **fields: Any) -> dict[str, Any]:
        """Change an event as if in Google Calendar (a new etag)."""
        ev = self.events[cid][eid]
        ev.update(fields)
        return self._public(self._touch(ev))

    def live(self, cid: str = "primary-cal") -> list[dict[str, Any]]:
        return [
            self._public(e) for e in self.events[cid].values() if e.get("status") != "cancelled"
        ]

    @staticmethod
    def _public(ev: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in ev.items() if not k.startswith("_")}

    # -- the API --------------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.raw_path.decode().split("?")[0]
        if not path.startswith(PREFIX):
            return _err(404, "Not Found")
        if not request.headers.get("Authorization", "").startswith("Bearer "):
            return _err(401, "Login Required")
        if self.fail_with is not None:
            reason = "insufficientPermissions" if self.fail_with == 403 else ""
            return _err(self.fail_with, "refused by the fake", reason)
        parts = [unquote(p) for p in path[len(PREFIX) :].split("/")]
        method = request.method
        if parts == ["users", "me", "calendarList"] and method == "GET":
            return httpx.Response(200, json={"items": list(self.calendars.values())})
        if len(parts) >= 3 and parts[0] == "calendars" and parts[2] == "events":
            cid = parts[1]
            if cid not in self.calendars:
                return _err(404, "Not Found")
            if len(parts) == 3 and method == "GET":
                return self._list(cid, request)
            if len(parts) == 3 and method == "POST":
                return self._insert(cid, json.loads(request.content))
            if len(parts) == 4:
                return self._one(cid, parts[3], request)
        return _err(404, "Not Found")

    def _list(self, cid: str, request: httpx.Request) -> httpx.Response:
        q = request.url.params
        if q.get("singleEvents") != "true":
            return _err(400, "the fake only answers singleEvents=true")
        items = sorted(self.events[cid].values(), key=lambda e: e["_seq"])
        token = q.get("syncToken")
        if token:
            if token in self.expired_tokens or not token.startswith("sync-"):
                return _err(410, "Sync token is no longer valid, a full sync is required.")
            since = int(token[5:])
            items = [e for e in items if e["_seq"] > since]
        else:
            lo = datetime.fromisoformat(q["timeMin"].replace("Z", "+00:00"))
            hi = datetime.fromisoformat(q["timeMax"].replace("Z", "+00:00"))
            items = [
                e
                for e in items
                if e.get("status") != "cancelled"
                and _instant(e["start"]) < hi
                and _instant(e["end"]) > lo
            ]
        offset = int(q.get("pageToken") or 0)
        size = min(int(q.get("maxResults") or 250), self.page_size)
        page = items[offset : offset + size]
        body: dict[str, Any] = {"kind": "calendar#events", "items": [self._public(e) for e in page]}
        if offset + size < len(items):
            body["nextPageToken"] = str(offset + size)
        else:
            body["nextSyncToken"] = f"sync-{self.seq}"
        return httpx.Response(200, json=body)

    def _insert(self, cid: str, body: dict[str, Any]) -> httpx.Response:
        if "start" not in body or "end" not in body:
            return _err(400, "Missing time")
        recurrence = body.pop("recurrence", None)
        master = self.put(cid, **body)
        if recurrence:
            # Stored as its occurrences; the master itself is not listed with singleEvents.
            del self.events[cid][master["id"]]
            freq = recurrence[0].split("FREQ=")[1].split(";")[0]
            for n in range(OCCURRENCES):
                start = _shift(body["start"], STEP[freq] * n)
                when = _instant(start).strftime("%Y%m%dT%H%M%SZ")
                self.put(
                    cid,
                    **{
                        **body,
                        "id": f"{master['id']}_{when}",
                        "start": start,
                        "end": _shift(body["end"], STEP[freq] * n),
                        "recurringEventId": master["id"],
                        "iCalUID": master["iCalUID"],
                    },
                )
            master["recurrence"] = recurrence
        return httpx.Response(200, json=master)

    def _one(self, cid: str, eid: str, request: httpx.Request) -> httpx.Response:
        ev = self.events[cid].get(eid)
        if ev is None:
            return _err(404, "Not Found")
        if ev.get("status") == "cancelled":
            return _err(410, "Resource has been deleted")
        match = request.headers.get("If-Match")
        if request.method in ("PATCH", "PUT", "DELETE") and match and match != ev["etag"]:
            return _err(412, "Precondition Failed", "conditionNotMet")
        if request.method == "GET":
            return httpx.Response(200, json=self._public(ev))
        if request.method == "PATCH":
            body = json.loads(request.content)
            body.pop("recurrence", None)
            ev.update(body)
            return httpx.Response(200, json=self._public(self._touch(ev)))
        if request.method == "DELETE":
            ev["status"] = "cancelled"
            self._touch(ev)
            return httpx.Response(204)
        return _err(405, "Method not allowed")
