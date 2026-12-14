"""Read-only copies of mail from Outlook on the web: the batch format and its rules.

The desktop window collects messages from the signed-in Outlook on the web page of a web account
(what the page itself loads, in its own browser profile) and posts them to the mailhub server in
batches. mailhub never sees the site's password, cookies or tokens: only message fields.

A batch is plain JSON, validated here before anything is stored::

    {"folder": "inbox",                      # only the folders in COLLECTED_FOLDERS
     "source": "json" | "page",              # the page's own data, or read off the page
     "listing": {"oldest": "<ISO time>"} | null,
     "messages": [{
        "remote_id": "<Outlook item id>" or "conv:<conversation id>",
        "conversation_id": str | null,
        "open_id": str | null,               # item id to open the message in Outlook
        "internet_message_id": str | null,
        "subject": str, "from": {"name": str, "email": str},
        "to": [{"name", "email"}], "cc": [...],
        "date": "<ISO 8601 with offset>",
        "preview": str, "is_read": bool, "is_flagged": bool, "has_attachments": bool,
        "body": {"type": "html" | "text", "content": str} | null,
        "attachments": [{"name": str, "size": int, "content_type": str, "inline": bool,
                         "content_id": str | null, "ref": str | null}],  # optional
        "item_class": "IPM.Note" | "IPM.Schedule.Meeting.Request ..." | null   # optional
     }]}

``listing`` is set when the batch is a complete folder listing from the newest message down to
``oldest``: copies in that folder within that range that the listing lacks were deleted or moved
in Outlook, so they are removed here too. A ``conv:`` row stands for a whole conversation until
its own messages are collected (Outlook lists conversations, and the messages come when one is
opened).

``attachments`` is what Outlook's own answer listed for the item (no bytes: ``ref`` is Outlook's
attachment id). Absent means "not known" (listings do not carry them); a list replaces what was
known. Each entry is checked on its own: a malformed one is left out, never an error.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from mailhub.domain.errors import ValidationError
from mailhub.domain.web_accounts import is_loopback_host, is_outlook_url

CONV_PREFIX = "conv:"
MAX_BATCH = 200
MAX_ID = 500
MAX_SUBJECT = 2000
MAX_PREVIEW = 300
MAX_ADDRESSES = 100
MAX_BODY = 2_000_000  # characters
MAX_ATTACHMENTS = 50  # per message
MAX_ATT_NAME = 500
MAX_CONTENT_TYPE = 200
MAX_CONTENT_ID = 500
MAX_ATT_REF = 1000
MAX_ATT_SIZE = 2**31 - 1
DEFAULT_CONTENT_TYPE = "application/octet-stream"
SOURCES = ("json", "page")
# Web account config: the names Outlook shows for the account's own address (newest first),
# so "To me" works on conversation copies, which carry recipient names only.
SELF_NAMES_KEY = "self_names"
COLLECT_KEY = "collect"  # web account config: copy its mail into the unified inbox (default on)


def collects(config: dict[str, Any]) -> bool:
    """Whether a web account's mail is copied into the unified inbox. Set when the account is
    added (on for Outlook on the web) and by its switch; accounts added before this feature
    count as on when they are Outlook on the web."""
    default = is_outlook_url(str(config.get("web_url", "")))
    return bool(config.get(COLLECT_KEY, default))


@dataclass(frozen=True)
class WebFolder:
    key: str  # Outlook's distinguished folder name and the path in its web address
    name: str
    role: str


COLLECTED_FOLDERS: dict[str, WebFolder] = {
    f.key: f for f in (WebFolder("inbox", "Inbox", "inbox"),)
}


@dataclass(frozen=True)
class Address:
    name: str
    email: str

    def header(self) -> str:
        if self.name and self.name != self.email:
            return f'"{self.name}" <{self.email}>' if self.email else self.name
        return self.email


@dataclass(frozen=True)
class CollectedAttachment:
    """One attachment Outlook listed for an item (its bytes stay with Outlook)."""

    name: str
    size: int = 0
    content_type: str = DEFAULT_CONTENT_TYPE
    inline: bool = False
    content_id: str | None = None
    ref: str | None = None  # Outlook's attachment id


@dataclass(frozen=True)
class CollectedMessage:
    remote_id: str
    subject: str
    sender: Address
    date: datetime
    conversation_id: str | None = None
    open_id: str | None = None
    internet_message_id: str | None = None
    to: tuple[Address, ...] = ()
    cc: tuple[Address, ...] = ()
    preview: str = ""
    is_read: bool = True
    is_flagged: bool = False
    has_attachments: bool = False
    body_type: str | None = None  # "html" or "text" when the body was collected
    body: str | None = None
    # None: not known (left as it is); a tuple (maybe empty): what Outlook listed.
    attachments: tuple[CollectedAttachment, ...] | None = None
    # Outlook's item class ("IPM.Note", "IPM.Schedule.Meeting.Request"); for a conversation,
    # the item classes of its messages joined with spaces. None: not known.
    item_class: str | None = None

    @property
    def is_conversation(self) -> bool:
        return self.remote_id.startswith(CONV_PREFIX)

    @property
    def message_id_header(self) -> str:
        """The Message-ID, or a stable stand-in made from the Outlook id."""
        if self.internet_message_id:
            return self.internet_message_id
        digest = hashlib.sha256(self.remote_id.encode()).hexdigest()[:32]
        return f"<owa.{digest}@web.mailhub>"

    @property
    def thread_key(self) -> str | None:
        return f"owa:{self.conversation_id}" if self.conversation_id else None


@dataclass(frozen=True)
class CollectedBatch:
    folder: WebFolder
    source: str
    messages: tuple[CollectedMessage, ...] = field(default=())
    listing_oldest: datetime | None = None


def _text(value: Any, limit: int, what: str, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValidationError(f"{what} must be text")
    value = value.replace("\x00", "").strip()
    if required and not value:
        raise ValidationError(f"{what} is missing")
    return str(value[:limit])


def _ident(value: Any, what: str, *, required: bool = False) -> str | None:
    if value is None or value == "":
        if required:
            raise ValidationError(f"{what} is missing")
        return None
    if not isinstance(value, str) or len(value) > MAX_ID or not value.isprintable():
        raise ValidationError(f"{what} is not a valid id")
    return value


def _bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def parse_time(value: Any, what: str = "date") -> datetime:
    if not isinstance(value, str) or not value:
        raise ValidationError(f"{what} is missing")
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError(f"{what} is not an ISO 8601 time") from exc
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)  # Outlook sends UTC times
    return t.astimezone(UTC)


def _address(value: Any) -> Address | None:
    if not isinstance(value, dict):
        return None
    name = _text(value.get("name"), 300, "name")
    email = _text(value.get("email"), 320, "email address")
    if any(c in email for c in '\r\n<>" ') or (email and "@" not in email):
        email = ""
    name = name.replace("\r", " ").replace("\n", " ")
    if not (name or email):
        return None
    return Address(name, email)


def _addresses(value: Any) -> tuple[Address, ...]:
    if not isinstance(value, list):
        return ()
    out = [a for a in (_address(v) for v in value[:MAX_ADDRESSES]) if a is not None]
    return tuple(out)


_CONTENT_TYPE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def _opt_ident(value: Any, limit: int) -> tuple[bool, str | None]:
    """(ok, value) for an optional printable id of at most ``limit`` characters."""
    if value is None or value == "":
        return True, None
    if not isinstance(value, str) or len(value) > limit or not value.isprintable():
        return False, None
    return True, value


def parse_attachment(raw: Any) -> CollectedAttachment | None:
    """One entry of a message's ``attachments``, or None when it is malformed."""
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    if name is None:
        name = ""
    if not isinstance(name, str):
        return None
    name = _CONTROL.sub(" ", name).strip()[:MAX_ATT_NAME]
    size = raw.get("size", 0)
    if size is None:
        size = 0
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return None
    ctype = raw.get("content_type")
    if ctype is not None and not isinstance(ctype, str):
        return None
    ctype = (ctype or "").split(";", 1)[0].strip().lower()
    if len(ctype) > MAX_CONTENT_TYPE or not _CONTENT_TYPE.match(ctype):
        ctype = DEFAULT_CONTENT_TYPE
    inline = raw.get("inline", False)
    if inline is None:
        inline = False
    if not isinstance(inline, bool):
        return None
    ok_cid, content_id = _opt_ident(raw.get("content_id"), MAX_CONTENT_ID)
    ok_ref, ref = _opt_ident(raw.get("ref"), MAX_ATT_REF)
    if not (ok_cid and ok_ref) or not (name or ref):
        return None
    return CollectedAttachment(name, min(size, MAX_ATT_SIZE), ctype, inline, content_id, ref)


