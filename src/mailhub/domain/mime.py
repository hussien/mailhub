"""Robust MIME parsing for synced mail (T-SYNC-09).

Never raises on bad input: wrong charsets fall back to UTF-8, then Windows-1252/Latin-1;
broken headers are skipped; a missing Message-ID gets a stable synthetic one derived from
the raw bytes, so resyncs map the same message to the same id.
"""

from __future__ import annotations

import hashlib
import html
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses, parsedate_to_datetime

from mailhub.domain.mail_kinds import (
    calendar_method,
    is_ad,
    is_calendar_part,
    meeting_from_headers,
    meeting_from_parts,
)

SYNTHETIC_DOMAIN = "mailhub.local"
_WS = re.compile(r"\s+")
_TAGS = re.compile(r"<(script|style)\b.*?</\1>|<[^>]+>", re.S | re.I)
_MSGID = re.compile(r"<[^<>\s]+>")


@dataclass(frozen=True)
class AttachmentMeta:
    filename: str
    content_type: str
    size: int
    content_id: str | None = None
    inline: bool = False


@dataclass
class ParsedMessage:
    message_id: str
    synthetic_id: bool
    subject: str
    from_addr: str
    to_addrs: list[str]
    cc_addrs: list[str]
    date: datetime | None
    in_reply_to: str | None
    references: list[str]
    text_body: str = ""
    html_body: str = ""
    attachments: list[AttachmentMeta] = field(default_factory=list)
    # Inbox tabs (``domain/mail_kinds.py``): marketing mail, and a meeting invitation. With
    # ``headers_only`` they come from the headers; a full parse also reads calendar parts.
    is_ad: bool = False
    is_meeting: bool = False
    calendar_methods: list[str] = field(default_factory=list)

    @property
    def preview(self) -> str:
        source = self.text_body or html_to_text(self.html_body)
        return _WS.sub(" ", source).strip()[:200]

    @property
    def thread_root(self) -> str:
        """First id of References, else In-Reply-To, else own id. Full threading in Sprint 2."""
        if self.references:
            return self.references[0]
        return self.in_reply_to or self.message_id


def html_to_text(markup: str) -> str:
    return html.unescape(_TAGS.sub(" ", markup))


def decode_bytes(payload: bytes, charset: str | None) -> str:
    for cs in (charset, "utf-8"):
        if not cs:
            continue
        try:
            return payload.decode(cs)
        except (LookupError, UnicodeDecodeError):
            continue
    try:
        return payload.decode("cp1252")
    except UnicodeDecodeError:
        return payload.decode("latin-1")


def _header(msg: Message, name: str) -> str:
    try:
        raw = msg.get(name)
    except Exception:  # malformed header in a lenient parse
        return ""
    if raw is None:
        return ""
    try:
        return _WS.sub(" ", str(make_header(decode_header(str(raw))))).strip()
    except Exception:
        return _WS.sub(" ", str(raw)).strip()


def _addresses(msg: Message, name: str) -> list[str]:
    value = _header(msg, name)
    if not value:
        return []
    out = []
    for display, addr in getaddresses([value]):
        if addr:
            out.append(f"{display} <{addr}>" if display else addr)
    return out


def _msgids(value: str) -> list[str]:
    return _MSGID.findall(value or "")


def _date(msg: Message) -> datetime | None:
    value = _header(msg, "Date")
    if not value:
        return None
    try:
        d = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if d is None:
        return None
    return d.replace(tzinfo=UTC) if d.tzinfo is None else d.astimezone(UTC)


def synthetic_message_id(raw: bytes) -> str:
    return f"<{hashlib.sha256(raw).hexdigest()[:32]}@{SYNTHETIC_DOMAIN}>"


@dataclass(frozen=True)
class _Leaf:
    ctype: str
    disp: str
    filename: str | None
    payload: bytes
    is_body: bool
    content_id: str | None
    charset: str | None
    ctype_header: str = ""


