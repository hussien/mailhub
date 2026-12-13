"""Reading Outlook calendar events off the labels its page gives screen readers, and the hook's
checks on event times (T-CAL-14..15)."""

from __future__ import annotations

from mailhub.desktop.collect_plan import clean_event, label_shapes, parse_calendar_labels


def test_t_cal_14_labels_to_events() -> None:
    labels = [
        "Faculty council, 10:00 AM to 11:30 AM, Wednesday, December 17, 2026, EV 2.260, Busy",
        "Spring break, all day event, Monday, March 9, 2026 to Friday, March 13, 2026, Free",
        "Late review, 11:00 PM to 1:00 AM, Friday, 18 December 2026",
        "Réunion, 14h00 à 15h30, mercredi 16 décembre 2026",
        "Lab, 13:00 to 14:00, 2026-12-18",
        "Wednesday, December 17, 2026, no events",  # a day cell
        "Busy, 9:00 AM to 9:30 AM, Thursday, December 18, 2026",  # no title
        42,
    ]
    events = {e["subject"]: e for e in parse_calendar_labels(labels)}
    council = events["Faculty council"]
    assert council["start"] == "2026-12-17T10:00:00" and council["end"] == "2026-12-17T11:30:00"
    assert not council["all_day"] and council["remote_id"].startswith("dom:")
    spring = events["Spring break"]
    assert spring["all_day"] and (spring["start"], spring["end"]) == ("2026-03-09", "2026-03-14")
    late = events["Late review"]
    assert (late["start"], late["end"]) == ("2026-12-18T23:00:00", "2026-12-19T01:00:00")
    assert events["Réunion"]["start"] == "2026-12-16T14:00:00"
    assert events["Lab"]["end"] == "2026-12-18T14:00:00"
    assert events[""]["start"] == "2026-12-18T09:00:00"
    assert len(events) == 6
    # The same label read twice is one event, with the same id each time.
    again = parse_calendar_labels(labels[:1] * 2)
    assert len(again) == 1 and again[0]["remote_id"] == council["remote_id"]
    assert parse_calendar_labels("not a list") == []


def test_t_cal_15_masked_label_shapes_and_event_times() -> None:
    text = label_shapes(["Grant call, 10:00 AM to 11:00 AM, December 17, 2026"])
    assert text == "w w, 99:99 w w 99:99 w, w 99, 9999"
    assert "Grant" not in text and label_shapes(None) == ""
    base = {"remote_id": "E1", "start": "2026-12-17T10:00:00Z", "end": "2026-12-17T11:00:00Z"}
    assert clean_event(base) is not None
    assert clean_event({**base, "start": "tomorrow"}) is None
    assert clean_event({**base, "end": "2026-12-17"}) is not None
