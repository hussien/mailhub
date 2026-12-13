"""Calendar rules without a database (T-CAL-11..12): iCal parsing edge cases, event input
checks, the filled-in Outlook and Google forms, and the window's event records."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest

from mailhub.desktop.collect_plan import clean_event, parse_capture
from mailhub.domain.calendar import (
    clean_feed_url,
    event_input,
    expand,
    google_template_url,
    outlook_compose_url,
    parse_feed,
    parse_web_events,
)
from mailhub.domain.errors import ValidationError

TOR = ZoneInfo("America/Toronto")


def test_t_cal_11_feed_edge_cases() -> None:
    feed = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "BEGIN:VEVENT\r\nSUMMARY:No uid floating\r\nDTSTART:20260105T090000\r\n"
        "DURATION:PT2H\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:d1\r\nSUMMARY:One day\r\nDTSTART;VALUE=DATE:20260110\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:c1\r\nSUMMARY:Called off\r\nSTATUS:CANCELLED\r\n"
        "DTSTART:20260111T120000Z\r\nDTEND:20260111T130000Z\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:r1\r\nSUMMARY:Daily\r\nDTSTART:20260101T080000Z\r\n"
        "DTEND:20260101T083000Z\r\nRRULE:FREQ=DAILY;UNTIL=20260103T080000Z\r\nEND:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    events = {e.summary: e for e in parse_feed(feed, TOR)}
    floating = events["No uid floating"]
    assert floating.uid.startswith("mh-") and floating.start == datetime(2026, 1, 5, 14, tzinfo=UTC)
    assert floating.end - floating.start == timedelta(hours=2)
    assert parse_feed(feed, TOR)[0].uid == floating.uid  # stable between refreshes
    day = events["One day"]
    assert day.all_day and day.end - day.start == timedelta(days=1)
    assert events["Called off"].cancelled
    daily = events["Daily"]
    assert daily.rrule and daily.repeat_until == datetime(2026, 1, 3, 8, tzinfo=UTC)
    assert daily.ical is not None
    got = expand(daily.ical, datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    assert [o[0].day for o in got] == [1, 2, 3]
    with pytest.raises(ValidationError):
        parse_feed("<html></html>")


def test_t_cal_12_event_input_and_service_forms() -> None:
    ev = event_input(
        summary="  Thesis   defence ",
        start="2026-07-02T13:00",
        end="2026-07-02T15:00",
        all_day=False,
        location="EV 3.309",
        local=TOR,
    )
    assert ev.summary == "Thesis defence" and ev.start == datetime(2026, 7, 2, 17, tzinfo=UTC)
    with pytest.raises(ValidationError):
        event_input(summary="x", start="2026-07-02T13:00", end="2026-07-02T12:00", all_day=False)
    with pytest.raises(ValidationError):
        event_input(summary="x", start="tomorrow", end="", all_day=False)
    with pytest.raises(ValidationError):
        event_input(
            summary="x", start="2026-07-02", end="2026-07-02", all_day=True, repeat="hourly"
        )
    one = event_input(summary="x", start="2026-07-02", end="2026-07-02", all_day=True)
    assert one.end - one.start == timedelta(days=1)

    url = outlook_compose_url("https://outlook.cloud.microsoft/mail", ev)
    parts = urlsplit(url)
    assert parts.netloc == "outlook.cloud.microsoft"
    assert parts.path == "/calendar/deeplink/compose"
    q = parse_qs(parts.query)
    assert q["subject"] == ["Thesis defence"] and q["startdt"] == ["2026-07-02T17:00:00Z"]
    q = parse_qs(urlsplit(outlook_compose_url("https://outlook.office.com/mail", one)).query)
    assert q["allday"] == ["true"] and q["startdt"] == ["2026-07-02"]
    g = parse_qs(urlsplit(google_template_url(ev)).query)
    assert g["dates"] == ["20260702T170000Z/20260702T190000Z"] and g["location"] == ["EV 3.309"]

    assert clean_feed_url(" webcal://example.org/a.ics ") == "https://example.org/a.ics"
    with pytest.raises(ValidationError):
        clean_feed_url("ftp://example.org/a.ics")


def test_t_cal_13_window_event_records() -> None:
    ok = {
        "remote_id": "AAMk",
        "start": "2026-03-04T10:00:00-05:00",
        "end": "2026-03-04T11:00:00-05:00",
        "subject": "x" * 5000,
        "all_day": False,
        "extra": "dropped",
    }
    cleaned = clean_event(ok)
    assert cleaned is not None and len(cleaned["subject"]) == 1000 and "extra" not in cleaned
    assert clean_event({"remote_id": "A", "start": 5, "end": "x"}) is None
    assert clean_event({"remote_id": "", "start": "a", "end": "b"}) is None
    cap = parse_capture('{"kind": "events", "offset": 0, "records": []}')
    assert cap is not None and cap.kind == "events" and cap.events == ()
    events, ids = parse_web_events([ok], TOR)
    assert events[0].start == datetime(2026, 3, 4, 15, tzinfo=UTC) and ids[events[0].uid] == "AAMk"
    with pytest.raises(ValidationError):
        parse_web_events([{"remote_id": "A", "start": "2026-03-04", "end": "x"}])
    with pytest.raises(ValidationError):
        parse_web_events("nope")
