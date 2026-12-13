"""Sprint 2 recipient rules (T-MAIL-03), subjects, threading headers and signatures."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mailhub.domain.compose import (
    Draft,
    build_message,
    quote_text,
    sanitize_signature_html,
    signature_block,
    signature_text,
)
from mailhub.domain.recipients import (
    MAX_REFERENCES,
    cap_references,
    forward_subject,
    invalid_entries,
    parse_addresses,
    reply_recipients,
    reply_subject,
    split_address_field,
    threading_headers,
)

MINE = ["me@a.test", "Me.Too@B.test"]


def emails(values: list[str]) -> list[str]:
    return [a.email.lower() for a in parse_addresses(values)]


def test_t_mail_03_reply_all_excludes_all_own_addresses() -> None:
    r = reply_recipients(
        mode="reply_all",
        from_addr="Carol <carol@ext.test>",
        to="Me <me@a.test>, me.too@b.test, Dan <dan@ext.test>",
        cc="Erin <erin@ext.test>, ME@A.TEST",
        own_addresses=MINE,
    )
    assert emails(r.to) == ["carol@ext.test", "dan@ext.test"]
    assert emails(r.cc) == ["erin@ext.test"]
    assert r.to == ["Carol <carol@ext.test>", "Dan <dan@ext.test>"]  # names kept
    assert r.cc == ["Erin <erin@ext.test>"]


def test_t_mail_03_reply_goes_to_sender_only() -> None:
    r = reply_recipients(
        mode="reply",
        from_addr="carol@ext.test",
        to="me@a.test, dan@ext.test",
        cc="erin@ext.test",
        own_addresses=MINE,
    )
    assert (r.to, r.cc) == (["carol@ext.test"], [])


def test_t_mail_03_reply_to_header_wins_over_from() -> None:
    kw = {
        "from_addr": "Carol <carol@ext.test>",
        "to": "me@a.test, list@lists.test",
        "reply_to": "List <list@lists.test>",
        "own_addresses": MINE,
    }
    assert reply_recipients(mode="reply", **kw).to == ["List <list@lists.test>"]  # type: ignore[arg-type]
    r = reply_recipients(mode="reply_all", **kw)  # type: ignore[arg-type]
    assert r.to == ["List <list@lists.test>"]  # From not added, list not duplicated


def test_t_mail_03_duplicates_case_and_display_names() -> None:
    r = reply_recipients(
        mode="reply_all",
        from_addr="Dan <DAN@ext.test>",
        to='"Dan D." <dan@EXT.test>, frank@ext.test, Frank <FRANK@ext.test>',
        cc="dan@ext.test, frank@ext.test, gina@ext.test, gina@ext.test",
        own_addresses=["  ME@a.test "],
    )
    assert emails(r.to) == ["dan@ext.test", "frank@ext.test"]
    assert emails(r.cc) == ["gina@ext.test"]  # already in To: not repeated in Cc


def test_t_mail_03_empty_results() -> None:
    r = reply_recipients(
        mode="reply_all", from_addr="me@a.test", to="me.too@b.test", own_addresses=MINE
    )
    assert (r.to, r.cc) == ([], [])
    assert reply_recipients(mode="reply", from_addr="", own_addresses=MINE).to == []
    with pytest.raises(ValueError, match="unknown reply mode"):
        reply_recipients(mode="forward", from_addr="x@y.test")


def test_t_mail_03_reply_to_my_own_sent_message_goes_to_its_recipients() -> None:
    r = reply_recipients(
        mode="reply_all",
        from_addr="Me <me@a.test>",
        to="dan@ext.test, me.too@b.test",
        cc="erin@ext.test",
        own_addresses=MINE,
    )
    assert (r.to, r.cc) == (["dan@ext.test"], ["erin@ext.test"])
    assert reply_recipients(
        mode="reply", from_addr="me@a.test", to="dan@ext.test", own_addresses=MINE
    ).to == ["dan@ext.test"]


def test_t_mail_03_parse_tolerates_unquoted_comma_names_and_junk() -> None:
    # Sync stores "Doe, John <j@x>" unquoted; the fragment "Doe" is dropped, the address kept.
    assert emails(["Doe, John <j@x.test>, b@y.test"]) == ["j@x.test", "b@y.test"]
    assert parse_addresses(None) == []
    assert parse_addresses(["", "not an address"]) == []
    assert str(parse_addresses('"Doe, John" <j@x.test>')[0]) == '"Doe, John" <j@x.test>'


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("Plan", "Re: Plan"),
        ("Re: Plan", "Re: Plan"),
        ("RE: Plan", "RE: Plan"),
        ("re[2]: Plan", "re[2]: Plan"),
        ("AW: Plan", "AW: Plan"),
        ("Fwd: Plan", "Re: Fwd: Plan"),
        ("", "Re:"),
        ("Line\r\nbreak", "Re: Line break"),
    ],
)
def test_t_mail_03_reply_subject_prefixed_once(subject: str, expected: str) -> None:
    assert reply_subject(subject) == expected
    assert reply_subject(reply_subject(subject)) == reply_subject(subject)


@pytest.mark.parametrize(
    ("subject", "expected"),
    [("Plan", "Fwd: Plan"), ("Fwd: Plan", "Fwd: Plan"), ("FW: Plan", "FW: Plan"), ("", "Fwd:")],
)
def test_t_mail_03_forward_subject_prefixed_once(subject: str, expected: str) -> None:
    assert forward_subject(subject) == expected
    assert forward_subject(forward_subject(subject)) == forward_subject(subject)


def test_t_mail_03_threading_headers() -> None:
    irt, refs = threading_headers("<c@x>", "<a@x> <b@x>")
    assert irt == "<c@x>" and refs == ["<a@x>", "<b@x>", "<c@x>"]
    assert threading_headers("<a@x>", None) == ("<a@x>", ["<a@x>"])
    assert threading_headers(None, "<a@x>") == (None, ["<a@x>"])
    # Duplicates and the original id repeated inside References.
    assert threading_headers("<b@x>", "<a@x> <b@x> <a@x>")[1] == ["<a@x>", "<b@x>"]


def test_t_mail_03_references_capped_keeping_root() -> None:
    many = " ".join(f"<m{i}@x>" for i in range(50))
    _, refs = threading_headers("<last@x>", many)
    assert len(refs) == MAX_REFERENCES
    assert refs[0] == "<m0@x>" and refs[-1] == "<last@x>" and refs[-2] == "<m49@x>"
    assert cap_references(["<a@x>"]) == ["<a@x>"]


def test_t_mail_03_build_message_does_not_repeat_in_reply_to() -> None:
    irt, refs = threading_headers("<c@x>", "<a@x>")
    d = Draft(
        from_addr="me@a.test",
        to=["dan@ext.test"],
        subject="Re: x",
        text="hi",
        in_reply_to=irt,
        references=refs,
        message_id="<fixed@a.test>",
    )
    m = build_message(d, now=datetime(2026, 3, 2, tzinfo=UTC))
    assert m["References"] == "<a@x> <c@x>"
    assert m["Message-ID"] == "<fixed@a.test>"


def test_split_address_field_respects_quotes_and_keeps_partial_entries() -> None:
    text = '"Doe, John" <j@x.test>; b@y.test,, bo'
    assert split_address_field(text) == ['"Doe, John" <j@x.test>', "b@y.test", "bo"]
    assert split_address_field("") == []
    assert invalid_entries(split_address_field(text)) == ["bo"]
    assert invalid_entries(["a@", "@b", "a@b", "two@x.test, three@x.test"]) == [
        "a@",
        "@b",
        "two@x.test, three@x.test",
    ]


def test_t_acc_03_signature_sanitized() -> None:
    raw = (
        '<p onclick="steal()">Dr. <b>Ada</b></p><script>alert(1)</script>'
        '<a href="javascript:alert(1)">bad</a> <a href="https://ada.test" style="x">site</a>'
        "<img src=x onerror=alert(1)><style>p{}</style><div>Lab &amp; co</div>"
    )
    safe = sanitize_signature_html(raw)
    for bad in ("script", "onclick", "onerror", "javascript", "<img", "style", "alert"):
        assert bad not in safe
    assert "<b>Ada</b>" in safe and '<a href="https://ada.test" rel="noopener">site</a>' in safe
    assert "Lab &amp; co" in safe
    assert signature_text(raw) == "Dr. Ada\nbad site\nLab & co"
    assert signature_block(raw).startswith("\n\n-- \nDr. Ada")
    assert signature_block("") == "" and signature_block("<script>x</script>") == ""
    assert sanitize_signature_html("<b>open") == "<b>open</b>"


def test_quote_text() -> None:
    assert quote_text("a\r\n\r\nb\n") == "> a\n>\n> b"


def test_t_mail_03_mail_from_my_other_account_is_answered_to_that_account() -> None:
    # Home (me@a.test) wrote to Work (me.too@b.test); replying from Work answers Home.
    r = reply_recipients(
        mode="reply",
        from_addr="Me <me@a.test>",
        to="me.too@b.test",
        own_addresses=MINE,
        account_address="me.too@b.test",
    )
    assert r.to == ["Me <me@a.test>"]
    r = reply_recipients(
        mode="reply_all",
        from_addr="me@a.test",
        to="me.too@b.test, dan@ext.test",
        cc="me.too@b.test",
        own_addresses=MINE,
        account_address="me.too@b.test",
    )
    assert (r.to, r.cc) == (["me@a.test", "dan@ext.test"], [])
    # The same mail read in Home's Sent folder answers its recipients instead.
    r = reply_recipients(
        mode="reply_all",
        from_addr="me@a.test",
        to="me.too@b.test, dan@ext.test",
        own_addresses=MINE,
        account_address="me@a.test",
    )
    assert (r.to, r.cc) == (["dan@ext.test"], [])
