"""Inbox tabs, the rules (``domain/mail_kinds.py``, ``domain/mime.py``): T-TAB-01 (tab names),
T-TAB-02 (To me), T-TAB-03 (Ads), T-TAB-04 (Meetings)."""

from __future__ import annotations

from email.message import EmailMessage

import pytest

from mailhub.domain.errors import ValidationError
from mailhub.domain.mail_kinds import (
    InboxTab,
    is_ad,
    is_to_me,
    looks_like_reply,
    meeting_from_web,
    parse_tabs,
    sender_ad_score,
    tabs_param,
)
from mailhub.domain.mime import parse_message

INVITE = (
    "BEGIN:VCALENDAR\r\nMETHOD:{method}\r\nBEGIN:VEVENT\r\nUID:1@x\r\n"
    "DTSTART:20260310T150000Z\r\nDTEND:20260310T160000Z\r\nSUMMARY:Lab meeting\r\n"
    "END:VEVENT\r\nEND:VCALENDAR\r\n"
)


def mail(
    subject: str = "Hello",
    sender: str = "Alice <alice@example.com>",
    to: str = "me@example.org",
    headers: dict[str, str] | None = None,
    calendar: str | None = None,
    ics_attachment: str | None = None,
) -> bytes:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = to
    m["Subject"] = subject
    m["Message-ID"] = "<x@example.com>"
    m.set_content("body")
    if calendar is not None:
        m.add_alternative(INVITE.format(method=calendar), subtype="calendar", params={})
    if ics_attachment is not None:
        m.add_attachment(
            INVITE.format(method=ics_attachment).encode(),
            maintype="application",
            subtype="ics",
            filename="invite.ics",
        )
    for k, v in (headers or {}).items():  # after the body: set_content drops Content-* headers
        m[k] = v
    return m.as_bytes()


# -- T-TAB-01 ----------------------------------------------------------------------------------


def test_t_tab_01_parse_tabs_and_param() -> None:
    assert parse_tabs(None) == frozenset()
    assert parse_tabs("") == frozenset()
    assert parse_tabs("all") == frozenset()
    assert parse_tabs("ads, To-Me") == {InboxTab.ADS, InboxTab.TO_ME}
    assert parse_tabs(["meetings", "ads,all"]) == {InboxTab.MEETINGS, InboxTab.ADS}
    with pytest.raises(ValidationError):
        parse_tabs("spam")
    assert tabs_param({InboxTab.MEETINGS, InboxTab.TO_ME}) == "to_me,meetings"
    assert tabs_param(()) == ""


# -- T-TAB-02 ----------------------------------------------------------------------------------


def test_t_tab_02_to_me_is_the_to_line_only() -> None:
    mine = ["me@mcgill.ca", "my_name@gmail.com"]
    assert is_to_me("Me <ME@McGill.ca>", mine)
    assert is_to_me("bob@x.org, my_name@gmail.com", mine)
    assert is_to_me("my_name@gmail.com", mine)
    # another address that merely contains mine, or "_" read as a wildcard: no
    assert not is_to_me("notme@mcgill.ca.evil.org, xme@mcgill.ca", mine)
    assert not is_to_me("myXname@gmail.com", mine)
    assert not is_to_me("", mine)
    assert not is_to_me("list@lists.mcgill.ca", mine)
    # Outlook on the web conversations: bare names, matched against the names learned
    assert is_to_me("Hussein Abdallah, Bob Smith", [], ["hussein abdallah"])
    assert not is_to_me("Hussein Abdallah Jr, Bob", [], ["hussein abdallah"])


def test_t_tab_02_to_me_from_parsed_headers() -> None:
    p = parse_message(mail(to="Team <team@lists.x.org>", headers={"Cc": "me@example.org"}))
    assert not is_to_me(", ".join(p.to_addrs), ["me@example.org"])  # only Cc'd
    p = parse_message(mail(to='"Me, Myself" <me@example.org>, bob@x.org'))
    assert is_to_me(", ".join(p.to_addrs), ["me@example.org"])


# -- T-TAB-03 ----------------------------------------------------------------------------------

MAILCHIMP = {
    "List-Unsubscribe": "<https://x.us1.list-manage.com/unsubscribe?u=1>",
    "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    "X-MC-User": "abc123",
    "Precedence": "bulk",
}


@pytest.mark.parametrize(
    ("sender", "subject", "headers", "expected"),
    [
        ("Shop <hello@brand.com>", "Spring collection", MAILCHIMP, True),
        (
            "Amazon <store-news@amazon.com>",
            "Deals picked for you",
            {"List-Unsubscribe": "<mailto:u@amazon.com>"},
            True,
        ),
        (
            "Brand <info@news.brand.com>",
            "This week",
            {"List-Unsubscribe": "<mailto:u@brand.com>"},
            True,
        ),
        (
            "Brand <hello@brand.com>",
            "Our update",
            {"List-Unsubscribe": "<https://brand/u>", "X-SFMC-Stack": "7"},
            True,
        ),
        # a discussion list: people, not ads
        (
            "Bob <bob@uni.edu>",
            "Seminar room change",
            {
                "List-Unsubscribe": "<mailto:x@googlegroups.com>",
                "List-Post": "<mailto:lab@googlegroups.com>",
                "Precedence": "list",
            },
            False,
        ),
        # code-host notifications
        (
            "GitHub <notifications@github.com>",
            "[hussien/mailhub] PR #3",
            {
                "List-Unsubscribe": "<mailto:u@github.com>",
                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                "X-GitHub-Reason": "review_requested",
                "Precedence": "list",
            },
            False,
        ),
        # a bank alert with one-click unsubscribe stays out
        (
            "Bank <alerts@bank.com>",
            "Your statement",
            {"List-Unsubscribe": "<mailto:u@bank.com>", "List-Unsubscribe-Post": "x"},
            False,
        ),
        ("Alice <alice@example.com>", "50% off at the lab sale?", {}, False),
        ("Alice <alice@example.com>", "Paper draft", {}, False),
    ],
)
def test_t_tab_03_ads_from_headers(
    sender: str, subject: str, headers: dict[str, str], expected: bool
) -> None:
    assert (
        parse_message(mail(subject, sender, headers=headers), headers_only=True).is_ad is expected
    )
    assert parse_message(mail(subject, sender, headers=headers)).is_ad is expected


