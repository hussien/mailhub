"""Attachments of Outlook on the web copies in the collected batch format (T-WEB-52): every entry
is checked on its own, a malformed one is left out and never fails the batch."""

from __future__ import annotations

from typing import Any

from mailhub.desktop.collect_plan import clean_record
from mailhub.domain.web_mail import (
    DEFAULT_CONTENT_TYPE,
    MAX_ATT_NAME,
    MAX_ATTACHMENTS,
    CollectedAttachment,
    parse_attachment,
    parse_attachments,
    parse_batch,
    parse_message,
)


def _msg(**kw: Any) -> dict[str, Any]:
    return {
        "remote_id": "i1",
        "subject": "Invoice",
        "from": {"name": "A", "email": "a@uni.example"},
        "date": "2026-03-01T10:00:00Z",
        **kw,
    }


GOOD = {
    "name": "invoice-march.pdf",
    "size": 12345,
    "content_type": "application/pdf",
    "inline": False,
    "content_id": None,
    "ref": "AAMkAGI2=",
}


def test_t_web_52_absent_attachments_are_not_known() -> None:
    assert parse_message(_msg()).attachments is None
    assert parse_message(_msg(attachments=None)).attachments is None
    assert parse_message(_msg(attachments="x")).attachments is None
    assert parse_message(_msg(attachments={"name": "a.pdf"})).attachments is None
    assert parse_message(_msg(attachments=[])).attachments == ()


def test_t_web_52_well_formed_entries_parsed() -> None:
    m = parse_message(
        _msg(
            attachments=[
                GOOD,
                {
                    "name": "logo.png",
                    "size": 10,
                    "content_type": "Image/PNG; name=logo.png",
                    "inline": True,
                    "content_id": "logo@1",
                    "ref": "AAMkB=",
                },
                {"name": "notes.txt"},  # only a name: defaults for the rest
            ]
        )
    )
    assert m.attachments == (
        CollectedAttachment(
            "invoice-march.pdf", 12345, "application/pdf", False, None, "AAMkAGI2="
        ),
        CollectedAttachment("logo.png", 10, "image/png", True, "logo@1", "AAMkB="),
        CollectedAttachment("notes.txt", 0, DEFAULT_CONTENT_TYPE, False, None, None),
    )


def test_t_web_52_bad_entries_dropped_never_raise() -> None:
    bad: list[Any] = [
        None,
        "a.pdf",
        42,
        [],
        {"name": 5},
        {"name": "a", "size": "12"},
        {"name": "a", "size": -1},
        {"name": "a", "size": True},
        {"name": "a", "size": 1.5},
        {"name": "a", "content_type": 7},
        {"name": "a", "inline": "yes"},
        {"name": "a", "content_id": {"x": 1}},
        {"name": "a", "content_id": "x" * 501},
        {"name": "a", "ref": 12},
        {"name": "a", "ref": "x" * 1001},
        {"name": "a", "ref": "line\nbreak"},
        {"name": "", "ref": None},  # nothing to show or open
        {},
    ]
    for entry in bad:
        assert parse_attachment(entry) is None, entry
    m = parse_message(_msg(attachments=[*bad, GOOD]))
    assert m.attachments is not None and [a.name for a in m.attachments] == ["invoice-march.pdf"]


def test_t_web_52_lengths_and_odd_values_bounded() -> None:
    a = parse_attachment(
        {
            "name": "a\r\nb\x00c" + "n" * 1000,
            "size": 2**40,
            "content_type": "not a type <script>",
            "ref": "R",
        }
    )
    assert a is not None
    assert "\n" not in a.name and "\x00" not in a.name and len(a.name) == MAX_ATT_NAME
    assert a.size == 2**31 - 1
    assert a.content_type == DEFAULT_CONTENT_TYPE
    assert parse_attachment({"name": "x", "content_type": "a/" + "b" * 300}) == (
        CollectedAttachment("x", 0, DEFAULT_CONTENT_TYPE)
    )
    nameless = parse_attachment({"ref": "only-ref"})
    assert nameless is not None and nameless.name == ""


def test_t_web_52_capped_per_message() -> None:
    many = [dict(GOOD, name=f"f{i}.pdf") for i in range(MAX_ATTACHMENTS + 30)]
    got = parse_attachments(many)
    assert got is not None and len(got) == MAX_ATTACHMENTS
    assert got[0].name == "f0.pdf" and got[-1].name == f"f{MAX_ATTACHMENTS - 1}.pdf"


def test_t_web_52_batch_with_attachments() -> None:
    batch = parse_batch(
        {
            "folder": "inbox",
            "messages": [_msg(attachments=[GOOD, {"name": 1}]), _msg(remote_id="i2")],
        }
    )
    first, second = batch.messages
    assert first.attachments is not None and len(first.attachments) == 1
    assert second.attachments is None


def test_t_web_52_collector_posts_only_clean_entries() -> None:
    r = clean_record(_msg(attachments=[GOOD, {"name": 1}, "junk"], extra="dropped"))
    assert r is not None
    assert "extra" not in r.message
    assert r.message["attachments"] == [GOOD]
    r = clean_record(_msg(attachments="junk"))
    assert r is not None and "attachments" not in r.message
