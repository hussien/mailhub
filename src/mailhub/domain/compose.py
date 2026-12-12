"""Build outgoing MIME messages (T-MAIL-07: inline images as multipart/related with Content-ID)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from typing import cast


@dataclass(frozen=True)
class OutgoingAttachment:
    filename: str
    content_type: str
    data: bytes


@dataclass(frozen=True)
class InlineImage:
    cid: str  # without angle brackets; referenced in HTML as cid:<cid>
    content_type: str
    data: bytes


@dataclass
class Draft:
    from_addr: str
    to: list[str]
    subject: str
    text: str
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    html: str | None = None
    attachments: list[OutgoingAttachment] = field(default_factory=list)
    inline_images: list[InlineImage] = field(default_factory=list)
    in_reply_to: str | None = None
    references: list[str] = field(default_factory=list)


def build_message(draft: Draft, *, now: datetime, domain: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = draft.from_addr
    msg["To"] = ", ".join(draft.to)
    if draft.cc:
        msg["Cc"] = ", ".join(draft.cc)
    msg["Subject"] = draft.subject
    msg["Date"] = format_datetime(now)
    sender_domain = domain or draft.from_addr.rsplit("@", 1)[-1].strip(">") or "mailhub.local"
    msg["Message-ID"] = make_msgid(domain=sender_domain)
    if draft.in_reply_to:
        msg["In-Reply-To"] = draft.in_reply_to
        msg["References"] = " ".join([*draft.references, draft.in_reply_to][-20:])
    msg.set_content(draft.text)
    if draft.html is not None:
        msg.add_alternative(draft.html, subtype="html")
        if draft.inline_images:
            html_part = cast(EmailMessage, msg.get_payload()[1])  # type: ignore[index]
            for img in draft.inline_images:
                maintype, subtype = img.content_type.split("/", 1)
                html_part.add_related(img.data, maintype, subtype, cid=f"<{img.cid}>")
    for att in draft.attachments:
        maintype, subtype = att.content_type.split("/", 1)
        msg.add_attachment(att.data, maintype, subtype, filename=att.filename)
    return msg


def recipients(draft: Draft) -> list[str]:
    return [*draft.to, *draft.cc, *draft.bcc]
