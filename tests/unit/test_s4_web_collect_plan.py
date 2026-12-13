"""The desktop collector's rules without a browser (T-WEB-30 and up)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from mailhub.desktop.collect_plan import (
    Capture,
    NeedItem,
    clean_record,
    item_records,
    list_batches,
    page_body_batch,
    parse_capture,
    parse_need_items,
    parse_targets,
    row_records,
)
from mailhub.domain.web_mail import parse_batch, parse_time

T0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def rec(rid: str, hours: int, **kw: Any) -> dict[str, Any]:
    return {
        "remote_id": rid,
        "subject": f"Subject {rid}",
        "from": {"name": "Alice", "email": "alice@uni.example"},
        "date": (T0 - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S"),  # no offset: UTC
        **kw,
    }


def cap(kind: str, offset: int | None, *records: dict[str, Any]) -> Capture:
    c = parse_capture(json.dumps({"kind": kind, "offset": offset, "records": list(records)}))
    assert c is not None
    return c


def test_t_web_30_records_keep_only_batch_fields() -> None:
    r = clean_record(rec("conv:A", 1, folder_item_ids=["I1", "I2", 7], raw={"x": 1}, preview=None))
    assert r is not None
    assert r.folder_item_ids == ("I1", "I2")
    assert "folder_item_ids" not in r.message and "raw" not in r.message
    assert "preview" not in r.message  # None fields are left out
    assert r.date == T0 - timedelta(hours=1)
    assert clean_record(rec("A", 1, date=None)) is None  # no date: cannot be stored
    assert clean_record({"remote_id": "", "date": "2026-12-01T00:00:00Z"}) is None


def test_t_web_30_captures_checked() -> None:
    assert parse_capture("not json") is None
    assert parse_capture(json.dumps({"kind": "other", "records": []})) is None
    assert parse_capture(json.dumps({"kind": "list", "records": {}})) is None
    c = cap("list", -3, rec("A", 1), {"remote_id": "B"})
    assert c.offset is None and [r.remote_id for r in c.records] == ["A"]
    assert cap("items", True, rec("A", 1)).offset is None


def test_t_web_31_listing_only_from_a_first_page() -> None:
    first = cap("list", 0, rec("conv:A", 1), rec("conv:B", 2))
    more = cap("list", 2, rec("conv:C", 3), rec("conv:D", 4))
    [b] = list_batches([more, first])
    assert [m["remote_id"] for m in b["messages"]] == ["conv:A", "conv:B", "conv:C", "conv:D"]
    assert parse_time(b["listing"]["oldest"]) == T0 - timedelta(hours=2)
    parse_batch(b)
    # Without the top of the list (only a later page seen), no listing at all.
    [b] = list_batches([more])
    assert b["listing"] is None
    # Unknown offset counts as a later page.
    [b] = list_batches([cap("list", None, rec("conv:A", 1))])
    assert b["listing"] is None
    assert list_batches([cap("items", 0, rec("X", 1))]) == []


def test_t_web_31_large_listing_split_with_listing_on_first_batch_only() -> None:
    records = [rec(f"conv:{n}", n) for n in range(450)]
    batches = list_batches([cap("list", 0, *records)])
    assert [len(b["messages"]) for b in batches] == [200, 200, 50]
    # The first batch covers only its own range, though the first page went further.
    assert parse_time(batches[0]["listing"]["oldest"]) == T0 - timedelta(hours=199)
    assert batches[1]["listing"] is None and batches[2]["listing"] is None
    for b in batches:
        parse_batch(b)


def test_t_web_32_items_matched_to_what_was_needed() -> None:
    items = cap(
        "items",
        0,
        rec("I1", 3, body={"type": "html", "content": "<p>1</p>"}),
        rec("I2", 2, **{"from": {"name": "Me", "email": "Me@Uni.example"}}),
        rec("I3", 1),
        rec("conv:X", 1),
    )
    conv = NeedItem("conv:X", "I3")
    ids = lambda rs: [r.remote_id for r in rs]  # noqa: E731
    assert ids(item_records([items], conv, ("I1", "I3"), "me@uni.example")) == ["I3", "I1"]
    # Folder items unknown: everything not sent by the account itself.
    assert ids(item_records([items], conv, (), "me@uni.example")) == ["I3", "I1"]
    assert ids(item_records([items], conv, (), "")) == ["I3", "I2", "I1"]
    assert ids(item_records([items], NeedItem("I1", "I1"), (), "")) == ["I1"]
    assert item_records([items], NeedItem("I9", "I9"), (), "") == []


def test_t_web_34_rows_read_off_the_page() -> None:
    rows = [
        {"convid": "C1", "label": "Unread  Alice\n Grant deadline Has attachments"},
        {"convid": "C1", "label": "duplicate"},
        {"convid": "C2", "label": "Bob Seminar Flagged"},
        {"convid": "", "label": "no id"},
        {"convid": "C3", "label": "   "},
        "junk",
    ]
    out = row_records(rows, T0)
    assert [r.remote_id for r in out] == ["conv:C1", "conv:C2"]
    a, b = (r.message for r in out)
    assert a["subject"] == "Unread Alice Grant deadline Has attachments"
    assert a["is_read"] is False and a["has_attachments"] is True and b["is_flagged"] is True
    assert parse_time(a["date"]) == T0
    assert row_records(None, T0) == []
    body = page_body_batch(out[0], "<p>hi</p>")
    assert body["source"] == "page" and body["listing"] is None
    assert parse_batch(body).messages[0].body == "<p>hi</p>"


def test_t_web_32_need_items_and_targets_checked() -> None:
    answer = {
        "need_items": [
            {"remote_id": "conv:A", "open_id": "I1"},
            {"remote_id": "conv:A", "open_id": "I1"},
            {"remote_id": "B", "open_id": None},
            {"remote_id": "C\n", "open_id": "C"},
            "junk",
        ]
        + [{"remote_id": f"M{n}", "open_id": f"M{n}"} for n in range(30)]
    }
    need = parse_need_items(answer)
    assert need[0] == NeedItem("conv:A", "I1") and len(need) == 20
    assert parse_need_items(None) == [] and parse_need_items({"need_items": 3}) == []
    targets = parse_targets(
        [
            {"id": 3, "base": "https://outlook.office.com/mail", "interval": 600},
            {"id": True, "base": "x", "interval": 1},
            {"id": 4, "base": "https://outlook.office.com/mail"},
            "junk",
        ]
    )
    assert [(t.id, t.interval) for t in targets] == [(3, 600.0), (4, 900.0)]
    assert parse_targets({"not": "a list"}) == []


def test_t_web_40_outlook_hosts_are_one_site() -> None:
    from mailhub.desktop.collect_plan import site_hosts

    hosts, origins = site_hosts("https://outlook.office.com/mail")
    assert {"outlook.office.com", "outlook.cloud.microsoft", "outlook.office365.com"} <= hosts
    assert "https://outlook.cloud.microsoft" in origins and "login.microsoftonline.com" not in hosts
    hosts, origins = site_hosts("http://127.0.0.1:8123/mail", ("localhost",))
    assert hosts == {"127.0.0.1", "localhost"}
    assert origins == ["http://127.0.0.1:8123", "http://localhost:8123"]
    assert site_hosts("https://webmail.example.org/mail")[0] == {"webmail.example.org"}