def test_t_tab_03_a_reply_is_not_an_ad() -> None:
    raw = mail(
        "Re: Spring collection",
        "Shop <newsletter@brand.com>",
        headers={"List-Unsubscribe": "<mailto:u@brand.com>", "In-Reply-To": "<a@b>"},
    )
    assert parse_message(raw, headers_only=True).is_ad is False


def test_t_tab_03_without_headers_and_labels() -> None:
    # Outlook on the web copies: the sender and subject only, against a lower bar
    assert is_ad(from_addr="Brand <newsletter@brand.com>", subject="Hi")
    assert is_ad(from_addr="x <bounce@mail.mcsv.net>", subject="Hi")
    assert not is_ad(from_addr="Alice <alice@example.com>", subject="Huge sale today")
    assert not is_ad(
        from_addr="Brand <newsletter@brand.com>",
        subject="Re: hi",
        is_reply=looks_like_reply("Re: hi"),
    )
    # Gmail's Promotions category is an ad outright
    assert is_ad(from_addr="a@b.c", subject="x", labels=["INBOX", "CATEGORY_PROMOTIONS"])
    assert sender_ad_score("") == 0
    assert sender_ad_score("notifications@github.com") < 0
    assert looks_like_reply("AW: Termin") and looks_like_reply("RE[2]: x")
    assert not looks_like_reply("Reminder: x")


# -- T-TAB-04 ----------------------------------------------------------------------------------


def test_t_tab_04_calendar_parts() -> None:
    # Outlook/iCloud: multipart/alternative with a text/calendar part (header-only: unknown)
    full = parse_message(mail("Lab meeting", calendar="REQUEST"))
    assert full.is_meeting and full.calendar_methods == ["REQUEST"]
    assert parse_message(mail("Lab meeting", calendar="CANCEL")).is_meeting
    # Google Calendar: an invite.ics attachment
    assert parse_message(mail("Invitation: Lab meeting", ics_attachment="REQUEST")).is_meeting
    # answers to an invitation are not invitations
    assert not parse_message(mail("Accepted: Lab meeting", calendar="REPLY")).is_meeting
    assert not parse_message(mail("Lab meeting", calendar="REPLY")).is_meeting
    assert not parse_message(mail("Accepted: Lab meeting", calendar="REQUEST")).is_meeting
    assert not parse_message(mail("Lab meeting")).is_meeting


def test_t_tab_04_meeting_headers() -> None:
    exchange = mail("Lab meeting", headers={"Content-Class": "urn:content-classes:calendarmessage"})
    assert parse_message(exchange, headers_only=True).is_meeting
    google = mail(
        "Invitation: Lab meeting @ Tue Mar 10, 2026 (me@example.org)",
        "Google Calendar <calendar-notification@google.com>",
    )
    assert parse_message(google, headers_only=True).is_meeting
    plain = mail("Invitation: give a talk", "Bob <bob@uni.edu>")
    assert not parse_message(plain, headers_only=True).is_meeting


def test_t_tab_04_outlook_web_item_classes() -> None:
    def web(cls: str | None, subject: str = "Lab meeting", **kw: object) -> bool:
        return meeting_from_web(cls, subject=subject, from_addr="a@b.c", **kw)  # type: ignore[arg-type]

    assert web("IPM.Schedule.Meeting.Request")
    assert web("IPM.Note IPM.Schedule.Meeting.Canceled")
    assert not web("IPM.Schedule.Meeting.Resp.Pos")
    assert not web("IPM.Note")
    assert not web(None)
    assert web(None, attachment_types=[("application/octet-stream", "invite.ics")])
    assert not web("IPM.Schedule.Meeting.Request", subject="Declined: Lab meeting")


def test_t_tab_03_gmail_promotions_category() -> None:
    from mailhub.providers.google.gmail import rebuild_headers

    headers = [
        {"name": "From", "value": "Alice <alice@example.com>"},
        {"name": "Subject", "value": "Hi"},
    ]
    promo = rebuild_headers(headers, ["INBOX", "CATEGORY_PROMOTIONS", "UNREAD"])
    assert b"X-Gmail-Labels: CATEGORY_PROMOTIONS" in promo
    assert parse_message(promo, headers_only=True).is_ad
    plain = rebuild_headers(headers, ["INBOX", "CATEGORY_PERSONAL"])
    assert not parse_message(plain, headers_only=True).is_ad


def test_t_tab_04_graph_meeting_messages() -> None:
    from mailhub.providers.graph.mail import synthesize_headers

    base = {"id": "1", "subject": "Lab meeting", "from": {"emailAddress": {"address": "b@x.org"}}}

    def meeting(**kw: object) -> bool:
        return parse_message(synthesize_headers({**base, **kw}), headers_only=True).is_meeting

    assert meeting(**{"@odata.type": "#microsoft.graph.eventMessageRequest"})
    assert meeting(meetingMessageType="meetingCancelled")
    assert not meeting(meetingMessageType="meetingAccepted")
    assert not meeting(**{"@odata.type": "#microsoft.graph.eventMessageResponse"})
    assert not meeting()
