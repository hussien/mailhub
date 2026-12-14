"""Application settings. The server always binds to loopback; there is no setting to change that."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import UTC, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from platformdirs import user_data_dir

LOOPBACK_HOST = "127.0.0.1"


def _default_data_dir() -> Path:
    env = os.environ.get("MAILHUB_DATA_DIR")
    return Path(env) if env else Path(user_data_dir("mailhub", appauthor=False))


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=_default_data_dir)
    port: int = 8765
    sync_window_days: int = 365
    # Default Microsoft app registration (Application (client) ID) when none is saved in the
    # app's settings. mailhub ships no client ID of its own.
    ms_client_id: str = field(default_factory=lambda: os.environ.get("MAILHUB_MS_CLIENT_ID", ""))
    # Default Google Cloud client (Desktop app) for Gmail sign-in when none is saved in the app.
    google_client_id: str = field(
        default_factory=lambda: os.environ.get("MAILHUB_GOOGLE_CLIENT_ID", "")
    )
    google_client_secret: str = field(
        default_factory=lambda: os.environ.get("MAILHUB_GOOGLE_CLIENT_SECRET", ""), repr=False
    )
    # Tests only: lets a web account point at a plain-http site on 127.0.0.1 (a fake Outlook).
    # Real web accounts are https only.
    web_allow_loopback_http: bool = field(
        default_factory=lambda: os.environ.get("MAILHUB_TEST_WEB_HTTP") == "1"
    )

    # Attachment cache on disk (Sprint 4): least recently opened files go first past the limit.
    attachment_cache_mb: int = field(
        default_factory=lambda: int(os.environ.get("MAILHUB_ATTACHMENT_CACHE_MB", "500") or 500)
    )

    # The time zone the calendar shows (the computer's own; MAILHUB_TZ overrides it).
    time_zone: str = field(default_factory=lambda: os.environ.get("MAILHUB_TZ", ""))

    @property
    def tz(self) -> tzinfo:
        """The calendar's time zone: ``time_zone``, else the computer's, else UTC."""
        name = self.time_zone
        if not name:
            try:
                from tzlocal import get_localzone_name

                name = get_localzone_name() or "UTC"
            except Exception:
                name = "UTC"
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            return UTC

    @property
    def host(self) -> str:
        return LOOPBACK_HOST

    @property
    def db_path(self) -> Path:
        return self.data_dir / "mailhub.db"

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.db_path.as_posix()}"

    @property
    def web_profiles_dir(self) -> Path:
        """Browser profiles (cookies, site data) of web accounts, one folder per account."""
        return self.data_dir / "web-profiles"

    @property
    def activity_dir(self) -> Path:
        """Weekly activity log files (``2026-W50.log``)."""
        return self.data_dir / "activity"

    @property
    def attachment_cache_dir(self) -> Path:
        """Downloaded attachment bytes (``storage/blobs.py``), safe to delete at any time."""
        return self.data_dir / "attachments"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            self.data_dir.chmod(0o700)
