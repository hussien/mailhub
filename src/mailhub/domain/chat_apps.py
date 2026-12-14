"""Chat apps: web chat and meeting apps (Microsoft Teams, Zoom, Google Meet or any other site)
shown in the Chats tab of MailHub's desktop window.

Like web accounts, these sites sign in inside their own browser profile: MailHub never sees a
password, cookie or token. This module holds the pure rules: the built-in apps, address and
icon validation, which hosts a pop-up may open in the app's own window, and which sites may use
the camera, the microphone and screen sharing.
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from mailhub.domain.errors import ValidationError
from mailhub.domain.web_accounts import MICROSOFT_SUFFIXES, host_matches

MAX_NAME = 60
MAX_ICON_BYTES = 200_000
COLOR_RE = re.compile(r"^#[0-9a-f]{6}$")


@dataclass(frozen=True)
class ChatPreset:
    key: str
    name: str
    url: str  # empty for "custom"
    color: str
    # Hosts of the app, its sign-in and its own pop-ups (meeting windows, consent pages).
    suffixes: tuple[str, ...]


TEAMS_SUFFIXES = (
    *MICROSOFT_SUFFIXES,
    "teams.microsoft.com",
    "teams.live.com",
    "skype.com",
    "skypeassets.com",
    "teams.cdn.office.net",
)
GOOGLE_SUFFIXES = (
    "google.com",
    "gstatic.com",
    "googleusercontent.com",
    "googleapis.com",
    "meet.google.com",
)
ZOOM_SUFFIXES = ("zoom.us", "zoom.com", "zoomgov.com", "zdassets.com")

CHAT_PRESETS: dict[str, ChatPreset] = {
    p.key: p
    for p in (
        ChatPreset(
            "teams", "Microsoft Teams", "https://teams.microsoft.com/v2/", "#5b5fc7", TEAMS_SUFFIXES
        ),
        ChatPreset("zoom", "Zoom", "https://app.zoom.us/wc/home", "#0b5cff", ZOOM_SUFFIXES),
        ChatPreset("meet", "Google Meet", "https://meet.google.com/", "#00897b", GOOGLE_SUFFIXES),
        ChatPreset("custom", "Other app", "", "#6b7280", ()),
    )
}
BUILT_IN = ("teams", "zoom", "meet")

# Sign-in sites many other apps send their users to (Microsoft and Google accounts). A custom
# app's pop-up to one of these stays in its window, so "Sign in with Microsoft/Google" works.
SIGN_IN_HOSTS = (
    "login.microsoftonline.com",
    "login.live.com",
    "login.microsoft.com",
    "accounts.google.com",
)

_IMAGE_TYPES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def validate_name(raw: str) -> str:
    name = " ".join(raw.split())
    if not name:
        raise ValidationError("Enter a name for the app.")
    if len(name) > MAX_NAME:
        raise ValidationError(f"The name can have at most {MAX_NAME} characters.")
    return name


def validate_color(raw: str) -> str:
    color = raw.strip().lower()
    if not COLOR_RE.match(color):
        raise ValidationError("The color must look like #1a2b3c.")
    return color


def _image_type(data: bytes) -> str | None:
    for magic, mime in _IMAGE_TYPES:
        if data.startswith(magic):
            return mime
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def validate_icon(raw: str) -> str | None:
    """A picture for the app's icon, as a ``data:`` URL (the form reads the chosen file).

    Only PNG, JPEG, GIF and WebP pictures, recognised by their first bytes, not by the type the
    browser claims; never SVG (it can hold scripts). The answer is re-encoded with the real
    type, so nothing but the picture's own bytes is kept. Empty means no picture.
    """
    value = raw.strip()
    if not value:
        return None
    head, sep, payload = value.partition(",")
    if not sep or not head.startswith("data:") or not head.endswith(";base64"):
        raise ValidationError("The icon must be a PNG, JPEG, GIF or WebP picture.")
    if len(payload) > MAX_ICON_BYTES * 4 // 3 + 8:
        raise ValidationError(f"The icon can be at most {MAX_ICON_BYTES // 1000} KB.")
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValidationError("The icon could not be read.") from exc
    if len(data) > MAX_ICON_BYTES:
        raise ValidationError(f"The icon can be at most {MAX_ICON_BYTES // 1000} KB.")
    mime = _image_type(data)
    if mime is None:
        raise ValidationError("The icon must be a PNG, JPEG, GIF or WebP picture.")
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def initials(name: str) -> str:
    """One or two letters for an app without a picture: "Microsoft Teams" -> "MT"."""
    words = [w for w in re.split(r"[\s\-_.]+", name) if w]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][:1].upper()
    return (words[0][:1] + words[1][:1]).upper()


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().rstrip(".")


def _site(host: str) -> str:
    """The host's last two labels (a rough registrable domain: chat.example.com -> example.com)."""
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def app_suffixes(app_url: str, preset: str = "custom") -> tuple[str, ...]:
    """The hosts that belong to the app: a built-in app's own list (also when its address was
    changed to another host of the same service), otherwise the app's own site."""
    p = CHAT_PRESETS.get(preset)
    if p is not None and p.suffixes:
        return p.suffixes
    host = _host(app_url)
    for p in CHAT_PRESETS.values():
        if p.suffixes and host_matches(host, p.suffixes):
            return p.suffixes
    return (_site(host),) if host else ()


def belongs_to_app(url: str, app_url: str, preset: str = "custom") -> bool:
    """Whether a pop-up to ``url`` stays in the app's window (with its sign-in): the app's own
    site and services, or a Microsoft/Google sign-in page. Other links open in the system
    browser."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host or parts.scheme not in ("https", "http"):
        return False
    if host == _host(app_url):
        return True
    return host_matches(host, app_suffixes(app_url, preset)) or host in SIGN_IN_HOSTS


def may_use_media(origin_url: str, app_url: str, preset: str = "custom") -> bool:
    """Whether a page at ``origin_url`` may ask for the camera, microphone, screen sharing or
    notifications: only the app's own site and services (never a sign-in page or a site the
    app embeds from elsewhere)."""
    parts = urlsplit(origin_url)
    host = (parts.hostname or "").lower()
    if not host or parts.scheme not in ("https", "http"):
        return False
    return host == _host(app_url) or host_matches(host, app_suffixes(app_url, preset))