def _leaves(msg: Message) -> Iterator[_Leaf]:
    """Every non-multipart part, in walk order, classified as body text or attachment."""
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = (part.get("Content-Disposition") or "").split(";")[0].strip().lower()
        try:
            filename = part.get_filename()
        except Exception:
            filename = None
        if filename:
            filename = _header_text(filename)
        try:
            payload = part.get_payload(decode=True) or b""
        except Exception:
            payload = b""
        if not isinstance(payload, bytes):
            payload = str(payload).encode("utf-8", "replace")
        is_body = disp != "attachment" and not filename and ctype in ("text/plain", "text/html")
        cid = part.get("Content-ID")
        yield _Leaf(
            ctype=ctype,
            disp=disp,
            filename=filename,
            payload=payload,
            is_body=is_body,
            content_id=cid.strip() if cid else None,
            charset=part.get_content_charset(),
            ctype_header=str(part.get("Content-Type") or ""),
        )


def _walk_parts(msg: Message, out: ParsedMessage) -> None:
    for leaf in _leaves(msg):
        if leaf.is_body:
            text = decode_bytes(leaf.payload, leaf.charset)
            if leaf.ctype == "text/plain" and not out.text_body:
                out.text_body = text
            elif leaf.ctype == "text/html" and not out.html_body:
                out.html_body = text
            continue
        if is_calendar_part(leaf.ctype, leaf.filename or ""):
            out.calendar_methods.append(calendar_method(leaf.payload, leaf.ctype_header))
        out.attachments.append(
            AttachmentMeta(
                filename=leaf.filename or f"part.{leaf.ctype.split('/')[-1]}",
                content_type=leaf.ctype,
                size=len(leaf.payload),
                content_id=leaf.content_id,
                inline=leaf.disp == "inline"
                or (bool(leaf.content_id) and leaf.disp != "attachment"),
            )
        )


def attachment_bytes(raw: bytes, index: int) -> bytes | None:
    """The decoded bytes of ``parse_message(raw).attachments[index]``, or None if there is
    no such attachment. Uses the same walk as ``parse_message``, so indexes always agree."""
    if index < 0:
        return None
    try:
        msg: Message = message_from_bytes(raw, policy=policy.compat32)
    except Exception:  # pragma: no cover - compat32 is very lenient
        return None
    n = 0
    for leaf in _leaves(msg):
        if leaf.is_body:
            continue
        if n == index:
            return leaf.payload
        n += 1
    return None


def _header_text(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def parse_message(raw: bytes, *, headers_only: bool = False) -> ParsedMessage:
    try:
        msg: Message = message_from_bytes(raw, policy=policy.compat32)
    except Exception:  # pragma: no cover - compat32 is very lenient
        msg = Message()
    ids = _msgids(_header(msg, "Message-ID"))
    synthetic = not ids
    parsed = ParsedMessage(
        message_id=ids[0] if ids else synthetic_message_id(raw),
        synthetic_id=synthetic,
        subject=_header(msg, "Subject"),
        from_addr=(_addresses(msg, "From") or [""])[0],
        to_addrs=_addresses(msg, "To"),
        cc_addrs=_addresses(msg, "Cc"),
        date=_date(msg),
        in_reply_to=next(iter(_msgids(_header(msg, "In-Reply-To"))), None),
        references=_msgids(_header(msg, "References")),
    )

    def header(name: str) -> str:
        return _header(msg, name)

    parsed.is_ad = is_ad(
        from_addr=parsed.from_addr,
        subject=parsed.subject,
        header=header,
        header_names=_header_names(msg),
        is_reply=bool(parsed.in_reply_to),
    )
    parsed.is_meeting = meeting_from_headers(
        header, subject=parsed.subject, from_addr=parsed.from_addr
    )
    if not headers_only:
        _walk_parts(msg, parsed)
        from_parts = meeting_from_parts(parsed.calendar_methods, subject=parsed.subject)
        if from_parts is not None:
            parsed.is_meeting = from_parts
    return parsed


def _header_names(msg: Message) -> list[str]:
    try:
        return [str(k) for k in msg]
    except Exception:  # pragma: no cover - compat32 keeps whatever it parsed
        return []
