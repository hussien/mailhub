"""Reply, reply-all and forward rules (T-MAIL-03): recipients, subject prefixes, threading.

Pure functions, no I/O. Addresses compare case-insensitively on the address part only;
display names never matter for identity but are kept for display.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from email.utils import formataddr, getaddresses

MAX_REFERENCES = 20
_REPLY_PREFIX = re.compile(r"^\s*(re|aw|sv|antw)(\[\d+\])?\s*:", re.I)
_FWD_PREFIX = re.compile(r"^\s*(fwd?|wg|tr)\s*:", re.I)
_MSGID = re.compile(r"<[^<>\s]+>")
_CRLF = re.compile(r"[\r\n]+")


@dataclass(frozen=True)
class Address:
    name: str
    email: str

    @property
    def key(self) -> str:
        return self.email.strip().lower()

    def __str__(self) -> str:
        return formataddr((self.name, self.email)) if self.name else self.email


@dataclass(frozen=True)
class ReplyRecipients:
    to: list[str]
    cc: list[str]


def parse_addresses(values: str | Iterable[str] | None) -> list[Address]:
    """Parse header-style address lists. Entries without an ``@`` are dropped (they are
    fragments, e.g. of an unquoted display name with a comma)."""
    if values is None:
        return []
    items = [values] if isinstance(values, str) else list(values)
    items = [_CRLF.sub(" ", v) for v in items if v]
    out: list[Address] = []
    for name, addr in getaddresses(items):
        addr = addr.strip()
        if "@" not in addr or any(c.isspace() for c in addr):
            continue
        out.append(Address(name.strip(), addr))
    return out


def dedupe(addresses: Iterable[Address], *, exclude: Iterable[str] = ()) -> list[Address]:
    """Keep the first occurrence of each address; drop addresses whose key is in ``exclude``."""
    seen = {e.strip().lower() for e in exclude}
    out = []
    for a in addresses:
        if a.key in seen:
            continue
        seen.add(a.key)
        out.append(a)
    return out


def reply_recipients(
    *,
    mode: str,
    from_addr: str,
    to: str | Iterable[str] = (),
    cc: str | Iterable[str] = (),
    reply_to: str | Iterable[str] | None = None,
    own_addresses: Iterable[str] = (),
    account_address: str | None = None,
) -> ReplyRecipients:
    """Recipients for a reply (``mode="reply"``) or reply-all (``mode="reply_all"``).

    Reply goes to Reply-To if present, else From. Reply-all adds the original To (into To)
    and Cc (into Cc). The user's own addresses, across every configured account, are removed
    everywhere, except the person being answered: mail one of the user's accounts sent to
    another is answered to that account. If the original came from the account it is stored
    in (``account_address``; a message in Sent), the reply goes to the original To instead.
    """
    if mode not in ("reply", "reply_all"):
        raise ValueError(f"unknown reply mode {mode!r}")
    mine = {a.strip().lower() for a in own_addresses if a.strip()}
    sent_from = {account_address.strip().lower()} if account_address else mine
    primary = parse_addresses(reply_to) or parse_addresses(from_addr)
    orig_to = parse_addresses(to)
    orig_cc = parse_addresses(cc)
    exclude = mine - {a.key for a in primary}
    if primary and all(a.key in sent_from for a in primary):
        primary = orig_to  # replying to my own message: answer its recipients
        orig_to = []
        exclude = mine
    if mode == "reply":
        return ReplyRecipients([str(a) for a in dedupe(primary, exclude=exclude)], [])
    to_list = dedupe([*primary, *orig_to], exclude=exclude)
    cc_list = dedupe(orig_cc, exclude=mine | {a.key for a in to_list})
    return ReplyRecipients([str(a) for a in to_list], [str(a) for a in cc_list])


def reply_subject(subject: str) -> str:
    s = _CRLF.sub(" ", subject or "").strip()
    return s if _REPLY_PREFIX.match(s) else f"Re: {s}".strip()


def forward_subject(subject: str) -> str:
    s = _CRLF.sub(" ", subject or "").strip()
    return s if _FWD_PREFIX.match(s) else f"Fwd: {s}".strip()


def cap_references(ids: list[str], limit: int = MAX_REFERENCES) -> list[str]:
    """Keep the thread root and the most recent ids (RFC 5322 section 3.6.4 advice)."""
    if len(ids) <= limit:
        return ids
    return [ids[0], *ids[-(limit - 1) :]] if limit > 1 else ids[-limit:]


def threading_headers(
    message_id: str | None, references: str | Iterable[str] | None
) -> tuple[str | None, list[str]]:
    """(In-Reply-To, References) for a reply: References is the original References plus the
    original Message-ID, de-duplicated and capped."""
    raw = references if isinstance(references, str) else " ".join(references or [])
    refs = _MSGID.findall(raw or "")
    mid = next(iter(_MSGID.findall(message_id or "")), None)
    if mid is not None:
        refs.append(mid)
    unique = list(dict.fromkeys(refs))
    if mid is not None and unique[-1] != mid:  # an id repeated earlier keeps its last place
        unique = [r for r in unique if r != mid] + [mid]
    return mid, cap_references(unique)


def split_address_field(text: str) -> list[str]:
    """Split what the user typed into an address field into entries, on commas or semicolons
    outside quotes and angle brackets. Incomplete entries are kept (the user may still be
    typing); ``invalid_entries`` reports them before sending."""
    out: list[str] = []
    buf: list[str] = []
    quoted = angle = False
    for ch in _CRLF.sub(" ", text or ""):
        if ch == '"' and not angle:
            quoted = not quoted
        elif ch == "<" and not quoted:
            angle = True
        elif ch == ">" and not quoted:
            angle = False
        elif ch in ",;" and not quoted and not angle:
            out.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    out.append("".join(buf).strip())
    return [e for e in out if e]


def invalid_entries(entries: Iterable[str]) -> list[str]:
    """Entries that are not exactly one address with an ``@``."""
    bad = []
    for e in entries:
        parsed = parse_addresses(e)
        local, _, domain = parsed[0].email.rpartition("@") if len(parsed) == 1 else ("", "", "")
        if not local or not domain:
            bad.append(e)
    return bad
