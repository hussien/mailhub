"""Attachments of Outlook on the web copies, desktop side (T-WEB-57): the collector reads the
attachment list Outlook's own answers carry for an opened message (never bytes) and posts it with
the message."""

from __future__ import annotations

from typing import Any

import pytest

from mailhub.domain.web_mail import parse_message
from tests.desktop.conftest import Desktop
from tests.desktop.test_s4_web_collect import FakeMailhub, _round_done, _start

pytestmark = pytest.mark.desktop

WANT = [
    {
        "name": "hours-december.pdf",
        "size": 48213,
        "content_type": "application/pdf",
        "inline": False,
        "content_id": None,
        "ref": "ATT3a=",
    },
    {
        "name": "image001.png",
        "size": 912,
        "content_type": "image/png",
        "inline": True,
        "content_id": "image001.png@01DB",
        "ref": "ATT3b=",
    },
    {
        "name": "Forwarded note",
        "size": 3100,
        "content_type": "message/rfc822",
        "inline": False,
        "content_id": None,
        "ref": "ATT3c=",
    },
    {
        "name": "Floor plan.docx",
        "size": 0,
        "content_type": "application/octet-stream",
        "inline": False,
        "content_id": None,
        "ref": "ATT3d=",
    },
]


def _collected(desktop: Desktop) -> dict[str, dict[str, Any]]:
    mailhub = FakeMailhub()
    _, c = _start(desktop, mailhub)
    _round_done(c)
    return mailhub.messages("json")


def _check(got: dict[str, dict[str, Any]]) -> None:
    lib = got["ITEM3"]
    assert lib["attachments"] == WANT
    assert lib["has_attachments"] is True
    parsed = parse_message(lib).attachments
    assert parsed is not None and [a.ref for a in parsed] == [w["ref"] for w in WANT]
    # Messages whose answer lists no attachments post none ("not known").
    assert "attachments" not in got["ITEM1+x/="]
    # The conversation listing does not carry them either.
    assert "attachments" not in got.get("conv:CONV2", {})


def test_t_web_57_attachments_read_from_get_conversation_items(desktop: Desktop) -> None:
    got = _collected(desktop)
    assert "GetConversationItems" in desktop.fake.owa_requests
    _check(got)


def test_t_web_57_attachments_read_from_get_item(desktop: Desktop) -> None:
    desktop.fake.item_action = "GetItem"
    got = _collected(desktop)
    assert "GetItem" in desktop.fake.owa_requests
    _check(got)
