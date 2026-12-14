"""Chat apps (the Chats tab): add, change, order and remove them, and keep their badges.

A chat app is a web chat or meeting app (Teams, Zoom, Google Meet or any other site) that
MailHub's desktop window shows in its own browser profile, like a web account. It holds no mail
and no secret. The desktop window reports the site's desktop notifications and the unread count
in its page title here; the badge is the title count when the site shows one, otherwise the
number of notifications since the app was last opened.

Events: ``chat.apps`` (the list changed; ``removed`` names a removed app so the window can
delete its browser profile), ``chat.unread`` and ``chat.notification``.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.chat_apps import (
    CHAT_PRESETS,
    initials,
    validate_color,
    validate_icon,
    validate_name,
)
from mailhub.domain.errors import NotFound, ValidationError
from mailhub.domain.web_accounts import validate_web_url
from mailhub.events import EventBus
from mailhub.storage.models import ChatApp
from mailhub.storage.repos import SettingsRepo

MAX_NOTIFICATION_TEXT = 500
LAST_OPENED_KEY = "chat.last_opened"


@dataclass(frozen=True)
class ChatAppView:
    id: int
    preset: str
    name: str
    url: str
    color: str
    icon: str | None
    notifications: bool
    position: int

    @property
    def initials(self) -> str:
        return initials(self.name)

    @property
    def built_in_icon(self) -> str | None:
        """The built-in app's icon (static/img/chat/<preset>.svg), unless it has its own."""
        return None if self.icon or self.preset == "custom" else self.preset


def _view(a: ChatApp) -> ChatAppView:
    return ChatAppView(a.id, a.preset, a.name, a.url, a.color, a.icon, a.notifications, a.position)


