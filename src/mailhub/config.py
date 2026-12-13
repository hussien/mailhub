"""Application settings. The server always binds to loopback; there is no setting to change that."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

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

    @property
    def host(self) -> str:
        return LOOPBACK_HOST

    @property
    def db_path(self) -> Path:
        return self.data_dir / "mailhub.db"

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.db_path.as_posix()}"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            self.data_dir.chmod(0o700)
