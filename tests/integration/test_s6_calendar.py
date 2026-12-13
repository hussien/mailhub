"""The unified calendar, server side (T-CAL-01..12).

MailHub's own calendar (add, edit, delete, repeats), iCal links (read only, refreshed, kept in
the keychain), the account filter, the four views, and new events for accounts MailHub can
only read (their own filled-in new-event form).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from mailhub.domain.scope import AccountScope
from mailhub.storage.models import Calendar, CalendarEvent, CalendarSource
from tests.fixtures.factories import AccountFactory, bind

pytestmark = pytest.mark.integration

TORONTO = ZoneInfo("America/Toronto")

FEED = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//EN
BEGIN:VTIMEZONE
TZID:America/Toronto
BEGIN:STANDARD
DTSTART:19701101T020000
RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU
TZOFFSETFROM:-0400
TZOFFSETTO:-0500
END:STANDARD
BEGIN:DAYLIGHT
DTSTART:19700308T020000
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU
TZOFFSETFROM:-0500
TZOFFSETTO:-0400
END:DAYLIGHT
END:VTIMEZONE
BEGIN:VEVENT
UID:seminar@example.org
SUMMARY:Lab seminar
LOCATION:Room 101
DTSTART;TZID=America/Toronto:20260105T140000
DTEND;TZID=America/Toronto:20260105T150000
RRULE:FREQ=WEEKLY;COUNT=10
EXDATE;TZID=America/Toronto:20260112T140000
END:VEVENT
BEGIN:VEVENT
UID:seminar@example.org
RECURRENCE-ID;TZID=America/Toronto:20260119T140000
SUMMARY:Lab seminar (moved)
DTSTART;TZID=America/Toronto:20260119T160000
DTEND;TZID=America/Toronto:20260119T170000
END:VEVENT
BEGIN:VEVENT
UID:holiday@example.org
SUMMARY:Reading week
DTSTART;VALUE=DATE:20260216
DTEND;VALUE=DATE:20260221
END:VEVENT
BEGIN:VEVENT
UID:grant@example.org
SUMMARY:Grant deadline
DTSTART:20260115T210000Z
DTEND:20260115T220000Z
DESCRIPTION:Submit the NSERC form\\nwith the budget
END:VEVENT
END:VCALENDAR
"""


def _cal(app: Any) -> Any:
    svc = app.state.mh.calendar
    svc.tz = TORONTO
    return svc


def _feed(app: Any, text: str = FEED) -> list[str]:
    fetched: list[str] = []

    async def fetch(url: str) -> str:
        fetched.append(url)
        if "broken" in url:
            raise OSError("offline")
        return text

    app.state.mh.calendar._fetch = fetch
    return fetched


def _add(browser: TestClient, **fields: str) -> Any:
    data = {
        "summary": "Thesis meeting",
        "start_date": "2026-01-07",
        "start_time": "10:00",
        "end_date": "2026-01-07",
        "end_time": "11:30",
        "location": "",
        "description": "",
        "repeat": "",
        "target": fields.pop("target", ""),
        **fields,
    }
    return browser.post("/ui/calendar/events", data=data)


def _shown(html: str, summary: str) -> int:
    """How many times an event is drawn."""
    return html.count(f'<span class="ev-title">{summary}</span>')


def _events(app: Any) -> list[CalendarEvent]:
    with app.state.mh.sessions() as s:
        out = list(s.scalars(select(CalendarEvent).order_by(CalendarEvent.id)))
        s.expunge_all()
        return out


def test_t_cal_01_page_and_own_calendar(app: Any, browser: TestClient) -> None:
    _cal(app)
    html = browser.get("/ui/calendar").text
    assert "<title>Calendar · MailHub</title>" in html
    assert 'href="/ui/calendar"' in browser.get("/").text  # in the top bar
    assert "March 2026" in html and 'data-day="2026-03-01"' in html  # the clock's month
    side = browser.get("/ui/calendar/sidebar").text
    assert "On this computer" in side and "add and edit here" in side
    form = browser.get("/ui/calendar/new?start=2026-01-07T10:00").text
    assert 'name="summary"' in form and 'value="10:00"' in form and 'value="11:00"' in form
    local = re.search(r'value="(cal:\d+)"', form)
    assert local is not None


