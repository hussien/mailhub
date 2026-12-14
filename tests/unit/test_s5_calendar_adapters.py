"""Google Calendar and Microsoft Graph calendar adapters against in-process fakes (T-CAL-02,
T-CAL-04, T-CAL-06): windowed reads and sync tokens, UTC instants of timed, zoned and all-day
events, writes with time zones and repeats, etag conflicts."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from mailhub.domain.calendar import event_input
from mailhub.domain.errors import AuthExpired, Conflict, NotFound, Rejected
from mailhub.providers.google.calendar import GoogleCalendar
from mailhub.providers.graph.calendar import GraphCalendar
from tests.fakes.calendar_support import StaticTokens
from tests.fakes.google_calendar import FakeGoogleCalendar
from tests.fakes.graph_calendar import FakeGraphCalendar
from tests.fakes.router import Chain, HostRouter

TORONTO = ZoneInfo("America/Toronto")
START = datetime(2026, 1, 1, tzinfo=UTC)
END = datetime(2027, 1, 1, tzinfo=UTC)


def _google(fake: FakeGoogleCalendar) -> GoogleCalendar:
    router = HostRouter({"www.googleapis.com": fake})
    return GoogleCalendar(StaticTokens(), transport=router.transport)


def _graph(fake: FakeGraphCalendar) -> GraphCalendar:
    router = HostRouter({"graph.microsoft.com": fake})
    return GraphCalendar(StaticTokens(), transport=router.transport)


async def test_t_cal_02_google_adapter_window_then_sync_token() -> None:
    fake = FakeGoogleCalendar()
    fake.add_calendar("team@group.example.test", "Team", role="reader")
    fake.put(
        "primary-cal",
        id="zoned",
        summary="Seminar",
        location="  Room   101 ",
        start={"dateTime": "2026-03-10T14:00:00-04:00", "timeZone": "America/Toronto"},
        end={"dateTime": "2026-03-10T15:00:00-04:00", "timeZone": "America/Toronto"},
    )
    fake.put(
        "primary-cal",
        id="holiday",
        summary="Reading week",
        start={"date": "2026-02-16"},
        end={"date": "2026-02-21"},
    )
    fake.put(
        "primary-cal",
        id="old",
        summary="Long ago",
        start={"date": "2025-01-01"},
        end={"date": "2025-01-02"},
    )
    fake.page_size = 1  # pages are followed
    g = _google(fake)
    try:
        cals = await g.calendars()
        assert [(c.id, c.primary, c.writable) for c in cals] == [
            ("primary-cal", True, True),
            ("team@group.example.test", False, False),
        ]
        assert cals[0].color == "#039be5"
        first = await g.events("primary-cal", START, END, None)
        assert first.full and first.cursor
        by_id = {e.id: e for e in first.events}
        assert set(by_id) == {"zoned", "holiday"}  # "old" is outside the window
        zoned = by_id["zoned"]
        assert zoned.start == datetime(2026, 3, 10, 18, 0, tzinfo=UTC) and not zoned.all_day
        assert zoned.location == "Room 101" and zoned.etag
        holiday = by_id["holiday"]
        assert holiday.all_day and holiday.start == datetime(2026, 2, 16, tzinfo=UTC)
        assert holiday.end == datetime(2026, 2, 21, tzinfo=UTC)

        # Later reads send only the sync token and get what changed.
        fake.change("primary-cal", "zoned", summary="Seminar (moved)")
        fake.events["primary-cal"]["holiday"]["status"] = "cancelled"
        fake._touch(fake.events["primary-cal"]["holiday"])
        later = await g.events("primary-cal", START, END, first.cursor)
        assert not later.full and [e.summary for e in later.events] == ["Seminar (moved)"]
        assert later.removed == ["holiday"]
        q = fake.requests[-1].url.params
        assert q["syncToken"] == first.cursor and "timeMin" not in q

        # An expired token (410) reads the whole window again.
        assert later.cursor is not None
        fake.expired_tokens.add(later.cursor)
        again = await g.events("primary-cal", START, END, later.cursor)
        assert again.full and {e.id for e in again.events} == {"zoned"}
    finally:
        await g.close()


async def test_t_cal_04_google_adapter_writes_with_time_zones_and_etags() -> None:
    fake = FakeGoogleCalendar()
    g = _google(fake)
    try:
        ev = event_input(
            summary="Defence",
            start="2026-03-09T10:00",  # the day after daylight saving starts
            end="2026-03-09T12:00",
            all_day=False,
            location="EV 2.260",
            local=TORONTO,
        )
        made = await g.create("primary-cal", ev, "America/Toronto")
        assert made.start == datetime(2026, 3, 9, 14, 0, tzinfo=UTC)
        sent = fake.live()[0]
        assert sent["start"] == {
            "dateTime": "2026-03-09T10:00:00-04:00",
            "timeZone": "America/Toronto",
        }
        day = event_input(
            summary="Holiday", start="2026-04-03", end="2026-04-03", all_day=True, local=TORONTO
        )
        made_day = await g.create("primary-cal", day, "America/Toronto")
        assert made_day.all_day and made_day.start == datetime(2026, 4, 3, tzinfo=UTC)
        assert fake.events["primary-cal"][made_day.id]["end"] == {"date": "2026-04-04"}

        moved = event_input(
            summary="Defence", start="2026-03-09T13:00", end="2026-03-09T15:00",
            all_day=False, local=TORONTO,
        )  # fmt: skip
        changed = await g.update("primary-cal", made.id, made.etag, moved, "America/Toronto")
        assert changed.start == datetime(2026, 3, 9, 17, 0, tzinfo=UTC)
        assert changed.etag != made.etag
        assert fake.requests[-1].headers["If-Match"] == made.etag
        # The old version's etag no longer matches: a conflict.
        with pytest.raises(Conflict, match="changed in Google Calendar"):
            await g.update("primary-cal", made.id, made.etag, moved, "America/Toronto")
        with pytest.raises(Conflict):
            await g.delete("primary-cal", made.id, made.etag)
        await g.delete("primary-cal", made.id, changed.etag)
        with pytest.raises(NotFound):  # 410: already deleted
            await g.delete("primary-cal", made.id, None)

        weekly = event_input(
            summary="Lab", start="2026-03-04T09:00", end="2026-03-04T10:00",
            all_day=False, repeat="weekly", local=TORONTO,
        )  # fmt: skip
        await g.create("primary-cal", weekly, "America/Toronto")
        body = fake.requests[-1].read()
        assert b'"recurrence":["RRULE:FREQ=WEEKLY"]' in body.replace(b" ", b"")
        labs = sorted((e for e in fake.live() if e["summary"] == "Lab"), key=lambda e: e["id"])
        assert len(labs) == 6 and all(e.get("recurringEventId") for e in labs)
    finally:
        await g.close()


async def test_t_cal_07_google_adapter_errors() -> None:
    fake = FakeGoogleCalendar()
    g = _google(fake)
    try:
        fake.fail_with = 403
        with pytest.raises(Rejected):
            await g.calendars()
        fake.fail_with = 401  # refused twice, even after a refresh: sign in again
        with pytest.raises(AuthExpired):
            await g.calendars()
    finally:
        await g.close()


async def test_t_cal_02_graph_adapter_calendar_view_in_utc() -> None:
    fake = FakeGraphCalendar()
    fake.add_calendar("cal-shared", "Shared", can_edit=False)
    fake.put(
        "cal-main",
        "Faculty council",
        datetime(2026, 3, 4, 15, 0, tzinfo=UTC),
        datetime(2026, 3, 4, 16, 30, tzinfo=UTC),
        location="EV 2.260",
        preview="Agenda attached",
    )
    fake.put(
        "cal-main",
        "Spring break",
        datetime(2026, 3, 9, tzinfo=UTC),
        datetime(2026, 3, 14, tzinfo=UTC),
        all_day=True,
    )
    fake.page_size = 1
    gr = _graph(fake)
    try:
        cals = await gr.calendars()
        assert [(c.id, c.primary, c.writable) for c in cals] == [
            ("cal-main", True, True),
            ("cal-shared", False, False),
        ]
        got = await gr.events("cal-main", START, END, None)
        assert got.full and got.cursor is None and len(got.events) == 2
        council, brk = got.events
        assert council.start == datetime(2026, 3, 4, 15, 0, tzinfo=UTC)
        assert council.description == "Agenda attached" and council.location == "EV 2.260"
        assert brk.all_day and brk.end == datetime(2026, 3, 14, tzinfo=UTC)
        assert all(p == 'outlook.timezone="UTC"' for p in fake.prefer_seen)
    finally:
        await gr.close()


async def test_t_cal_04_graph_adapter_writes_with_time_zones_and_etags() -> None:
    fake = FakeGraphCalendar()
    gr = _graph(fake)
    try:
        ev = event_input(
            summary="Defence", start="2026-01-07T10:00", end="2026-01-07T11:30",
            all_day=False, local=TORONTO,
        )  # fmt: skip
        made = await gr.create("cal-main", ev, "America/Toronto")
        assert made.start == datetime(2026, 1, 7, 15, 0, tzinfo=UTC)
        sent = fake.requests[-1].read()
        assert b'"dateTime":"2026-01-07T10:00:00"' in sent.replace(b" ", b"")
        assert b'"timeZone":"America/Toronto"' in sent.replace(b" ", b"")
        changed = await gr.update("cal-main", made.id, made.etag, ev, "America/Toronto")
        assert changed.etag != made.etag
        with pytest.raises(Conflict, match="changed in Outlook"):
            await gr.update("cal-main", made.id, made.etag, ev, "America/Toronto")
        await gr.delete("cal-main", made.id, changed.etag)
        assert fake.live() == []
        weekly = event_input(
            summary="Lab", start="2026-03-04T09:00", end="2026-03-04T10:00",
            all_day=False, repeat="weekly", local=TORONTO,
        )  # fmt: skip
        await gr.create("cal-main", weekly, "America/Toronto")
        assert b'"daysOfWeek":["wednesday"]' in fake.requests[-1].read().replace(b" ", b"")
        labs = fake.live()
        assert len(labs) == 6
        # The same local time across daylight saving (March 8): 14:00 UTC, then 13:00 UTC.
        starts = sorted(e["start"]["dateTime"][:16] for e in labs)
        assert starts[0] == "2026-03-04T14:00" and starts[1] == "2026-03-11T13:00"
    finally:
        await gr.close()


def test_t_cal_02_chain_serves_mail_and_calendar_on_one_host() -> None:
    import httpx

    class MailFake:
        def handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/v1.0/me/messages"):
                return httpx.Response(200, json={"value": []})
            return httpx.Response(404, json={"error": {"code": "x"}})

    router = HostRouter({"graph.microsoft.com": Chain(MailFake(), FakeGraphCalendar())})
    with httpx.Client(transport=router.sync_transport) as c:
        auth = {"Authorization": "Bearer t"}
        assert c.get("https://graph.microsoft.com/v1.0/me/messages", headers=auth).json() == {
            "value": []
        }
        cals = c.get("https://graph.microsoft.com/v1.0/me/calendars", headers=auth).json()
        assert cals["value"][0]["id"] == "cal-main"
        assert c.get("https://graph.microsoft.com/v1.0/me/other", headers=auth).status_code == 404
