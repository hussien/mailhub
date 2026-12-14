"""Inbox tabs: All, To me, Ads and Meetings. Which tab a message belongs to. Pure, no I/O.

The tabs sit above the message list. Any number of them can be on at once; the list then
shows the messages of ANY of them (a union). No tab on, or "All", shows everything. The tabs
add to the account selection, the folder, the other filters and search; they never widen them.

* **To me**: one of the user's own addresses is in the message's To line (Cc, Bcc or a mailing
  list address does not count). The addresses are those of every account in mailhub, so mail
  to the McGill address that arrives forwarded in Gmail still counts. Outlook on the web copies
  of whole conversations carry only recipient names: for those, the names the account was seen
  with on its own messages count too (``WebMailService`` learns them).
* **Ads**: marketing and promotional mail, scored from the headers: a ``List-Unsubscribe``
  header (with one-click ``List-Unsubscribe-Post``), ``Precedence: bulk``, the campaign headers
  of email-marketing services, marketing senders (``newsletter@``, ``news.brand.com``, the
  services' own sending domains) and sale words in the subject. Discussion lists (a
  ``List-Post`` header), replies and notification senders (``notifications@github.com``) count
  against it. Gmail's own Promotions category (``CATEGORY_PROMOTIONS``, passed by the Gmail
  adapter as an ``X-Gmail-Labels`` header line) is an ad outright.
* **Meetings**: meeting invitations, their updates and cancellations: a ``text/calendar`` or
  ``.ics`` part (its METHOD is not REPLY or COUNTER), Exchange's
  ``Content-Class: urn:content-classes:calendarmessage``, Google Calendar's invitation mail and,
  for Outlook on the web copies, the item class ``IPM.Schedule.Meeting.Request`` or
  ``.Canceled``. Answers to an invitation ("Accepted: ...") are not invitations.

The flags are worked out once, when a message is stored (``message.is_ad``, ``is_meeting``),
and again with the full message when its body is downloaded. "To me" is a query, because it
depends on which accounts exist.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from email.utils import parseaddr

from mailhub.domain.errors import ValidationError


class InboxTab(enum.StrEnum):
    TO_ME = "to_me"
    ADS = "ads"
    MEETINGS = "meetings"


ALL = "all"
TAB_LABELS: dict[InboxTab, str] = {
    InboxTab.TO_ME: "To me",
    InboxTab.ADS: "Ads",
    InboxTab.MEETINGS: "Meetings",
}
TAB_HINTS: dict[InboxTab, str] = {
    InboxTab.TO_ME: "Mail with one of your own addresses in To",
    InboxTab.ADS: "Newsletters, promotions and other marketing mail",
    InboxTab.MEETINGS: "Meeting invitations, updates and cancellations",
}


def parse_tabs(raw: str | Iterable[str] | None) -> frozenset[InboxTab]:
    """``"to_me,ads"`` (or a list of such values) to the set of tabs. Empty or ``all`` is no
    tab, which shows everything. An unknown name is an error."""
    if raw is None:
        return frozenset()
    parts = raw.split(",") if isinstance(raw, str) else [p for r in raw for p in r.split(",")]
    out: set[InboxTab] = set()
    for p in parts:
        key = p.strip().lower().replace("-", "_")
        if not key or key == ALL:
            continue
        try:
            out.add(InboxTab(key))
        except ValueError as exc:
            raise ValidationError(f"unknown inbox tab {p.strip()!r}") from exc
    return frozenset(out)


def tabs_param(tabs: Iterable[InboxTab]) -> str:
    """The tabs as a query-string value, in a fixed order."""
    chosen = set(tabs)
    return ",".join(t.value for t in InboxTab if t in chosen)


@dataclass(frozen=True)
class MailKinds:
    ad: bool = False
    meeting: bool = False


# -- ads --------------------------------------------------------------------------------------

AD_THRESHOLD = 3  # with the message's headers
AD_THRESHOLD_NO_HEADERS = 2  # Outlook on the web copies: sender and subject only

# Campaign headers of email-marketing services (lower case; a prefix ends with "-").
_ESP_HEADERS = (
    "x-mc-user",  # Mailchimp
    "x-mailchimp-",
    "x-campaign",  # X-Campaign, X-CampaignID, X-Campaign-Id
    "x-campaignid",
    "x-mailjet-campaign",
    "x-sfmc-stack",  # Salesforce Marketing Cloud
    "x-mkto-",  # Marketo
    "x-marketo-",
    "x-hs-",  # HubSpot
    "x-klaviyo-",
    "x-braze-",
    "x-sib-id",  # Brevo (Sendinblue)
    "x-constantcontact-",
    "x-cm-",  # Campaign Monitor
    "x-emarsys-",
    "x-iterable-",
)
# Sending domains of email-marketing services (the address or Return-Path ends with one).
_ESP_DOMAINS = (
    "mcsv.net",
    "mcdlv.net",
    "rsgsv.net",
    "mailchimpapp.net",
    "list-manage.com",
    "exacttarget.com",
    "hubspotemail.net",
    "hs-email.net",
    "klaviyomail.com",
    "mktomail.com",
    "createsend.com",
    "cmail19.com",
    "cmail20.com",
    "sendinblue.com",
    "brevosend.com",
    "constantcontact.com",
    "ccsend.com",
    "emarsys.net",
    "e.customeriomail.com",
)
_MARKETING_LOCAL = frozenset(
    {
        "newsletter",
        "newsletters",
        "news",
        "marketing",
        "promo",
        "promos",
        "promotion",
        "promotions",
        "offers",
        "offer",
        "deals",
        "deal",
        "sales",
        "shop",
        "store",
        "specials",
        "campaign",
        "campaigns",
        "mailer",
        "digest",
    }
)
_MARKETING_SUBDOMAINS = (
    "news.",
    "newsletter.",
    "newsletters.",
    "email.",
    "e.",
    "em.",
    "mkt.",
    "marketing.",
    "promo.",
    "offers.",
    "deals.",
    "engage.",
    "go.",
)
_NOTIFICATION_LOCAL = frozenset(
    {
        "notifications",
        "notification",
        "notify",
        "alerts",
        "alert",
        "security",
        "calendar",
        "support",
        "billing",
        "receipts",
        "receipt",
        "orders",
        "order",
        "auto",
        "confirm",
    }
)
_NOTIFICATION_HEADERS = ("x-github-reason", "x-gitlab-", "x-jira-", "x-atlassian-", "x-bugzilla-")
_PROMO_SUBJECT = re.compile(
    r"(\d{1,3}\s?% off|\bsale\b|\bdeals?\b|\bdiscount|\bcoupon|\bpromo(code)?\b|free shipping"
    r"|limited[- ]time|last chance|\bexclusive offer|\bshop now\b|\bblack friday\b"
    r"|\bcyber monday\b|\bnewsletter\b|\bsave \$?\d)",
    re.I,
)
_TOKEN_SPLIT = re.compile(r"[._+\-]+")
GMAIL_PROMOTIONS = "CATEGORY_PROMOTIONS"


def _email_of(addr: str) -> str:
    return parseaddr(addr or "")[1].strip().lower()


_REPLY = re.compile(r"^\s*(re|aw|sv|antw|r|rif|ref|res)\s*(\[\d+\])?\s*:", re.I)


def looks_like_reply(subject: str) -> bool:
    """ "Re: ..." and its translations (copies without an In-Reply-To header)."""
    return bool(_REPLY.match(subject or ""))


def sender_ad_score(from_addr: str) -> int:
    """Points from the sender alone: a marketing service's domain, a marketing mailbox or
    subdomain (``newsletter@``, ``news.brand.com``) count for it, notification mailboxes
    (``notifications@``, ``alerts@``) against it."""
    email = _email_of(from_addr)
    if "@" not in email:
        return 0
    local, _, domain = email.rpartition("@")
    if any(domain == d or domain.endswith("." + d) for d in _ESP_DOMAINS):
        return 3
    tokens = {t for t in _TOKEN_SPLIT.split(local) if t}
    score = 0
    subdomain = domain.startswith(_MARKETING_SUBDOMAINS) and domain.count(".") >= 2
    if tokens & _MARKETING_LOCAL or subdomain:
        score += 2
    if tokens & _NOTIFICATION_LOCAL:
        score -= 2
    return score


def subject_ad_score(subject: str) -> int:
    return 1 if _PROMO_SUBJECT.search(subject or "") else 0


HeaderGetter = Callable[[str], str]


def _any_header(names: list[str], patterns: tuple[str, ...]) -> bool:
    # A pattern ending in "-" is a prefix (X-Mailchimp-Id), any other an exact name.
    return any(n.startswith(p) if p.endswith("-") else n == p for n in names for p in patterns)


def header_names_ad_score(names: Iterable[str]) -> int:
    """Campaign headers of a marketing service count for an ad, those of issue trackers and
    code hosts (their notifications) against it."""
    lowered = [n.lower() for n in names]
    score = 3 if _any_header(lowered, _ESP_HEADERS) else 0
    if _any_header(lowered, _NOTIFICATION_HEADERS):
        score -= 2
    return score


def is_ad(
    *,
    from_addr: str,
    subject: str,
    header: HeaderGetter | None = None,
    header_names: Iterable[str] = (),
    is_reply: bool = False,
    labels: Iterable[str] = (),
) -> bool:
    """Whether a message is marketing mail. ``header`` reads one header (``""`` when absent);
    without it (Outlook on the web copies) only the sender and the subject are scored, against
    a lower bar."""
    if any(label.upper() == GMAIL_PROMOTIONS for label in labels):
        return True
    score = sender_ad_score(from_addr) + subject_ad_score(subject)
    if is_reply:
        score -= 3
    if header is None:
        return score >= AD_THRESHOLD_NO_HEADERS
    gmail = [x.strip().upper() for x in header("X-Gmail-Labels").split(",")]
    if GMAIL_PROMOTIONS in gmail:
        return True
    if header("List-Unsubscribe"):
        score += 2
        if header("List-Unsubscribe-Post"):
            score += 1
    if header("Precedence").strip().lower() in ("bulk", "junk"):
        score += 1
    if header("List-Post"):  # a discussion list (Google Groups, Mailman): people, not ads
        score -= 3
    score += header_names_ad_score(header_names)
    if sender_ad_score(header("Return-Path")) >= 3 or sender_ad_score(header("Sender")) >= 3:
        score += 3
    return score >= AD_THRESHOLD


# -- meetings ---------------------------------------------------------------------------------

CALENDAR_TYPES = frozenset({"text/calendar", "application/ics", "text/x-vcalendar"})
_CALENDAR_MESSAGE = "urn:content-classes:calendarmessage"
_ANSWER_SUBJECT = re.compile(
    r"^\s*(accepted|declined|tentative|tentatively accepted|accepté|refusé|provisoire)\s*:",
    re.I,
)
_GOOGLE_INVITE_SUBJECT = re.compile(
    r"^\s*(updated invitation|invitation|canceled event|cancelled event"
    r"|updated event|event canceled)\b.*:",
    re.I,
)
_GOOGLE_CALENDAR_SENDERS = ("calendar-notification@google.com",)
_ANSWER_METHODS = frozenset({"REPLY", "COUNTER", "DECLINECOUNTER", "REFRESH"})
_METHOD_LINE = re.compile(rb"^METHOD:\s*([A-Za-z-]+)", re.M | re.I)
_METHOD_PARAM = re.compile(r"method\s*=\s*\"?([A-Za-z-]+)", re.I)
MEETING_ITEM_CLASSES = ("IPM.Schedule.Meeting.Request", "IPM.Schedule.Meeting.Canceled")


def is_calendar_part(content_type: str, filename: str = "") -> bool:
    return content_type.lower() in CALENDAR_TYPES or filename.lower().endswith((".ics", ".vcs"))


def calendar_method(payload: bytes, content_type_header: str = "") -> str:
    """The iCalendar METHOD of a calendar part (``REQUEST``, ``CANCEL``, ``REPLY``...), from
    the part itself or its Content-Type ``method=`` parameter; ``""`` when it has none."""
    m = _METHOD_LINE.search(payload[:20000])
    if m:
        return m.group(1).decode("ascii", "replace").upper()
    p = _METHOD_PARAM.search(content_type_header or "")
    return p.group(1).upper() if p else ""


def is_answer(subject: str) -> bool:
    """ "Accepted: Team meeting" and the like: an answer to an invitation, not one."""
    return bool(_ANSWER_SUBJECT.match(subject or ""))


def meeting_from_headers(header: HeaderGetter, *, subject: str, from_addr: str) -> bool:
    if is_answer(subject):
        return False
    ctype = header("Content-Type").lower()
    if ctype.startswith(tuple(CALENDAR_TYPES)):
        return calendar_method(b"", ctype) not in _ANSWER_METHODS
    if _CALENDAR_MESSAGE in header("Content-Class").lower():
        return True
    senders = (_email_of(from_addr), _email_of(header("Sender")))
    return any(s in _GOOGLE_CALENDAR_SENDERS for s in senders) and bool(
        _GOOGLE_INVITE_SUBJECT.match(subject or "")
    )


def meeting_from_parts(methods: Iterable[str], *, subject: str) -> bool | None:
    """From the calendar parts of a full message: True for an invitation, False for an answer,
    None when the message has no calendar part (the headers decide)."""
    found = list(methods)
    if not found:
        return None
    if is_answer(subject):
        return False
    return any(m not in _ANSWER_METHODS for m in found)


def meeting_from_web(
    item_class: str | None,
    *,
    subject: str,
    from_addr: str,
    attachment_types: Iterable[tuple[str, str]] = (),
) -> bool:
    """An Outlook on the web copy: its item class (or a conversation's item classes, joined
    with spaces), else a calendar attachment, else a Google Calendar invitation."""
    if is_answer(subject):
        return False
    classes = (item_class or "").split()
    if any(c.startswith(MEETING_ITEM_CLASSES) for c in classes):
        return True
    if any(c.startswith("IPM.Schedule.Meeting.Resp") for c in classes):
        return False
    if any(is_calendar_part(ct, name) for ct, name in attachment_types):
        return True
    return _email_of(from_addr) in _GOOGLE_CALENDAR_SENDERS and bool(
        _GOOGLE_INVITE_SUBJECT.match(subject or "")
    )


# -- to me ------------------------------------------------------------------------------------


def _norm_to(to_addrs: str) -> str:
    # Stored To lines join entries with ", ": an entry is "addr", "Name <addr>" or (Outlook on
    # the web conversations) a bare "Name". Wrapped so every entry sits between ", " and ",".
    return ", " + (to_addrs or "").lower() + ","


def is_to_me(to_addrs: str, addresses: Iterable[str], names: Iterable[str] = ()) -> bool:
    """Whether one of ``addresses`` (as ``<addr>`` or a bare entry) or one of ``names`` (a bare
    entry) is in the To line. ``services/inbox_tabs.py`` runs the same test in SQL."""
    norm = _norm_to(to_addrs)
    for a in addresses:
        a = a.strip().lower()
        if a and (f"<{a}>" in norm or f", {a}," in norm):
            return True
    return any(n.strip() and f", {n.strip().lower()}," in norm for n in names)
