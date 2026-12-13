"""Send safeguards (Sprint 4, send safety): pure rules, no I/O.

* ``SendIntent``: proof that the user pressed Send. Only the web request handlers of the Send
  action create one (``mailhub.web.send_intent``); ``MailActions.send`` refuses to queue
  without it, so rules, reminders or other automation cannot send by accident.
* ``SendSettings``: undo delay, which confirmation checks run, and the "sending disabled"
  switches (global and per account), stored as one JSON setting.
* ``send_warnings``: the reasons to ask "Send anyway?" before a message is queued, and
  ``confirm_token``, which binds the user's "Send anyway" to one draft version and exactly
  those warnings.

Scheduled send (Sprint 8) will need its own trigger: a stored user confirmation (a
``send_audit`` row with trigger ``TRIGGER_SCHEDULED`` made when the user schedules it) and a
cancellable queue (an outbox row whose ``not_before`` is the scheduled time). The outbox
accepts only the triggers in ``VALID_TRIGGERS``; add the scheduled one there when it exists.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from mailhub.domain.errors import MailhubError, ValidationError

UNDO_CHOICES = (0, 5, 10, 20, 30)
DEFAULT_UNDO_SECONDS = 10
DEFAULT_MANY_RECIPIENTS = 10
# A user action is good for this long: a stale intent kept by some other code cannot send later.
INTENT_MAX_AGE = timedelta(minutes=5)

TRIGGER_USER_CLICK = "user click"
TRIGGER_SCHEDULED = "scheduled (user confirmed)"  # Sprint 8; not accepted yet
VALID_TRIGGERS = frozenset({TRIGGER_USER_CLICK})
INTENT_ORIGINS = frozenset({"compose", "api"})


class SendNotAuthorized(MailhubError):
    """A send without a valid user action (``SendIntent``)."""


class SendingDisabled(MailhubError):
    """Sending is turned off (for all accounts or for this one)."""


class ConfirmationRequired(MailhubError):
    """The draft has warnings the user has not confirmed. Carries the warnings and the token
    that confirms exactly these warnings for the current draft version."""

    def __init__(self, warnings: Sequence[SendWarning], token: str) -> None:
        super().__init__("please confirm: " + "; ".join(w.message for w in warnings))
        self.warnings = list(warnings)
        self.token = token


@dataclass(frozen=True)
class SendIntent:
    """A user's explicit Send action. Create only in ``mailhub.web.send_intent``."""

    token: str
    origin: str
    issued_at: datetime
    confirm: str | None = None  # the "Send anyway" token, if the user confirmed warnings
    trigger: str = TRIGGER_USER_CLICK

    def check(self, now: datetime) -> None:
        """Raise ``SendNotAuthorized`` unless this is a fresh user action."""
        if self.trigger not in VALID_TRIGGERS or self.origin not in INTENT_ORIGINS:
            raise SendNotAuthorized("sending needs the user's Send action")
        if len(self.token) < 16:
            raise SendNotAuthorized("invalid send action")
        age = now - self.issued_at
        if age > INTENT_MAX_AGE or age < -timedelta(minutes=1):
            raise SendNotAuthorized("this Send action is too old; press Send again")


def require_intent(intent: object, now: datetime) -> SendIntent:
    """The intent, checked; anything else (None, a forged object) is refused."""
    if not isinstance(intent, SendIntent):
        raise SendNotAuthorized("sending needs the user's Send action")
    intent.check(now)
    return intent


# -- settings ------------------------------------------------------------------------------


@dataclass(frozen=True)
class SendSettings:
    undo_seconds: int = DEFAULT_UNDO_SECONDS
    check_external: bool = True
    check_many: bool = True
    many_threshold: int = DEFAULT_MANY_RECIPIENTS
    check_attachment: bool = True
    check_subject: bool = True
    check_account: bool = True
    disabled: bool = False  # all accounts
    disabled_accounts: frozenset[int] = field(default_factory=frozenset)

    def blocked(self, account_id: int) -> str | None:
        """Why this account may not send now, or None."""
        if self.disabled:
            return "Sending is turned off for all accounts (Settings → Sending)."
        if account_id in self.disabled_accounts:
            return "Sending is turned off for this account (Accounts page)."
        return None

    def to_json(self) -> dict[str, Any]:
        return {
            "undo_seconds": self.undo_seconds,
            "check_external": self.check_external,
            "check_many": self.check_many,
            "many_threshold": self.many_threshold,
            "check_attachment": self.check_attachment,
            "check_subject": self.check_subject,
            "check_account": self.check_account,
            "disabled": self.disabled,
            "disabled_accounts": sorted(self.disabled_accounts),
        }

    @classmethod
    def from_json(cls, raw: object) -> SendSettings:
        """Stored settings; unknown or broken values fall back to the defaults."""
        base = cls()
        if not isinstance(raw, dict):
            return base
        out = base
        undo = raw.get("undo_seconds")
        if isinstance(undo, int) and undo in UNDO_CHOICES:
            out = replace(out, undo_seconds=undo)
        for key in (
            "check_external",
            "check_many",
            "check_attachment",
            "check_subject",
            "check_account",
            "disabled",
        ):
            if isinstance(raw.get(key), bool):
                out = replace(out, **{key: raw[key]})
        many = raw.get("many_threshold")
        if isinstance(many, int) and 1 <= many <= 1000:
            out = replace(out, many_threshold=many)
        ids = raw.get("disabled_accounts")
        if isinstance(ids, list):
            out = replace(
                out, disabled_accounts=frozenset(int(i) for i in ids if isinstance(i, int))
            )
        return out

    def validated(self) -> SendSettings:
        if self.undo_seconds not in UNDO_CHOICES:
            raise ValidationError(f"undo delay must be one of {', '.join(map(str, UNDO_CHOICES))}")
        if not 1 <= self.many_threshold <= 1000:
            raise ValidationError("the recipient limit must be between 1 and 1000")
        return self