def parse_attachments(raw: Any) -> tuple[CollectedAttachment, ...] | None:
    """A message's ``attachments``: None when absent or not a list (not known), else the
    well-formed entries (at most MAX_ATTACHMENTS)."""
    if not isinstance(raw, list):
        return None
    out = []
    for item in raw[:MAX_ATTACHMENTS]:
        a = parse_attachment(item)
        if a is not None:
            out.append(a)
    return tuple(out)


_ITEM_CLASS = re.compile(r"^[A-Za-z0-9.]{1,100}$")


def _item_class(value: Any) -> str | None:
    """Outlook item classes, space separated; anything else is left out."""
    if not isinstance(value, str):
        return None
    classes = [c for c in value.split()[:20] if _ITEM_CLASS.match(c)]
    return " ".join(dict.fromkeys(classes)) or None


def parse_message(raw: Any) -> CollectedMessage:
    if not isinstance(raw, dict):
        raise ValidationError("a message must be an object")
    remote_id = _ident(raw.get("remote_id"), "remote_id", required=True)
    assert remote_id is not None
    body_type: str | None = None
    body: str | None = None
    b = raw.get("body")
    if isinstance(b, dict) and isinstance(b.get("content"), str):
        body_type = "html" if b.get("type") == "html" else "text"
        body = b["content"].replace("\x00", "")[:MAX_BODY]
    mid = _ident(raw.get("internet_message_id"), "internet_message_id")
    if mid is not None and not (mid.startswith("<") and mid.endswith(">")):
        mid = f"<{mid.strip('<>')}>"
    return CollectedMessage(
        remote_id=remote_id,
        subject=_text(raw.get("subject"), MAX_SUBJECT, "subject").replace("\n", " "),
        sender=_address(raw.get("from")) or Address("", ""),
        date=parse_time(raw.get("date")),
        conversation_id=_ident(raw.get("conversation_id"), "conversation_id"),
        open_id=_ident(raw.get("open_id"), "open_id"),
        internet_message_id=mid,
        to=_addresses(raw.get("to")),
        cc=_addresses(raw.get("cc")),
        preview=" ".join(_text(raw.get("preview"), 2000, "preview").split())[:MAX_PREVIEW],
        is_read=_bool(raw.get("is_read"), True),
        is_flagged=_bool(raw.get("is_flagged"), False),
        has_attachments=_bool(raw.get("has_attachments"), False),
        body_type=body_type,
        body=body,
        item_class=_item_class(raw.get("item_class")),
        attachments=parse_attachments(raw.get("attachments")),
    )


