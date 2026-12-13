"""Outlook on the web calendars end to end: the desktop window's hidden page reads the fake
Outlook's calendar, the unified calendar shows it, and a new event opens Outlook's own
filled-in form in the account's page (T-CAL-20..21)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import pytest
from sqlalchemy import select

from mailhub.domain.calendar import EventInput, outlook_compose_url
from mailhub.domain.web_mail import collect_base
from mailhub.storage.models import Calendar, CalendarEvent, CalendarSource
from tests.desktop.conftest import Desktop, run_js, wait_until
from tests.desktop.test_s4_web_collect import FAST, _round_done

pytestmark = pytest.mark.desktop

CAL_FAST = replace(FAST, calendar_timeout=4.0)


def _web_events(desktop: Desktop, wid: int) -> dict[str, CalendarEvent]:
    with desktop.state.sessions() as s:
        rows = s.scalars(
            select(CalendarEvent)
            .join(Calendar, Calendar.id == CalendarEvent.calendar_id)
            .where(Calendar.account_id == wid, Calendar.source == CalendarSource.WEB)
        ).all()
        s.expunge_all()
        return {e.summary: e for e in rows}


def test_t_cal_20_outlook_calendar_collected_and_refreshed(desktop: Desktop) -> None:
    wid = desktop.add_web("Concordia")
    desktop.open_window(collector_timings=CAL_FAST)
    c = wait_until(lambda: desktop.win.collectors.get(wid), 20, "the collector")
    events = wait_until(
        lambda: (e := _web_events(desktop, wid)) and len(e) == 3 and e,
        60,
        "the Outlook events",
    )
    council = events["Faculty council"]
    assert council.location == "EV 2.260" and council.organizer == "alice@concordia.ca"
    assert council.web_open_id == "EV1" and not council.all_day
    assert council.end - council.start == (
        datetime(2026, 1, 1, 11, 30, tzinfo=UTC) - datetime(2026, 1, 1, 10, tzinfo=UTC)
    )
    assert events["Spring break"].all_day
    # This month and the next were read; the collector stayed on the site.
    assert any(p.count("/") > 4 for p in desktop.fake.calendar_pages)  # .../month/YYYY/M/1
    # The unified calendar shows them (this month's view).
    desktop.go("/ui/calendar")
    html = wait_until(
        lambda: (
            (h := run_js(desktop.win.page, "document.getElementById('calendar').innerHTML"))
            and "Faculty council" in h
            and h
        ),
        20,
        "the calendar page",
    )
    assert "Spring break" in html and "read-only" in html

    # Gone from Outlook: gone after Refresh.
    desktop.fake.events = [e for e in desktop.fake.events if e["ItemId"]["Id"] != "EV1"]
    done = c.rounds_done
    run_js(
        desktop.win.page,
        "document.querySelector('button[hx-post=\"/ui/calendar/refresh\"]').click()",
    )
    _round_done(c, done + 1)
    wait_until(
        lambda: "Faculty council" not in _web_events(desktop, wid), 30, "the removed event gone"
    )
    assert "PhD defence" in _web_events(desktop, wid)


def test_t_cal_21_new_event_opens_outlook_form(desktop: Desktop) -> None:
    wid = desktop.add_web("Concordia")
    desktop.open_window(collector_timings=CAL_FAST)
    base = collect_base(desktop.state.web.get(wid).url, allow_loopback_http=True)
    assert base is not None
    ev = EventInput(
        summary="Committee meeting",
        start=datetime(2026, 12, 15, 15, tzinfo=UTC),
        end=datetime(2026, 12, 15, 16, tzinfo=UTC),
        all_day=False,
    )
    url = outlook_compose_url(base, ev)
    desktop.go(f"/ui/web/{wid}?" + urlencode({"compose": url}))
    av = wait_until(lambda: desktop.win.accounts.get(wid), 20, "the overlay")
    wait_until(
        lambda: av.page.url().path() == "/calendar/deeplink/compose", 20, "Outlook's new-event form"
    )
    value = wait_until(
        lambda: run_js(
            av.page,
            "document.getElementById('subject') && document.getElementById('subject').value",
        ),
        10,
        "the filled-in title",
    )
    assert value == "Committee meeting"


def test_t_cal_22_newer_outlook_calendar_answers(desktop: Desktop) -> None:
    """The calendar page loads its events from a REST answer (lower-case fields, times in UTC)
    instead of GetCalendarView: they are found and added, and never removed on its say-so."""
    desktop.fake.calendar_mode = "rest"
    wid = desktop.add_web("McGill")
    desktop.open_window(collector_timings=CAL_FAST)
    c = wait_until(lambda: desktop.win.collectors.get(wid), 20, "the collector")
    events = wait_until(
        lambda: (e := _web_events(desktop, wid)) and len(e) == 3 and e,
        60,
        "the Outlook events from the REST answers",
    )
    council = events["Faculty council"]
    assert council.web_open_id == "REV1" and council.location == "EV 2.260"
    assert council.organizer == "alice@concordia.ca"
    assert council.start.hour == 15 and council.start.minute == 0  # 10:00 -05:00
    assert events["Spring break"].all_day
    # Not known to be the whole month: an event missing from it stays.
    desktop.fake.events = [e for e in desktop.fake.events if e["ItemId"]["Id"] != "EV1"]
    done = c.rounds_done
    c.refresh()
    _round_done(c, done + 1)
    assert "Faculty council" in _web_events(desktop, wid)


def test_t_cal_23_calendar_status_names_the_requests(desktop: Desktop) -> None:
    """No events found: the calendar shows the page and the requests it made."""
    desktop.fake.mail_mode = "dom"  # its service.svc answers nothing
    wid = desktop.add_web("McGill")
    desktop.open_window(collector_timings=CAL_FAST)
    wait_until(lambda: desktop.win.collectors.get(wid), 20, "the collector")

    def error() -> str | None:
        with desktop.state.sessions() as s:
            cal = s.scalar(select(Calendar).where(Calendar.account_id == wid))
            return cal.last_error if cal is not None else None

    text = wait_until(error, 60, "the calendar's status")
    assert "showed no events" in text and "/calendar/view/month" in text
    assert "/owa/service.svc" in text  # the request the page made
    assert "answers:" in text and "event labels on the page: 0" in text


def test_t_cal_24_new_outlook_graphql_calendar(desktop: Desktop) -> None:
    """New Outlook's calendar loads its events through GraphQL, answered as text, with field
    names of its own and no type names: they are found and added."""
    desktop.fake.calendar_mode = "graphql"
    wid = desktop.add_web("McGill")
    desktop.open_window(collector_timings=CAL_FAST)
    events = wait_until(
        lambda: (e := _web_events(desktop, wid)) and len(e) == 3 and e,
        60,
        "the Outlook events from the GraphQL answers",
    )
    council = events["Faculty council"]
    assert council.web_open_id == "GEV1" and council.location == "EV 2.260"
    assert council.start.hour == 15 and council.start.minute == 0  # 10:00 -05:00
    assert council.end - council.start == timedelta(minutes=90)
    assert events["Spring break"].all_day


def test_t_cal_25_calendar_read_off_the_screen(desktop: Desktop) -> None:
    """The page's data shows no readable events: the events are read from the labels the
    calendar gives screen readers, and the day cells without a time are left out."""
    desktop.fake.calendar_mode = "screen"
    wid = desktop.add_web("McGill")
    desktop.open_window(collector_timings=CAL_FAST)
    events = wait_until(
        lambda: (e := _web_events(desktop, wid)) and len(e) == 3 and e,
        60,
        "the Outlook events from the page's labels",
    )
    council = events["Faculty council"]
    assert council.start == datetime(2026, 1, 1, 15, tzinfo=UTC).replace(
        year=council.start.year, month=council.start.month, day=council.start.day
    )
    assert council.end - council.start == timedelta(minutes=90)
    spring = events["Spring break"]
    assert spring.all_day and (spring.end - spring.start).days == 5
