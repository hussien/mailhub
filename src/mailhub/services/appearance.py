"""Appearance settings: the colour theme and text size (stored in the ``setting`` table)."""

from __future__ import annotations

from sqlalchemy.orm import Session, sessionmaker

from mailhub.domain.theme import ThemeSettings, validate
from mailhub.events import EventBus
from mailhub.storage.repos import SettingsRepo

THEME_KEY = "ui.theme"


class AppearanceService:
    def __init__(self, sessions: sessionmaker[Session], bus: EventBus | None = None) -> None:
        self._sessions = sessions
        self._bus = bus

    def get(self) -> ThemeSettings:
        with self._sessions() as s:
            return ThemeSettings.from_json(SettingsRepo(s).get(THEME_KEY))

    def save(
        self, preset: str, custom: dict[str, str] | None = None, font_size: str = "medium"
    ) -> ThemeSettings:
        settings = validate(preset, dict(custom or {}), font_size)
        with self._sessions() as s, s.begin():
            SettingsRepo(s).put(THEME_KEY, settings.to_json())
        if self._bus is not None:
            self._bus.publish("theme.changed", preset=settings.preset)
        return settings

    def reset(self) -> ThemeSettings:
        return self.save(ThemeSettings().preset)
