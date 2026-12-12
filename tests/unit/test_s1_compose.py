from __future__ import annotations

from datetime import UTC, datetime

from mailhub.domain.compose import Draft, build_message, recipients


def test_reply_headers_and_recipients() -> None:
    d = Draft(
        from_addr="me@uni.edu",
        to=["a@x.org"],
        cc=["b@y.org"],
        bcc=["c@z.org"],
        subject="Re: plan",
        text="ok",
        in_reply_to="<p2@x>",
        references=["<p1@x>"],
    )
    m = build_message(d, now=datetime(2026, 3, 2, tzinfo=UTC))
    assert m["In-Reply-To"] == "<p2@x>" and m["References"] == "<p1@x> <p2@x>"
    assert m["Message-ID"].endswith("@uni.edu>")
    assert "Bcc" not in m
    assert recipients(d) == ["a@x.org", "b@y.org", "c@z.org"]