# -- confirmation checks ---------------------------------------------------------------------


@dataclass(frozen=True)
class SendWarning:
    code: str  # external, many_recipients, missing_attachment, empty_subject, other_account
    message: str

    def to_json(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True)
class OutgoingCheck:
    """What the checks look at. Addresses are bare addresses (``a@b.org``)."""

    to: Sequence[str]
    cc: Sequence[str]
    bcc: Sequence[str]
    subject: str
    body_text: str
    has_attachments: bool
    own_domains: frozenset[str]
    from_account_id: int
    original_account_id: int | None = None  # the account a replied/forwarded mail came to
    from_label: str = ""
    original_label: str = ""


_ATTACH_WORDS = re.compile(
    r"\b(attached|attachments?|attaching|enclosed|enclosing)\b|مرفق", re.IGNORECASE
)
_FORWARD_MARK = "---------- Forwarded message ----------"
_WROTE = re.compile(r"^On .{4,200} wrote:\s*$")


def own_text(body: str) -> str:
    """The part of a plain body the user wrote: stops at the signature, a quoted reply
    header or forwarded message, and skips ``>`` quoted lines."""
    out: list[str] = []
    for line in (body or "").split("\n"):
        stripped = line.strip()
        if line == "-- " or stripped == _FORWARD_MARK or _WROTE.match(stripped):
            break
        if stripped.startswith(">"):
            continue
        out.append(line)
    return "\n".join(out)


def mentions_attachment(body: str) -> bool:
    return bool(_ATTACH_WORDS.search(own_text(body)))


def domain_of(address: str) -> str:
    return address.rsplit("@", 1)[-1].strip().strip(">").lower() if "@" in address else ""


def is_external(address: str, own_domains: Iterable[str]) -> bool:
    d = domain_of(address)
    if not d:
        return False
    return not any(d == o or d.endswith("." + o) for o in own_domains if o)


def _short_list(items: Sequence[str], limit: int = 5) -> str:
    shown = ", ".join(items[:limit])
    return shown + (f" and {len(items) - limit} more" if len(items) > limit else "")


def send_warnings(c: OutgoingCheck, settings: SendSettings) -> list[SendWarning]:
    """Reasons to confirm before sending, in a fixed order."""
    out: list[SendWarning] = []
    everyone = [*c.to, *c.cc, *c.bcc]
    if settings.check_external:
        external = list(dict.fromkeys(a for a in everyone if is_external(a, c.own_domains)))
        if external:
            out.append(
                SendWarning(
                    "external",
                    f"{len(external)} recipient{'s are' if len(external) != 1 else ' is'} "
                    f"outside your organization: {_short_list(external)}",
                )
            )
    if settings.check_many and len(everyone) > settings.many_threshold:
        out.append(
            SendWarning(
                "many_recipients",
                f"This message goes to {len(everyone)} people "
                f"(more than {settings.many_threshold}).",
            )
        )
    if settings.check_attachment and not c.has_attachments and mentions_attachment(c.body_text):
        out.append(
            SendWarning(
                "missing_attachment",
                "The text mentions an attachment, but nothing is attached.",
            )
        )
    if settings.check_subject and not c.subject.strip():
        out.append(SendWarning("empty_subject", "The subject is empty."))
    if (
        settings.check_account
        and c.original_account_id is not None
        and c.original_account_id != c.from_account_id
    ):
        received = f" (it came to {c.original_label})" if c.original_label else ""
        sending = f"from {c.from_label}" if c.from_label else "from another account"
        out.append(
            SendWarning(
                "other_account",
                f"You are answering {sending}, not the account that received the "
                f"original message{received}.",
            )
        )
    return out


def confirm_token(key: bytes, draft_id: int, version: int, warnings: Iterable[SendWarning]) -> str:
    """Binds "Send anyway" to one draft version and exactly these warnings."""
    codes = ",".join(sorted(w.code for w in warnings))
    msg = f"{draft_id}:{version}:{codes}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def token_matches(given: str | None, expected: str) -> bool:
    return bool(given) and hmac.compare_digest(str(given), expected)
