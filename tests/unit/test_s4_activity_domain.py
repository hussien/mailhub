"""Activity log format (pure): aligned lines, day headers, ISO week files, pruning."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

from mailhub.domain.activity import (
    ACCOUNT_WIDTH,
    LABEL_WIDTH,
    WeekId,
    account_tag,
    clean,
    day_header,
    describe_message,
    describe_search,
    file_header,
    format_line,
    line_day,
    quoted,
    utc_offset,
    weeks_to_delete,
)

WHEN = datetime(2026, 12, 13, 10, 42, tzinfo=UTC)


def test_t_act_01_line_is_aligned_and_readable() -> None:
    a = format_line(
        WHEN, "Concordia", "read", describe_message("Grant report due", "Alice <a@x.org>")
    )
    b = format_line(WHEN, "Gmail", "search", describe_search("grant", ["unread"], 3))
    assert a == (
        "2026-12-13 Sun 10:42  [Concordia]"
        + " " * (ACCOUNT_WIDTH - len("[Concordia]"))
        + "  Read"
        + " " * (LABEL_WIDTH - 4)
        + '  "Grant report due" from Alice <a@x.org>'
    )
    # The details column starts at the same place on every line.
    col = 22 + ACCOUNT_WIDTH + 2 + LABEL_WIDTH + 2
    assert a[col - 2 : col] == "  " and b[col - 2 : col] == "  "
    assert b.endswith('"grant"  filters: unread  → 3 results')


def test_t_act_01_no_newlines_or_control_characters_and_long_values_cut() -> None:
    line = format_line(WHEN, "A\nB", "read", "x\r\ny\u2028z\x00")
    assert "\n" not in line and "\r" not in line and "\x00" not in line
    assert clean("a" * 500).endswith("…") and len(clean("a" * 500)) == 300
    assert account_tag("A very long account name indeed").startswith("[A very long acc")
    assert len(account_tag("x" * 40)) == ACCOUNT_WIDTH
    assert account_tag("").startswith("[mailhub]")
    assert quoted("") == "(no subject)" and describe_message("S") == '"S"'
    assert format_line(WHEN, "A", "custom thing", "").split()[-2:] == ["custom", "thing"]


def test_t_act_01_search_text_counts() -> None:
    assert describe_search("", [], 1) == "(no words)  → 1 result"
    assert describe_search("q", [], 50, more=True) == '"q"  → 50+ results'


def test_t_act_02_day_header_and_week_files() -> None:
    assert day_header(date(2026, 12, 13)) == "── Sunday 13 December 2026 ──"
    w = WeekId.of(date(2026, 12, 13))
    assert w.name == "2026-W50" and w.filename == "2026-W50.log"
    assert w.monday == date(2026, 12, 7) and w.sunday == date(2026, 12, 13)
    assert WeekId.parse("2026-W50") == w and WeekId.parse("2026-W50.log") == w
    assert WeekId.parse("2026-W99") is None and WeekId.parse("notes.txt") is None
    assert WeekId.of(date(2027, 1, 1)).name == "2026-W53"  # ISO year
    assert "week 50 of 2026" in w.label()
    head = file_header(w, "+01:00")
    assert "Monday 7 December 2026 to Sunday 13 December 2026" in head
    assert "UTC+01:00" in head and "never written" in head
    assert utc_offset(WHEN.astimezone(timezone(timedelta(hours=-5, minutes=-30)))) == "-05:30"
    assert line_day("2026-12-13 Sun 10:42  [x]") == date(2026, 12, 13)
    assert line_day("── Sunday ──") is None


def test_t_act_03_keep_n_weeks() -> None:
    cur = WeekId(2026, 50)
    weeks = [WeekId(2026, n) for n in (45, 47, 48, 49, 50)]
    assert weeks_to_delete(weeks, cur, None) == []
    assert [w.week for w in weeks_to_delete(weeks, cur, 3)] == [45, 47]
    assert [w.week for w in weeks_to_delete(weeks, cur, 1)] == [45, 47, 48, 49]