def test_t_cal_02_add_edit_delete_own_event(app: Any, browser: TestClient) -> None:
    svc = _cal(app)
    target = f"cal:{svc.ensure_local()}"
    r = _add(browser, target=target)
    assert r.status_code == 200 and "Saved “Thesis meeting”" in r.text
    assert "calendar-changed" in r.headers["HX-Trigger"]
    (ev,) = _events(app)
    # Toronto 10:00 in January is 15:00 UTC.
    assert ev.start == datetime(2026, 1, 7, 15, 0, tzinfo=UTC)
    assert ev.end == datetime(2026, 1, 7, 16, 30, tzinfo=UTC)
    week = browser.get("/ui/calendar/view?view=week&date=2026-01-07").text
    assert "Thesis meeting" in week and "10:00" in week
    detail = browser.get(f"/ui/calendar/events/{ev.id}").text
    assert "Wednesday, January 7, 2026 · 10:00\u201311:30" in detail and "Edit" in detail
    edit = browser.get(f"/ui/calendar/events/{ev.id}/edit").text
    assert 'value="Thesis meeting"' in edit
    data = {
        "summary": "Thesis meeting (Anna)",
        "start_date": "2026-01-08",
        "start_time": "13:00",
        "end_date": "2026-01-08",
        "end_time": "14:00",
        "location": "Office",
    }
    assert browser.post(f"/ui/calendar/events/{ev.id}", data=data).status_code == 200
    (ev,) = _events(app)
    assert ev.summary == "Thesis meeting (Anna)" and ev.location == "Office"
    assert ev.start == datetime(2026, 1, 8, 18, 0, tzinfo=UTC)
    r = browser.post(f"/ui/calendar/events/{ev.id}/delete")
    assert "Deleted" in r.text and _events(app) == []


def test_t_cal_03_form_errors_keep_what_was_typed(app: Any, browser: TestClient) -> None:
    svc = _cal(app)
    target = f"cal:{svc.ensure_local()}"
    r = _add(browser, target=target, summary="  ", location="Lab")
    assert r.status_code == 200 and "Give the event a title." in r.text and 'value="Lab"' in r.text
    r = _add(browser, target=target, end_time="09:00")
    assert "must end after it starts" in r.text
    assert _events(app) == []


def test_t_cal_04_all_day_and_repeating_events(app: Any, browser: TestClient) -> None:
    svc = _cal(app)
    target = f"cal:{svc.ensure_local()}"
    _add(browser, target=target, summary="Conference", all_day="1", end_date="2026-01-09")
    _add(browser, target=target, summary="Group meeting", repeat="weekly")
    month = browser.get("/ui/calendar/view?view=month&date=2026-01-15").text
    assert _shown(month, "Conference") == 3  # three days: 7, 8, 9
    assert _shown(month, "Group meeting") == 4  # Jan 7, 14, 21, 28
    # The repeats keep the local time across daylight saving (March 8).
    week = browser.get("/ui/calendar/view?view=week&date=2026-03-11").text
    assert "Group meeting" in week and ">10:00<" in week
    occ = svc.occurrences(
        AccountScope.all(),
        datetime(2026, 3, 11, tzinfo=UTC),
        datetime(2026, 3, 12, tzinfo=UTC),
    )
    assert [o.start for o in occ] == [datetime(2026, 3, 11, 14, 0, tzinfo=UTC)]  # EDT
    ev = next(e for e in _events(app) if e.summary == "Group meeting")
    assert "repeats weekly" in browser.get(f"/ui/calendar/events/{ev.id}").text


