"""Google and Microsoft calendars through their APIs, in the service and the web pages
(T-CAL-02..08): discovered when the account is added, the main calendar shown and others
toggled, merged with every other calendar, events added, changed and deleted with time zones,
one occurrence of a series changed, etag conflicts reported, errors shown on the calendar,
and the iCal-link workaround replaced.

Accounts are made directly in the database and given a fake token source (the sign-in flows
are the Gmail and Graph groups' work); every API call goes to the in-process fakes.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from mailhub.domain.calendar import event_input
from mailhub.domain.errors import AuthExpired, Conflict
from mailhub.domain.scope import AccountScope
from mailhub.storage.models import AccountKind, Calendar, CalendarEvent, CalendarSource
from tests.fakes.calendar_support import StaticTokens, add_api_account, use_fake_tokens
from tests.fakes.google_calendar import FakeGoogleCalendar
from tests.fakes.graph_calendar import FakeGraphCalendar
from tests.fakes.router import Chain, HostRouter

pytestmark = pytest.mark.integration

TORONTO = ZoneInfo("America/Toronto")


class Api:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.svc = app.state.mh.calendar
        self.svc.tz = TORONTO
        self.google = FakeGoogleCalendar()
        self.graph = FakeGraphCalendar()
        self.router = HostRouter(
            {"www.googleapis.com": self.google, "graph.microsoft.com": Chain(self.graph)}
        )
        app.state.mh.api.transport = self.router.transport
        self.tokens = StaticTokens()
        use_fake_tokens(app, self.tokens)

    def account(self, kind: AccountKind, email: str, name: str = "") -> int:
        mh = self.app.state.mh
        return add_api_account(mh.sessions, mh.secrets, kind, email, name)

    def run(self, coro: Any) -> Any:
        return asyncio.run(coro)

    def calendars(self, account_id: int | None = None) -> list[Calendar]:
        with self.app.state.mh.sessions() as s:
            q = select(Calendar).order_by(Calendar.id)
            if account_id is not None:
                q = q.where(Calendar.account_id == account_id)
            out = list(s.scalars(q))
            s.expunge_all()
            return out

    def events(self, calendar_id: int) -> list[CalendarEvent]:
        with self.app.state.mh.sessions() as s:
            out = list(
                s.scalars(
                    select(CalendarEvent)
                    .where(CalendarEvent.calendar_id == calendar_id)
                    .order_by(CalendarEvent.start)
                )
            )
            s.expunge_all()
            return out


def _toronto(day: str, start: str, end: str, **kw: Any) -> Any:
    return event_input(
        start=f"{day}T{start}", end=f"{day}T{end}", all_day=False, local=TORONTO, **kw
    )


def _form(**fields: str) -> dict[str, str]:
    return {
        "summary": "Thesis meeting",
        "start_date": "2026-03-11",
        "start_time": "10:00",
        "end_date": "2026-03-11",
        "end_time": "11:30",
        "location": "",
        "description": "",
        "repeat": "",
        **fields,
    }


def test_t_cal_03_new_google_account_lists_its_calendars(app: Any, browser: TestClient) -> None:
    api = Api(app)
    api.google.add_calendar("family@group.example.test", "Family", color="#7986cb")
    api.google.put(
        "primary-cal",
        summary="Faculty meeting",
        start={"dateTime": "2026-03-04T10:00:00-05:00", "timeZone": "America/Toronto"},
        end={"dateTime": "2026-03-04T11:00:00-05:00", "timeZone": "America/Toronto"},
    )
    api.google.put(
        "family@group.example.test",
        summary="Birthday",
        start={"date": "2026-03-06"},
        end={"date": "2026-03-07"},
    )
    # Added through AccountService (the Gmail group's sign-in ends there): it publishes
    # account.added and the calendar lists the account's calendars and reads the shown ones.
    gid = api.run(_add_through_accounts(app))
    assert "account.added" in app.state.mh.bus.kinds()
    main, family = api.calendars(gid)
    assert (main.source, main.remote_id, main.shown, main.is_primary, main.can_write) == (
        CalendarSource.GOOGLE,
        "primary-cal",
        True,
        True,
        True,
    )
    assert family.name == "Family" and not family.shown and family.color == "#7986cb"
    (meeting,) = api.events(main.id)
    assert meeting.start == datetime(2026, 3, 4, 15, 0, tzinfo=UTC) and meeting.etag
    assert api.events(family.id) == []  # not read until shown

    side = browser.get("/ui/calendar/sidebar").text
    assert "Main" in side and "Google · main" in side and "Family" in side
    month = browser.get("/ui/calendar/view?view=month&date=2026-03-15").text
    assert "Faculty meeting" in month and "Birthday" not in month
    # Turning a calendar on reads it at once; off hides it again (T-CAL-03 toggles).
    browser.post(f"/ui/calendar/calendars/{family.id}/shown", data={"shown": "1"})
    assert "Birthday" in browser.get("/ui/calendar/view?view=month&date=2026-03-15").text
    browser.post(f"/ui/calendar/calendars/{main.id}/shown", data={"shown": "0"})
    month = browser.get("/ui/calendar/view?view=month&date=2026-03-15").text
    assert "Faculty meeting" not in month and "Birthday" in month
    # Out of the account filter, its calendars are out too.
    assert (
        api.svc.occurrences(
            AccountScope.of(gid + 100),
            datetime(2026, 3, 1, tzinfo=UTC),
            datetime(2026, 4, 1, tzinfo=UTC),
        )
        == []
    )


async def _add_through_accounts(app: Any) -> int:
    accounts = app.state.mh.accounts
    accounts.api_tester = None  # the Gmail group's sign-in test is not part of this test
    added = await accounts.add_api_account(
        AccountKind.GMAIL,
        "me@example.test",
        {},
        '{"refresh_token": "fake"}',
        display_name="Personal",
        start_sync=False,
    )
    await asyncio.gather(*list(app.state.mh.calendar._tasks))
    return int(added.id)


def test_t_cal_03_merged_view_google_graph_and_own(app: Any, browser: TestClient) -> None:
    api = Api(app)
    api.google.put(
        "primary-cal",
        summary="Google event",
        start={"dateTime": "2026-03-10T09:00:00-04:00"},
        end={"dateTime": "2026-03-10T10:00:00-04:00"},
    )
    api.graph.put(
        "cal-main",
        "Outlook event",
        datetime(2026, 3, 10, 14, 0, tzinfo=UTC),
        datetime(2026, 3, 10, 15, 0, tzinfo=UTC),
    )
    api.graph.put(
        "cal-main",
        "Spring break",
        datetime(2026, 3, 9, tzinfo=UTC),
        datetime(2026, 3, 14, tzinfo=UTC),
        all_day=True,
    )
    api.account(AccountKind.GMAIL, "me@example.test")
    api.account(AccountKind.GRAPH, "me@uni.example.test", "University")
    local = api.svc.ensure_local()
    api.svc.add(local, _toronto("2026-03-10", "12:00", "13:00", summary="Own event"))
    html = browser.get("/ui/calendar?view=week&date=2026-03-10").text  # lists and reads them
    for summary in ("Google event", "Outlook event", "Own event", "Spring break"):
        assert summary in html, summary
    occ = api.svc.occurrences(
        AccountScope.all(),
        datetime(2026, 3, 10, 4, 0, tzinfo=UTC),
        datetime(2026, 3, 11, 4, 0, tzinfo=UTC),
    )
    timed = [(o.summary, o.start) for o in occ if not o.all_day]
    assert timed == [
        ("Google event", datetime(2026, 3, 10, 13, 0, tzinfo=UTC)),
        ("Outlook event", datetime(2026, 3, 10, 14, 0, tzinfo=UTC)),
        ("Own event", datetime(2026, 3, 10, 16, 0, tzinfo=UTC)),
    ]
    brk = next(o for o in occ if o.summary == "Spring break")
    assert brk.all_day and brk.start == datetime(2026, 3, 9, tzinfo=UTC)
    # A second page open within 30 minutes does not call the APIs again.
    before = len(api.router.calls)
    browser.get("/ui/calendar?view=week&date=2026-03-10")
    assert len(api.router.calls) == before
    # Refresh reads them again; the Google calendar only asks for changes (sync token).
    r = browser.post("/ui/calendar/refresh")
    assert "Updated 2 Google or Microsoft calendars" in r.text
    google_reads = [req for req in api.google.requests if req.url.path.endswith("/events")]
    assert "syncToken" in google_reads[-1].url.params


def test_t_cal_04_add_edit_delete_in_google_with_time_zones(app: Any, browser: TestClient) -> None:
    api = Api(app)
    gid = api.account(AccountKind.GMAIL, "me@example.test", "Personal")
    api.run(api.svc.discover(gid))
    (main,) = api.calendars(gid)
    form = browser.get("/ui/calendar/new?start=2026-03-11T10:00").text
    assert f'value="cal:{main.id}"' in form and "Main · Personal" in form
    assert f'value="google:{gid}"' not in form  # no more Google's own form for it

    r = browser.post("/ui/calendar/events", data=_form(target=f"cal:{main.id}", location="Lab"))
    assert r.status_code == 200 and "Saved “Thesis meeting”" in r.text
    (sent,) = api.google.live()
    # 10:00 in Toronto on March 11 (EDT) is 14:00 UTC; sent with its zone.
    assert sent["start"] == {"dateTime": "2026-03-11T10:00:00-04:00", "timeZone": "America/Toronto"}
    (ev,) = api.events(main.id)
    assert ev.remote_id == sent["id"] and ev.etag == sent["etag"] and ev.uid == sent["id"]
    assert ev.start == datetime(2026, 3, 11, 14, 0, tzinfo=UTC) and ev.location == "Lab"
    detail = browser.get(f"/ui/calendar/events/{ev.id}").text
    assert "Google calendar" in detail and "Edit" in detail

    data = _form(summary="Thesis meeting (Anna)", start_time="13:00", end_time="14:00")
    assert browser.post(f"/ui/calendar/events/{ev.id}", data=data).status_code == 200
    (sent,) = api.google.live()
    assert sent["summary"] == "Thesis meeting (Anna)"
    assert api.google.requests[-1].headers["If-Match"] == ev.etag
    (ev2,) = api.events(main.id)
    assert ev2.start == datetime(2026, 3, 11, 17, 0, tzinfo=UTC) and ev2.etag == sent["etag"]

    # An all-day event keeps its dates.
    browser.post(
        "/ui/calendar/events",
        data=_form(summary="Holiday", all_day="1", start_date="2026-04-03",
                   end_date="2026-04-03", target=f"cal:{main.id}"),
    )  # fmt: skip
    holiday = next(e for e in api.google.live() if e["summary"] == "Holiday")
    assert holiday["start"] == {"date": "2026-04-03"} and holiday["end"] == {"date": "2026-04-04"}

    r = browser.post(f"/ui/calendar/events/{ev.id}/delete")
    assert "Deleted" in r.text
    assert [e["summary"] for e in api.google.live()] == ["Holiday"]
    assert [e.summary for e in api.events(main.id)] == ["Holiday"]


def test_t_cal_04_add_and_edit_in_graph(app: Any, browser: TestClient) -> None:
    api = Api(app)
    oid = api.account(AccountKind.GRAPH, "me@uni.example.test", "University")
    api.run(api.svc.discover(oid))
    (main,) = api.calendars(oid)
    assert main.source is CalendarSource.GRAPH and main.writable
    r = browser.post("/ui/calendar/events", data=_form(target=f"cal:{main.id}"))
    assert "Saved" in r.text
    (sent,) = api.graph.live()
    assert sent["start"] == {"dateTime": "2026-03-11T14:00:00.0000000", "timeZone": "UTC"}
    (ev,) = api.events(main.id)
    assert ev.start == datetime(2026, 3, 11, 14, 0, tzinfo=UTC)
    browser.post(f"/ui/calendar/events/{ev.id}", data=_form(summary="Moved", start_time="15:00",
                                                           end_time="16:00"))  # fmt: skip
    (sent,) = api.graph.live()
    assert sent["subject"] == "Moved" and sent["start"]["dateTime"].startswith("2026-03-11T19:00")
    browser.post(f"/ui/calendar/events/{ev.id}/delete")
    assert api.graph.live() == [] and api.events(main.id) == []


def test_t_cal_05_repeating_api_event_changes_one_occurrence(app: Any, browser: TestClient) -> None:
    api = Api(app)
    gid = api.account(AccountKind.GMAIL, "me@example.test")
    api.run(api.svc.discover(gid))
    (main,) = api.calendars(gid)
    r = browser.post(
        "/ui/calendar/events",
        data=_form(summary="Group meeting", start_date="2026-03-04", end_date="2026-03-04",
                   repeat="weekly", target=f"cal:{main.id}"),
    )  # fmt: skip
    assert "Saved" in r.text
    rows = api.events(main.id)
    assert len(rows) == 6 and all(e.series_id for e in rows)
    # Same local time through daylight saving (March 8): 15:00 UTC, then 14:00 UTC.
    assert rows[0].start.hour == 15 and rows[1].start.hour == 14
    second = rows[1]
    edit = browser.get(f"/ui/calendar/events/{second.id}/edit").text
    assert "this occurrence only" in edit and 'name="repeat"' not in edit
    browser.post(
        f"/ui/calendar/events/{second.id}",
        data=_form(summary="Group meeting (room 2)", start_date="2026-03-11",
                   end_date="2026-03-11"),
    )  # fmt: skip
    summaries = [e["summary"] for e in sorted(api.google.live(), key=lambda e: e["id"])]
    assert summaries.count("Group meeting (room 2)") == 1 and summaries.count("Group meeting") == 5
    browser.post(f"/ui/calendar/events/{rows[2].id}/delete")
    assert len(api.google.live()) == 5 and len(api.events(main.id)) == 5


def test_t_cal_06_etag_conflict_reported_and_latest_shown(app: Any, browser: TestClient) -> None:
    api = Api(app)
    api.google.put(
        "primary-cal",
        id="shared",
        summary="Budget review",
        start={"dateTime": "2026-03-12T15:00:00Z"},
        end={"dateTime": "2026-03-12T16:00:00Z"},
    )
    gid = api.account(AccountKind.GMAIL, "me@example.test")
    api.run(api.svc.discover(gid))
    (main,) = api.calendars(gid)
    (ev,) = api.events(main.id)
    # Someone changes it in Google Calendar after MailHub read it.
    api.google.change("primary-cal", "shared", summary="Budget review (moved to Friday)")
    r = browser.post(
        f"/ui/calendar/events/{ev.id}",
        data=_form(summary="Budget review with Ana", start_date="2026-03-12",
                   end_date="2026-03-12", start_time="11:00", end_time="12:00"),
    )  # fmt: skip
    assert r.status_code == 200
    assert "changed in Google Calendar since MailHub last read it" in r.text
    assert "check it and make your change again" in r.text
    assert 'value="Budget review (moved to Friday)"' in r.text  # the latest, ready to edit
    (remote,) = api.google.live()
    assert remote["summary"] == "Budget review (moved to Friday)"  # nothing overwritten
    (row,) = api.events(main.id)
    assert row.summary == "Budget review (moved to Friday)" and row.etag == remote["etag"]
    # With the latest version read, the change goes through.
    browser.post(f"/ui/calendar/events/{ev.id}", data=_form(summary="Budget review with Ana",
                 start_date="2026-03-12", end_date="2026-03-12"))  # fmt: skip
    assert api.google.live()[0]["summary"] == "Budget review with Ana"

    # A conflicting delete keeps the event and says so.
    api.google.change("primary-cal", "shared", location="Room 4")
    r = browser.post(f"/ui/calendar/events/{ev.id}/delete")
    assert "changed in Google Calendar" in r.text and len(api.google.live()) == 1
    (row,) = api.events(main.id)
    assert not row.cancelled and row.location == "Room 4"

    # In the service: the error is a Conflict (HTTP 409 in the API) and the local change
    # is put back.
    api.google.change("primary-cal", "shared", summary="Third version")
    with pytest.raises(Conflict):
        api.run(api.svc.update_event(ev.id, _toronto("2026-03-13", "09:00", "10:00",
                                                     summary="Mine")))  # fmt: skip
    assert api.events(main.id)[0].summary == "Third version"


def test_t_cal_07_api_calendar_errors_shown(app: Any, browser: TestClient) -> None:
    api = Api(app)
    gid = api.account(AccountKind.GMAIL, "me@example.test", "Personal")
    oid = api.account(AccountKind.GRAPH, "me@uni.example.test", "University")
    api.graph.fail_with = 403
    api.run(api.svc.discover(gid))
    api.run(api.svc.discover(oid))
    side = browser.get("/ui/calendar/sidebar").text
    assert "University: Microsoft did not let MailHub read this calendar" in side
    assert "allow calendar access" in side
    # The sign-in expired: the calendar says to sign in again, its events stay.
    api.google.put(
        "primary-cal",
        summary="Kept",
        start={"date": "2026-03-20"},
        end={"date": "2026-03-21"},
    )
    browser.post("/ui/calendar/refresh")
    (main,) = api.calendars(gid)
    assert [e.summary for e in api.events(main.id)] == ["Kept"]
    api.tokens.expired = True
    browser.post("/ui/calendar/refresh")
    side = browser.get("/ui/calendar/sidebar").text
    assert "Sign in with Google again to read this calendar." in side
    assert [e.summary for e in api.events(main.id)] == ["Kept"]
    # A save while signed out is refused clearly, and nothing is left behind.
    r = browser.post("/ui/calendar/events", data=_form(target=f"cal:{main.id}"))
    assert "Sign in with Google again to change this calendar." in r.text
    assert [e.summary for e in api.events(main.id)] == ["Kept"]
    with pytest.raises(AuthExpired):
        api.run(api.svc.add_event(main.id, _toronto("2026-03-11", "09:00", "10:00",
                                                     summary="x")))  # fmt: skip
    # Signed in again: the next refresh clears the message.
    api.tokens.expired = False
    api.graph.fail_with = None
    browser.post("/ui/calendar/refresh")
    side = browser.get("/ui/calendar/sidebar").text
    assert "Sign in with Google again" not in side and "did not let MailHub" not in side
    # A read-only API calendar cannot be changed.
    api.google.add_calendar("holidays@group.example.test", "Holidays", role="reader")
    api.run(api.svc.discover(gid))
    hol = next(c for c in api.calendars(gid) if c.name == "Holidays")
    assert not hol.writable
    form = browser.get("/ui/calendar/new").text
    assert f'value="cal:{hol.id}"' not in form


def test_t_cal_08_ical_link_superseded_by_google_api(app: Any, browser: TestClient) -> None:
    api = Api(app)
    gid = api.account(AccountKind.GMAIL, "me@example.test", "Personal")
    oid = api.account(AccountKind.GRAPH, "me@uni.example.test", "University")
    feed = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//T//EN\r\nBEGIN:VEVENT\r\nUID:x@google.test\r\n"
        "SUMMARY:Dentist\r\nDTSTART:20260305T150000Z\r\nDTEND:20260305T160000Z\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    async def fetch(url: str) -> str:
        return feed

    api.svc._fetch = fetch
    ics = api.run(api.svc.add_feed("https://calendar.example.test/private/basic.ics", "Gmail",
                                   gid))  # fmt: skip
    api.google.put(
        "primary-cal",
        summary="Dentist",
        start={"dateTime": "2026-03-05T15:00:00Z"},
        end={"dateTime": "2026-03-05T16:00:00Z"},
    )
    month = browser.get("/ui/calendar/view?view=month&date=2026-03-15").text
    assert month.count(">Dentist<") == 1  # from the link, before Google sign-in
    browser.get("/ui/calendar")  # lists the Google calendars
    month = browser.get("/ui/calendar/view?view=month&date=2026-03-15").text
    assert month.count(">Dentist<") == 1  # now from Google only: the link is hidden
    link = next(c for c in api.calendars(gid) if c.id == ics)
    assert not link.shown
    side = browser.get("/ui/calendar/sidebar").text
    assert "Now read directly from Google. Remove the iCal link?" in side
    assert f'hx-post="/ui/calendar/calendars/{ics}/remove"' in side
    # The Graph account's calendar does not touch the Google link.
    assert side.count("Now read directly from") == 1
    assert browser.post(f"/ui/calendar/calendars/{ics}/remove").status_code == 204
    assert all(c.source is not CalendarSource.ICS for c in api.calendars())
    assert oid  # (a Graph account was listed too)
    assert "Now read directly" not in browser.get("/ui/calendar/sidebar").text


def test_t_cal_02_window_moves_and_removed_calendars_go(app: Any) -> None:
    api = Api(app)
    gid = api.account(AccountKind.GMAIL, "me@example.test")
    api.google.add_calendar("team@group.example.test", "Team")
    api.run(api.svc.discover(gid))
    team = next(c for c in api.calendars(gid) if c.name == "Team")
    api.run(api.svc.show(team.id, True))
    reads = [r for r in api.google.requests if r.url.path.endswith("/events")]
    assert "timeMin" in reads[-1].url.params  # first read: the window
    api.run(api.svc.refresh_remote(team.id))
    reads = [r for r in api.google.requests if r.url.path.endswith("/events")]
    assert "syncToken" in reads[-1].url.params  # then only changes
    app.state.mh.clock.advance(timedelta(days=8))  # the window moved a week: read it whole
    api.run(api.svc.refresh_remote(team.id))
    reads = [r for r in api.google.requests if r.url.path.endswith("/events")]
    assert "timeMin" in reads[-1].url.params
    # A calendar removed in Google is removed here, with its events.
    del api.google.calendars["team@group.example.test"]
    api.run(api.svc.discover(gid))
    assert [c.name for c in api.calendars(gid)] == ["Main"]