def parse_batch(raw: Any) -> CollectedBatch:
    """Validate a batch from the desktop window (ValidationError when malformed)."""
    if not isinstance(raw, dict):
        raise ValidationError("the batch must be an object")
    folder = COLLECTED_FOLDERS.get(str(raw.get("folder", "")))
    if folder is None:
        raise ValidationError("unknown folder")
    source = raw.get("source", "json")
    if source not in SOURCES:
        raise ValidationError("unknown source")
    items = raw.get("messages", [])
    if not isinstance(items, list) or len(items) > MAX_BATCH:
        raise ValidationError(f"a batch has at most {MAX_BATCH} messages")
    messages: dict[str, CollectedMessage] = {}
    for item in items:
        m = parse_message(item)
        messages[m.remote_id] = m  # the last copy of a repeated id wins
    listing = raw.get("listing")
    oldest = None
    if isinstance(listing, dict) and listing.get("oldest"):
        oldest = parse_time(listing["oldest"], "listing.oldest")
    return CollectedBatch(folder, str(source), tuple(messages.values()), oldest)


def collect_base(site_url: str, *, allow_loopback_http: bool = False) -> str | None:
    """Where the site's mail pages live (``https://outlook.office.com/mail``), or None when
    mail cannot be collected from this web account (not Outlook on the web). A loopback http
    site counts only with ``allow_loopback_http`` (tests)."""
    p = urlsplit(site_url)
    host = (p.hostname or "").lower()
    if not (is_outlook_url(site_url) or (allow_loopback_http and is_loopback_host(host))):
        return None
    path = p.path
    i = path.find("/mail")
    prefix = path[:i] if i >= 0 else ""
    return urlunsplit((p.scheme, p.netloc, prefix.rstrip("/") + "/mail", "", ""))


def site_root(base: str) -> str:
    """The site's root from its mail pages' address (``https://outlook.office.com``)."""
    return base[: -len("/mail")] if base.endswith("/mail") else base


def calendar_compose_prefix(base: str) -> str:
    """Outlook's filled-in new-event form lives under this address."""
    return site_root(base) + "/calendar/deeplink/compose?"


def calendar_url(base: str) -> str:
    """Outlook on the web's calendar (month view)."""
    return site_root(base) + "/calendar/view/month"


def folder_url(base: str, folder: str) -> str:
    return f"{base}/{quote(folder, safe='')}"


def item_url(base: str, folder: str, open_id: str) -> str:
    """The Outlook on the web address that opens one message (its reading pane)."""
    return f"{base}/{quote(folder, safe='')}/id/{quote(open_id, safe='')}"