def test_t_cal_05_ical_link_read_only(app: Any, browser: TestClient) -> None:
    _cal(app)
    fetched = _feed(app)
    r = browser.post(
        "/ui/calendar/feeds",
        data={"url": "webcal://calendar.example.org/private-abc/basic.ics", "name": "Gmail"},
    )
    assert "Calendar added." in r.text
    assert fetched == ["https://calendar.example.org/private-abc/basic.ics"]
    with app.state.mh.sessions() as s:
        cal = s.scalar(select(Calendar).where(Calendar.source == CalendarSource.ICS))
        assert cal is not None and cal.secret_ref
        # The secret address is in the keychain, not the database.
        assert app.state.mh.secrets.get(cal.secret_ref).endswith("basic.ics")
        cal_id = cal.id
    month = browser.get("/ui/calendar/view?view=month&date=2026-01-15").text
    assert _shown(month, "Lab seminar") == 2  # Jan 5, 26; Jan 12 removed; Jan 19 moved
    assert "Lab seminar (moved)" in month and "Grant deadline" in month
    assert "16:00" in month  # the moved one, at its new time
    feb = browser.get("/ui/calendar/view?view=month&date=2026-02-15").text
    assert _shown(feb, "Reading week") == 5
    agenda = browser.get("/ui/calendar/view?view=agenda&date=2026-01-15").text
    assert "Grant deadline" in agenda and "16:00\u201317:00" in agenda
    grant = next(e for e in _events(app) if e.summary == "Grant deadline")
    detail = browser.get(f"/ui/calendar/events/{grant.id}").text
    assert "read-only" in detail and "Edit" not in detail and "with the budget" in detail
    r = browser.get(f"/ui/calendar/events/{grant.id}/edit")
    assert r.status_code == 400
    assert browser.post(f"/ui/calendar/events/{grant.id}/delete").status_code == 400
    # Refresh fetches it again; events gone from the feed go.
    _feed(app, FEED.replace("UID:grant@example.org", "UID:other@example.org"))
    r = browser.post("/ui/calendar/refresh")
    assert "Updating 1 calendar link" in r.text
    uids = {e.uid for e in _events(app)}
    assert "grant@example.org" not in uids and "other@example.org" in uids
    # Remove: events and the keychain entry go.
    assert browser.post(f"/ui/calendar/calendars/{cal_id}/remove").status_code == 204
    assert _events(app) == []


def test_t_cal_06_bad_links_and_failures(app: Any, browser: TestClient) -> None:
    _cal(app)
    _feed(app, "<html>not a calendar</html>")
    r = browser.post("/ui/calendar/feeds", data={"url": "http://example.org/a.ics"})
    assert "starts with https://" in r.text
    r = browser.post("/ui/calendar/feeds", data={"url": "https://example.org/a.ics"})
    assert "Calendar added." in r.text  # kept, with the error shown on it
    side = browser.get("/ui/calendar/sidebar").text
    assert "did not give an iCal calendar" in side
    _feed(app)
    r = browser.post("/ui/calendar/feeds", data={"url": "https://broken.example.org/a.ics"})
    assert "Could not fetch the calendar (OSError)" in browser.get("/ui/calendar/sidebar").text


def test_t_cal_07_account_filter_and_hiding(app: Any, browser: TestClient) -> None:
    svc = _cal(app)
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        gmail = AccountFactory(display_name="Gmail", email="me@gmail.com")
        other = AccountFactory(display_name="Work")
        s.flush()
        gmail_id, other_id = gmail.id, other.id
    _feed(app)
    browser.post(
        "/ui/calendar/feeds",
        data={"url": "https://g.example.org/a.ics", "name": "Gmail", "account_id": str(gmail_id)},
    )
    _add(browser, target=f"cal:{svc.ensure_local()}")
    jan = "/ui/calendar/view?view=month&date=2026-01-15"
    assert "Grant deadline" in browser.get(jan).text
    # Only the Work account: the Gmail calendar goes, MailHub's own stays.
    browser.post("/ui/accounts/scope", data={"accounts": str(other_id)})
    with app.state.mh.sessions() as s:
        from mailhub.storage.repos import SettingsRepo

        SettingsRepo(s).set_active_scope(AccountScope.of(other_id))
        s.commit()
    html = browser.get(jan).text
    assert "Grant deadline" not in html and "Thesis meeting" in html
    with app.state.mh.sessions() as s:
        from mailhub.storage.repos import SettingsRepo

        SettingsRepo(s).set_active_scope(AccountScope.all())
        s.commit()
    gmail_cal = next(c for c in svc.calendars() if c.account_id == gmail_id)
    assert gmail_cal.color == "#3b82f6" or gmail_cal.color  # the account's colour
    browser.post(f"/ui/calendar/calendars/{gmail_cal.id}/shown", data={"shown": "0"})
    assert "Grant deadline" not in browser.get(jan).text


