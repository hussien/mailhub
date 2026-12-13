"""Web accounts: add and list them, and keep their "new mail" badges.

A web account is a webmail site (Outlook on the web) that mailhub's desktop window shows in its
own browser profile. It has no stored secret, no folders and no messages, so it is never synced
and is not part of the unified list, search or account selection. Editing (name, colour,
notifications) and removal go through ``AccountService`` like any account.

The desktop window reports the site's own desktop notifications and the unread count in its
page title here; the badge shown in the sidebar is the title count when the site shows one,
otherwise the number of notifications since the account was last opened.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.web_accounts import WEB_PRESETS, is_outlook_url, validate_web_url
from mailhub.domain.web_mail import COLLECT_KEY, collect_base
from mailhub.events import EventBus
from mailhub.services.accounts import COLOR_RE, MAX_NAME, AccountService
from mailhub.storage.models import Account, AccountKind, AccountState
from mailhub.storage.repos import AccountRepo

MAX_NOTIFICATION_TEXT = 500


@dataclass(frozen=True)
class WebAccount:
    id: int
    name: str
    email: str
    color: str
    url: str
    provider: str
    notifications: bool

    @property
    def is_outlook(self) -> bool:
        return is_outlook_url(self.url)


@dataclass(frozen=True)
class WebAdded:
    id: int
    warning: str | None = None


def _view(a: Account) -> WebAccount:
    cfg = dict(a.config)
    return WebAccount(
        a.id,
        a.display_name or a.email,
        a.email,
        a.color,
        str(cfg.get("web_url", "")),
        str(cfg.get("provider", "custom")),
        a.notifications,
    )


class WebAccountService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        accounts: AccountService,
        clock: Clock,
        bus: EventBus,
        *,
        allow_loopback_http: bool = False,
    ) -> None:
        self._sessions = sessions
        self._accounts = accounts
        self._clock = clock
        self._bus = bus
        self.allow_loopback_http = allow_loopback_http
        self._lock = threading.Lock()  # badges are reported from the desktop window's thread
        self._new: dict[int, int] = {}
        self._title: dict[int, int | None] = {}

    # -- accounts -----------------------------------------------------------------------------

    def add(
        self,
        *,
        name: str,
        email: str,
        preset: str,
        url: str = "",
        color: str | None = None,
    ) -> WebAdded:
        p = WEB_PRESETS.get(preset)
        if p is None:
            raise ValidationError("Pick Microsoft 365, Outlook.com or Custom.")
        email = email.strip()
        if "@" not in email or len(email) > 320 or any(c.isspace() for c in email):
            raise ValidationError("Enter the email address of this account.")
        name = name.strip()
        if len(name) > MAX_NAME:
            raise ValidationError(f"The name can have at most {MAX_NAME} characters.")
        if color is not None and not COLOR_RE.match(color):
            raise ValidationError("The color must look like #1a2b3c.")
        web_url = validate_web_url(p.url or url, allow_loopback_http=self.allow_loopback_http)
        provider = "outlook" if is_outlook_url(web_url) else p.provider
        warning = None
        if p.key == "custom" and not is_outlook_url(web_url):
            warning = (
                "This is not a known Outlook on the web address. mailhub shows it like any "
                "website, in its own browser profile."
            )
        try:
            with self._sessions() as s, s.begin():
                a = Account(
                    kind=AccountKind.WEB,
                    email=email,
                    display_name=name or email,
                    color=(color or self._accounts.suggested_color()).lower(),
                    config={
                        "web_url": web_url,
                        "provider": provider,
                        COLLECT_KEY: collect_base(
                            web_url, allow_loopback_http=self.allow_loopback_http
                        )
                        is not None,
                    },
                    secret_ref="",  # nothing is stored: the site signs in in its own profile
                    state=AccountState.IDLE,
                    created_at=self._clock.now(),
                )
                s.add(a)
                s.flush()
                account_id = a.id
        except IntegrityError as exc:
            raise ValidationError(f"{email} is already added as a web account.") from exc
        self._bus.publish("web.accounts", account_id=account_id)
        return WebAdded(account_id, warning)

    def list(self) -> list[WebAccount]:
        with self._sessions() as s:
            return [_view(a) for a in AccountRepo(s).web()]

    def get(self, account_id: int) -> WebAccount:
        with self._sessions() as s:
            a = s.get(Account, account_id)
            if a is None or not a.is_web:
                raise NotFound(f"web account {account_id} not found")
            return _view(a)

    # -- badges and notifications -------------------------------------------------------------

    def badge(self, account_id: int) -> int:
        with self._lock:
            title = self._title.get(account_id)
            return title if title is not None else self._new.get(account_id, 0)

    def badges(self) -> dict[int, int]:
        return {w.id: self.badge(w.id) for w in self.list()}

    def _changed(self, account_id: int) -> None:
        self._bus.publish("web.unread", account_id=account_id, unread=self.badge(account_id))

    def seen(self, account_id: int) -> None:
        """The user opened the account: the "new since last opened" count starts again."""
        self.get(account_id)
        with self._lock:
            self._new.pop(account_id, None)
        self._changed(account_id)

    def set_title_unread(self, account_id: int, count: int | None) -> None:
        """The unread count the site shows in its page title (None: the title shows none)."""
        self.get(account_id)
        if count is not None and not 0 <= count < 1_000_000:
            raise ValidationError("invalid unread count")
        with self._lock:
            if self._title.get(account_id) == count:
                return
            self._title[account_id] = count
        self._changed(account_id)

    def notification(self, account_id: int, title: str, body: str) -> bool:
        """A desktop notification from the site. Bumps the badge; returns whether mailhub
        shows it (the account's notifications setting)."""
        w = self.get(account_id)
        with self._lock:
            self._new[account_id] = self._new.get(account_id, 0) + 1
        self._bus.publish(
            "web.notification",
            account_id=account_id,
            name=w.name,
            title=title.strip()[:MAX_NOTIFICATION_TEXT],
            body=body.strip()[:MAX_NOTIFICATION_TEXT],
            notify=w.notifications,
            unread=self.badge(account_id),
        )
        return w.notifications

    def forget(self, account_id: int) -> None:
        with self._lock:
            self._new.pop(account_id, None)
            self._title.pop(account_id, None)
