"""``mailhub --install-launcher``: put MailHub in the Linux app menu (a freedesktop .desktop
entry and the icon, in the user's own folders; nothing system-wide, no root needed)."""

from __future__ import annotations

import os
import shlex
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from mailhub.web.templating import STATIC_DIR

APP_ID = "mailhub"  # also the desktop window's desktop file name (QApplication)


@dataclass(frozen=True)
class Installed:
    entry: Path
    icon: Path


def _data_home() -> Path:
    env = os.environ.get("XDG_DATA_HOME")
    return Path(env) if env else Path.home() / ".local" / "share"


def desktop_entry(python: str, icon: Path) -> str:
    command = " ".join(shlex.quote(a) for a in (python, "-m", "mailhub", "--window"))
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=MailHub\n"
        "GenericName=Mail\n"
        "Comment=One inbox for all your mail accounts\n"
        f"Exec={command}\n"
        f"Icon={icon}\n"
        "Terminal=false\n"
        "Categories=Network;Email;Office;\n"
        "Keywords=mail;email;inbox;outlook;gmail;\n"
        f"StartupWMClass={APP_ID}\n"
        "StartupNotify=true\n"
    )


def install(data_home: Path | None = None, python: str | None = None) -> Installed:
    """Write the app menu entry and its icon; running it again updates them."""
    home = data_home or _data_home()
    icon = home / "icons" / "hicolor" / "scalable" / "apps" / f"{APP_ID}.svg"
    icon.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(STATIC_DIR / "img" / "logo.svg", icon)
    entry = home / "applications" / f"{APP_ID}.desktop"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(desktop_entry(python or sys.executable, icon), encoding="utf-8")
    entry.chmod(0o755)
    return Installed(entry, icon)