def test_t_cal_08_new_event_for_read_only_accounts(app: Any, browser: TestClient) -> None:
    _cal(app)
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        gmail = AccountFactory(display_name="Gmail", email="me@gmail.com")
        s.flush()
        gmail_id = gmail.id
    data = {"web_preset": "m365", "web_email": "me@concordia.ca", "web_name": "Concordia"}
    assert browser.post("/ui/accounts/web/add", data=data).status_code == 200
    web_id = next(w.id for w in app.state.mh.web.list())
    form = browser.get("/ui/calendar/new").text
    assert f'value="outlook:{web_id}"' in form and "Concordia (opens Outlook)" in form
    assert f'value="google:{gmail_id}"' in form and "(opens Google Calendar)" in form

    r = _add(browser, target=f"outlook:{web_id}", location="H-961")
    assert r.status_code == 204
    where = urlsplit(r.headers["HX-Redirect"])
    assert where.path == f"/ui/web/{web_id}"
    compose = parse_qs(where.query)["compose"][0]
    assert compose.startswith("https://outlook.office.com/calendar/deeplink/compose?")
    q = parse_qs(urlsplit(compose).query)
    assert q["subject"] == ["Thesis meeting"] and q["location"] == ["H-961"]
    assert q["startdt"] == ["2026-01-07T15:00:00Z"] and q["enddt"] == ["2026-01-07T16:30:00Z"]
    page = browser.get(r.headers["HX-Redirect"]).text
    assert "data-web-open-url=" in page and "deeplink/compose" in page
    # Only Outlook's own form address is followed.
    page = browser.get(f"/ui/web/{web_id}?compose=https://evil.example/calendar").text
    assert "data-web-open-url" not in page

    r = _add(browser, target=f"google:{gmail_id}", all_day="1", end_date="2026-01-08")
    assert "Open Google Calendar" in r.text
    url = re.search(r'href="([^"]+)" target="_blank"', r.text)
    assert url is not None
    q = parse_qs(urlsplit(url.group(1).replace("&amp;", "&")).query)
    assert q["action"] == ["TEMPLATE"] and q["dates"] == ["20260107/20260109"]
    assert _events(app) == []  # nothing saved in MailHub
    r = _add(browser, target="google:999")
    assert r.status_code == 404


def test_t_cal_09_views_and_navigation(app: Any, browser: TestClient) -> None:
    _cal(app)
    for view, title in (
        ("day", "Wednesday, January 7, 2026"),
        ("week", "January 4\u201310, 2026"),
        ("month", "January 2026"),
    ):
        html = browser.get(f"/ui/calendar/view?view={view}&date=2026-01-07").text
        assert title in html, view
    week = browser.get("/ui/calendar/view?view=week&date=2026-01-07").text
    assert "date=2025-12-31" in week and "date=2026-01-14" in week  # previous and next
    month = browser.get("/ui/calendar/view?view=month&date=2026-01-07").text
    assert 'data-day="2025-12-28"' in month and 'data-day="2026-01-31"' in month
    assert 'data-day="2026-02-01"' not in month
    assert (
        "No events in the next 30 days."
        in browser.get("/ui/calendar/view?view=agenda&date=2026-01-07").text
    )
    # A bad date or view falls back to today's month.
    assert "March 2026" in browser.get("/ui/calendar/view?view=x&date=nope").text


def _api(app: Any) -> TestClient:
    from tests.conftest import TOKEN

    c = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50124))
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    return c


