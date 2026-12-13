"""Outlook on the web calendars end to end: the desktop window's hidden page reads the fake
Outlook's calendar, the unified calendar shows it, and a new event opens Outlook's own
filled-in form in the account's page (T-CAL-20..21)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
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
