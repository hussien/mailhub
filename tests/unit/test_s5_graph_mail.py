"""Sprint 5, Microsoft Graph mail adapter: the pure parts. Header bytes synthesized from delta
JSON, KQL for server search, folder names and roles, flags."""

from __future__ import annotations

from datetime import UTC, date, datetime

from mailhub.domain.mime import parse_message
from mailhub.domain.search_query import ServerQuery
from mailhub.providers.graph.mail import (
    build_kql,
    flags_of,
    folder_paths,
    matches_client_side,
    parse_time,
    remote_message,
    roles_by_id,
    stand_in_message_id,
    synthesize_headers,
)

ITEM = {
    "id": "AAMkAD1",
    "internetMessageId": "<abc@contoso.test>",
    "subject": "Quarterly report",
    "from": {"emailAddress": {"name": "Alice Example", "address": "alice@contoso.test"}},
    "toRecipients": [
        {"emailAddress": {"name": "me@contoso.test", "address": "me@contoso.test"}},
        {"emailAddress": {"name": "Bob", "address": "bob@contoso.test"}},
    ],
    "ccRecipients": [{"emailAddress": {"name": "Carol", "address": "carol@contoso.test"}}],
    "receivedDateTime": "2026-03-02T10:00:05Z",
    "sentDateTime": "2026-03-02T10:00:00Z",
    "isRead": True,
    "flag": {"flagStatus": "flagged"},
    "hasAttachments": False,
    "conversationId": "AAQk1",
}


def test_s5_graph_header_synthesis_round_trips_through_the_parser() -> None:
    p = parse_message(synthesize_headers(ITEM), headers_only=True)
    assert p.message_id == "<abc@contoso.test>"
    assert p.subject == "Quarterly report"
    assert "alice@contoso.test" in p.from_addr and "Alice Example" in p.from_addr
    assert any("bob@contoso.test" in a for a in p.to_addrs)
    assert any("me@contoso.test" in a for a in p.to_addrs)
    assert any("carol@contoso.test" in a for a in p.cc_addrs)
    assert p.date == datetime(2026, 3, 2, 10, 0, 0, tzinfo=UTC)
    assert b"multipart/mixed" not in synthesize_headers(ITEM).lower()


def test_s5_graph_header_synthesis_attachments_and_unicode() -> None:
    item = {
        **ITEM,
        "hasAttachments": True,
        "subject": "Prüfung: Ergebnisse",
        "from": {"emailAddress": {"name": "Jürgen Groß", "address": "j@uni.test"}},
    }
    raw = synthesize_headers(item)
    assert raw.isascii()  # encoded words, never raw UTF-8 in headers
    assert b"multipart/mixed" in raw.lower()  # apply_changeset's attachment marker
    p = parse_message(raw, headers_only=True)
    assert p.subject == "Prüfung: Ergebnisse"
    assert "Jürgen Groß" in p.from_addr


def test_s5_graph_header_synthesis_refuses_header_injection() -> None:
    item = {**ITEM, "subject": "hi\r\nBcc: evil@x.test", "internetMessageId": "<a@b>\nX: y"}
    raw = synthesize_headers(item)
    lines = raw.split(b"\r\n")
    assert not any(line.lower().startswith((b"bcc:", b"x:")) for line in lines)
    assert parse_message(raw, headers_only=True).subject == "hi Bcc: evil@x.test"


def test_s5_graph_header_synthesis_without_message_id_or_sender() -> None:
    item = {"id": "AAMkX", "subject": "draft", "receivedDateTime": "2026-01-01T00:00:00Z"}
    p = parse_message(synthesize_headers(item), headers_only=True)
    assert p.message_id == stand_in_message_id("AAMkX")  # stable stand-in
    assert p.date == datetime(2026, 1, 1, tzinfo=UTC)


def test_s5_graph_flags_and_remote_message() -> None:
    assert flags_of(ITEM) == frozenset({"\\Seen", "\\Flagged"})
    assert flags_of({"isRead": False, "flag": {"flagStatus": "complete"}}) == frozenset()
    rm = remote_message(ITEM)
    assert rm.remote_id == "AAMkAD1"
    assert rm.internal_date == datetime(2026, 3, 2, 10, 0, 5, tzinfo=UTC)
    assert parse_time("2026-03-02T10:00:05.123Z") == datetime(
        2026, 3, 2, 10, 0, 5, 123000, tzinfo=UTC
    )
    assert parse_time("nonsense") is None


def test_s5_graph_kql() -> None:
    q = ServerQuery(
        text=("orchid",),
        subject=("budget plan",),
        from_=("alice@x.test",),
        to=("bob",),
        since=date(2025, 1, 1),
        before=date(2025, 6, 1),
        unread=True,
    )
    assert build_kql(q) == (
        'orchid subject:\\"budget plan\\" from:alice@x.test to:bob '
        "received>=2025-01-01 received<2025-06-01"
    )
    # Quotes and backslashes cannot break out of $search="...".
    assert build_kql(ServerQuery(subject=('a"b\\c',))) == 'subject:\\"a b c\\"'
    assert build_kql(ServerQuery(text=('"',))) == ""
    assert build_kql(ServerQuery()) == ""


def test_s5_graph_search_filters_checked_client_side() -> None:
    q = ServerQuery(text=("x",), unread=True, since=date(2026, 3, 1), before=date(2026, 3, 3))
    assert not matches_client_side(ITEM, q)  # read
    unread = {**ITEM, "isRead": False}
    assert matches_client_side(unread, q)
    assert not matches_client_side({**unread, "receivedDateTime": "2026-03-03T00:00:00Z"}, q)
    unflagged = {**unread, "flag": {"flagStatus": "notFlagged"}}
    assert matches_client_side(unread, ServerQuery(text=("x",), flagged=True))
    assert not matches_client_side(unflagged, ServerQuery(text=("x",), flagged=True))


def test_s5_graph_folder_names_and_roles() -> None:
    folders = [
        {"id": "I", "displayName": "Inbox"},
        {"id": "P", "displayName": "Projects"},
        {"id": "Q", "displayName": "2026"},
        {"id": "S", "displayName": "Sent Items"},
    ]
    parents: dict[str, str | None] = {"I": None, "P": "I", "Q": "P", "S": None}
    assert folder_paths(folders, parents) == {
        "I": "Inbox",
        "P": "Inbox/Projects",
        "Q": "Inbox/Projects/2026",
        "S": "Sent Items",
    }
    roles = roles_by_id(
        {
            "inbox": "I",
            "sentitems": "S",
            "deleteditems": "D",
            "drafts": "R",
            "junkemail": "J",
            "archive": "A",
        }
    )
    assert roles == {
        "I": "inbox",
        "S": "sent",
        "D": "trash",
        "R": "drafts",
        "J": "junk",
        "A": "archive",
    }
