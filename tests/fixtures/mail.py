from __future__ import annotations

from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid


def make_raw(
    subject: str,
    *,
    to: str = "me@local.test",
    sender: str = "alice@example.com",
    date: datetime | None = None,
    msgid: str | None = None,
    body: str = "hello",
) -> bytes:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = to
    m["Subject"] = subject
    if date is not None:
        m["Date"] = format_datetime(date)
    m["Message-ID"] = msgid or make_msgid(domain="test.local")
    m.set_content(body)
    return m.as_bytes()
