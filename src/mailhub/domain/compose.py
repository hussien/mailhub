"""Build outgoing MIME messages (T-MAIL-07: inline images as multipart/related with Content-ID)."""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from html.parser import HTMLParser
from typing import cast

from mailhub.domain.recipients import cap_references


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
    # Fixed Message-ID (e.g. reserved by a draft so a repeated send is the same message).
    message_id: str | None = None


def build_message(draft: Draft, *, now: datetime, domain: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = draft.from_addr
    msg["To"] = ", ".join(draft.to)
    if draft.cc:
        msg["Cc"] = ", ".join(draft.cc)
    msg["Subject"] = draft.subject
    msg["Date"] = format_datetime(now)
    sender_domain = domain or draft.from_addr.rsplit("@", 1)[-1].strip(">") or "mailhub.local"
    msg["Message-ID"] = draft.message_id or make_msgid(domain=sender_domain)
    if draft.in_reply_to:
        msg["In-Reply-To"] = draft.in_reply_to
        refs = [r for r in draft.references if r != draft.in_reply_to]
        msg["References"] = " ".join(cap_references([*refs, draft.in_reply_to]))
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


# -- signatures and quoting ----------------------------------------------------------------

SIGNATURE_SEPARATOR = "-- "
_ALLOWED_TAGS = frozenset({"a", "b", "br", "div", "em", "i", "p", "span", "strong", "u"})
_VOID_TAGS = frozenset({"br"})
_DROP_CONTENT = frozenset({"script", "style", "iframe", "object", "embed", "template", "noscript"})
_BLOCK_TAGS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"})
_SAFE_SCHEMES = ("http://", "https://", "mailto:")


class _SignatureParser(HTMLParser):
    """Allow-list sanitizer: keeps a few formatting tags, ``a href`` with safe schemes,
    drops every other tag, every attribute and the content of script-like elements."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.html: list[str] = []
        self.text: list[str] = []
        self.open: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _DROP_CONTENT:
            self.skip += 1
            return
        if self.skip:
            return
        if tag in _BLOCK_TAGS:
            self.text.append("\n")
        if tag not in _ALLOWED_TAGS:
            return
        if tag == "a":
            href = next((v for k, v in attrs if k == "href" and v), "")
            href = "".join(href.split())  # "java\nscript:" tricks
            if href.lower().startswith(_SAFE_SCHEMES):
                self.html.append(f'<a href="{html.escape(href, quote=True)}" rel="noopener">')
            else:
                self.html.append("<a>")
        else:
            self.html.append(f"<{tag}>")
        if tag not in _VOID_TAGS:
            self.open.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag in self.open and tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in _DROP_CONTENT:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag in _BLOCK_TAGS and tag != "br":
            self.text.append("\n")
        if tag in self.open:
            while self.open:
                t = self.open.pop()
                self.html.append(f"</{t}>")
                if t == tag:
                    break

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        self.html.append(html.escape(data, quote=False))
        self.text.append(data)

    def finish(self) -> None:
        self.close()
        while self.open:
            self.html.append(f"</{self.open.pop()}>")


def sanitize_signature_html(markup: str) -> str:
    """Safe HTML for a signature: no scripts, event handlers, styles or unsafe links."""
    p = _SignatureParser()
    p.feed(markup or "")
    p.finish()
    return "".join(p.html)


def signature_text(markup: str) -> str:
    """Plain-text form of a signature (block tags become line breaks)."""
    p = _SignatureParser()
    p.feed(markup or "")
    p.finish()
    lines = [" ".join(line.split()) for line in "".join(p.text).splitlines()]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip("\n")


def signature_block(markup: str) -> str:
    """The text appended to a body for a signature ("-- " separator), or "" if none."""
    text = signature_text(markup)
    return f"\n\n{SIGNATURE_SEPARATOR}\n{text}" if text else ""


def quote_text(text: str) -> str:
    lines = (text or "").replace("\r\n", "\n").rstrip("\n").split("\n")
    return "\n".join(">" if not line else f"> {line}" for line in lines)