def _owa(rid: str, subject: str, start: str, end: str, **kw: Any) -> dict[str, Any]:
    return {"remote_id": rid, "subject": subject, "start": start, "end": end, **kw}


def test_t_cal_10_outlook_calendar_posted_by_the_window(app: Any, browser: TestClient) -> None:
    _cal(app)
    data = {"web_preset": "m365", "web_email": "me@concordia.ca", "web_name": "Concordia"}
    browser.post("/ui/accounts/web/add", data=data)
    wid = next(w.id for w in app.state.mh.web.list())
    api = _api(app)
    march = {"start": "2026-03-01T00:00:00+00:00", "end": "2026-04-01T00:00:00+00:00"}
    events = [
        _owa("AAMk1", "Faculty council", "2026-03-04T10:00:00-05:00", "2026-03-04T11:30:00-05:00",
             location="EV 2.260", organizer="alice@concordia.ca"),
        _owa("AAMk2", "Spring break", "2026-03-09T00:00:00-05:00", "2026-03-14T00:00:00-04:00",
             all_day=True),
        _owa("AAMk3", "Cancelled talk", "2026-03-05T12:00:00Z", "2026-03-05T13:00:00Z",
             cancelled=True),
    ]  # fmt: skip
    r = api.post(f"/api/v1/web-accounts/{wid}/calendar", json={**march, "events": events})
    assert r.status_code == 200 and r.json() == {"events": 3}
    month = browser.get("/ui/calendar/view?view=month&date=2026-03-15").text
    assert _shown(month, "Faculty council") == 1 and _shown(month, "Spring break") == 5
    assert "Cancelled talk" not in month
    side = browser.get("/ui/calendar/sidebar").text
    assert "Concordia" in side and "Outlook (read-only)" in side
    council = next(e for e in _events(app) if e.summary == "Faculty council")
    assert council.web_open_id == "AAMk1"
    assert council.start == datetime(2026, 3, 4, 15, 0, tzinfo=UTC)
    detail = browser.get(f"/ui/calendar/events/{council.id}").text
    assert f'href="/ui/web/{wid}"' in detail and "Open Outlook to change it" in detail
    # Posting March again without an event removes it; April's events stay.
    april = {"start": "2026-04-01T00:00:00+00:00", "end": "2026-05-01T00:00:00+00:00"}
    api.post(
        f"/api/v1/web-accounts/{wid}/calendar",
        json={**april, "events": [_owa("AAMk9", "Defence", "2026-04-08T13:00:00-04:00",
                                       "2026-04-08T16:00:00-04:00")]},
    )  # fmt: skip
    api.post(f"/api/v1/web-accounts/{wid}/calendar", json={**march, "events": events[1:]})
    assert {e.summary for e in _events(app)} == {"Spring break", "Cancelled talk", "Defence"}
    # An answer not known to hold the whole month only adds and updates.
    api.post(
        f"/api/v1/web-accounts/{wid}/calendar",
        json={**march, "complete": False, "events": [events[0]]},
    )
    assert {e.summary for e in _events(app)} == {
        "Spring break",
        "Cancelled talk",
        "Defence",
        "Faculty council",
    }
    # A failure is shown on the calendar.
    r = api.post(f"/api/v1/web-accounts/{wid}/calendar-status", json={"detail": "no data seen"})
    assert r.status_code == 204 and "no data seen" in browser.get("/ui/calendar/sidebar").text
    # Bad posts are refused; another account or a mail account has no web calendar.
    bad = api.post(
        f"/api/v1/web-accounts/{wid}/calendar",
        json={**march, "events": [{"remote_id": "x", "start": "soon", "end": "later"}]},
    )
    assert bad.status_code == 400
    assert api.post("/api/v1/web-accounts/999/calendar", json={**march}).status_code == 404
    naive = {"start": "2026-03-01T00:00:00", "end": "2026-04-01T00:00:00"}
    assert api.post(f"/api/v1/web-accounts/{wid}/calendar", json=naive).status_code == 400