class ChatAppService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        clock: Clock,
        bus: EventBus,
        *,
        allow_loopback_http: bool = False,
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._bus = bus
        self.allow_loopback_http = allow_loopback_http
        self._lock = threading.Lock()  # badges are reported from the desktop window's thread
        self._new: dict[int, int] = {}
        self._title: dict[int, int | None] = {}

    # -- the list ------------------------------------------------------------------------------

    def list(self) -> list[ChatAppView]:
        with self._sessions() as s:
            rows = s.scalars(select(ChatApp).order_by(ChatApp.position, ChatApp.id))
            return [_view(a) for a in rows]

    def get(self, app_id: int) -> ChatAppView:
        with self._sessions() as s:
            a = s.get(ChatApp, app_id)
            if a is None:
                raise NotFound(f"chat app {app_id} not found")
            return _view(a)

    def _url(self, raw: str) -> str:
        return validate_web_url(raw, allow_loopback_http=self.allow_loopback_http)

    def add(
        self,
        *,
        preset: str = "custom",
        name: str = "",
        url: str = "",
        color: str | None = None,
        icon: str = "",
    ) -> int:
        """Add a built-in app (``teams``, ``zoom``, ``meet``: name, address and colour filled
        in unless given) or any other web app (``custom``: name and https address needed)."""
        p = CHAT_PRESETS.get(preset)
        if p is None:
            raise ValidationError("Pick Microsoft Teams, Zoom, Google Meet or Other app.")
        if p.key == "custom" and not url.strip():
            raise ValidationError("Enter the app's web address (https://…).")
        app = ChatApp(
            preset=p.key,
            name=validate_name(name if p.key == "custom" else (name or p.name)),
            url=self._url(url or p.url),
            color=validate_color(color or p.color),
            icon=validate_icon(icon),
            notifications=True,
            created_at=self._clock.now(),
        )
        with self._sessions() as s, s.begin():
            app.position = (s.scalar(select(func.max(ChatApp.position))) or 0) + 1
            s.add(app)
            s.flush()
            app_id = app.id
        self._bus.publish("chat.apps", app_id=app_id)
        return app_id

    def update(
        self,
        app_id: int,
        *,
        name: str | None = None,
        url: str | None = None,
        color: str | None = None,
        icon: str | None = None,
        clear_icon: bool = False,
        notifications: bool | None = None,
    ) -> ChatAppView:
        """Change an app. ``icon`` replaces its picture (empty keeps it); ``clear_icon`` goes
        back to the built-in icon or the initials. A changed address loads in the window the
        next time the app is opened."""
        with self._sessions() as s, s.begin():
            a = s.get(ChatApp, app_id)
            if a is None:
                raise NotFound(f"chat app {app_id} not found")
            if name is not None:
                a.name = validate_name(name)
            if url is not None:
                a.url = self._url(url)
            if color is not None:
                a.color = validate_color(color)
            if clear_icon:
                a.icon = None
            elif icon:
                a.icon = validate_icon(icon)
            if notifications is not None:
                a.notifications = notifications
            view = _view(a)
        self._bus.publish("chat.apps", app_id=app_id)
        return view

    def move(self, app_id: int, step: int) -> None:
        """Move an app up (-1) or down (+1) in the list."""
        with self._sessions() as s, s.begin():
            rows = list(s.scalars(select(ChatApp).order_by(ChatApp.position, ChatApp.id)))
            index = next((i for i, a in enumerate(rows) if a.id == app_id), None)
            if index is None:
                raise NotFound(f"chat app {app_id} not found")
            other = index + (1 if step > 0 else -1)
            if 0 <= other < len(rows):
                rows[index], rows[other] = rows[other], rows[index]
            for i, a in enumerate(rows):
                a.position = i
        self._bus.publish("chat.apps", app_id=app_id)

    def remove(self, app_id: int) -> None:
        """Remove an app. The desktop window deletes its browser profile (its sign-in)."""
        with self._sessions() as s, s.begin():
            a = s.get(ChatApp, app_id)
            if a is None:
                raise NotFound(f"chat app {app_id} not found")
            s.delete(a)
            settings = SettingsRepo(s)
            if settings.get(LAST_OPENED_KEY) == app_id:
                settings.put(LAST_OPENED_KEY, None)
        with self._lock:
            self._new.pop(app_id, None)
            self._title.pop(app_id, None)
        self._bus.publish("chat.apps", app_id=app_id, removed=True)

    # -- the app opened last (the Chats tab opens at it) ----------------------------------------

    def last_opened(self) -> int | None:
        with self._sessions() as s:
            value = SettingsRepo(s).get(LAST_OPENED_KEY)
            if isinstance(value, int) and s.get(ChatApp, value) is not None:
                return value
            return None

    def opened(self, app_id: int) -> None:
        """The user opened the app: it is where the Chats tab opens next time, and its "new"
        count starts again."""
        self.get(app_id)
        with self._sessions() as s, s.begin():
            SettingsRepo(s).put(LAST_OPENED_KEY, app_id)
        with self._lock:
            self._new.pop(app_id, None)
        self._changed(app_id)

    # -- badges and notifications -------------------------------------------------------------

    def badge(self, app_id: int) -> int:
        with self._lock:
            title = self._title.get(app_id)
            return title if title is not None else self._new.get(app_id, 0)

    def badges(self) -> dict[int, int]:
        return {a.id: self.badge(a.id) for a in self.list()}

    def _changed(self, app_id: int) -> None:
        self._bus.publish("chat.unread", app_id=app_id, unread=self.badge(app_id))

    def set_title_unread(self, app_id: int, count: int | None) -> None:
        """The unread count the site shows in its page title (None: the title shows none)."""
        self.get(app_id)
        if count is not None and not 0 <= count < 1_000_000:
            raise ValidationError("invalid unread count")
        with self._lock:
            if self._title.get(app_id) == count:
                return
            self._title[app_id] = count
        self._changed(app_id)

    def notification(self, app_id: int, title: str, body: str) -> bool:
        """A desktop notification from the site (a message, a call). Bumps the badge; returns
        whether MailHub shows it (the app's notifications setting)."""
        a = self.get(app_id)
        with self._lock:
            self._new[app_id] = self._new.get(app_id, 0) + 1
        self._bus.publish(
            "chat.notification",
            app_id=app_id,
            name=a.name,
            title=title.strip()[:MAX_NOTIFICATION_TEXT],
            body=body.strip()[:MAX_NOTIFICATION_TEXT],
            notify=a.notifications,
            unread=self.badge(app_id),
        )
        return a.notifications
