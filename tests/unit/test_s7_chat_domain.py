"""Chat apps, pure rules (T-CHAT-01..04): built-in apps, names, icons, pop-ups and media."""

from __future__ import annotations

import base64

import pytest

from mailhub.domain.chat_apps import (
    BUILT_IN,
    CHAT_PRESETS,
    belongs_to_app,
    initials,
    may_use_media,
    validate_color,
    validate_icon,
    validate_name,
)
from mailhub.domain.errors import ValidationError

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 30
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 10


def _data(raw: bytes, mime: str = "image/png") -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


def test_t_chat_01_built_in_apps() -> None:
    assert BUILT_IN == ("teams", "zoom", "meet")
    for key in BUILT_IN:
        p = CHAT_PRESETS[key]
        assert p.url.startswith("https://") and p.suffixes
    assert CHAT_PRESETS["custom"].url == ""


def test_t_chat_01_names_and_colors() -> None:
    assert validate_name("  Slack   work ") == "Slack work"
    assert initials("Microsoft Teams") == "MT"
    assert initials("slack") == "S"
    assert initials("") == "?"
    assert validate_color("#ABCDEF") == "#abcdef"
    for bad in ("", " ", "x" * 61):
        with pytest.raises(ValidationError):
            validate_name(bad)
    with pytest.raises(ValidationError):
        validate_color("red")


def test_t_chat_02_icon_is_checked_by_its_bytes() -> None:
    assert validate_icon("") is None
    assert validate_icon(_data(PNG)) == _data(PNG)
    # The claimed type does not count: the real one is kept.
    assert validate_icon(_data(PNG, "image/gif")) == _data(PNG)
    assert validate_icon(_data(WEBP, "image/png")) == _data(WEBP, "image/webp")
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    for bad in (
        _data(svg, "image/svg+xml"),
        _data(b"GIF8"),
        "data:image/png,notbase64",
        "data:image/png;base64,***",
        "https://example.com/icon.png",
        "javascript:alert(1)",
        _data(b"\x89PNG\r\n\x1a\n" + b"\x00" * 200_001),
    ):
        with pytest.raises(ValidationError):
            validate_icon(bad)


def test_t_chat_03_popups_stay_for_the_app_and_its_sign_in() -> None:
    teams = CHAT_PRESETS["teams"].url
    assert belongs_to_app("https://login.microsoftonline.com/common/oauth2", teams, "teams")
    assert belongs_to_app("https://teams.microsoft.com/l/meetup-join/x", teams, "teams")
    assert not belongs_to_app("https://example.com/", teams, "teams")
    meet = CHAT_PRESETS["meet"].url
    assert belongs_to_app("https://accounts.google.com/signin", meet, "meet")
    assert belongs_to_app("https://login.microsoftonline.com/", meet, "meet")  # sign-in host
    zoom = CHAT_PRESETS["zoom"].url
    assert belongs_to_app("https://us02web.zoom.us/j/123", zoom, "zoom")
    assert not belongs_to_app("https://evil-zoom.us.example.com/", zoom, "zoom")
    # A custom app: its own site, and Microsoft or Google sign-in.
    slack = "https://app.slack.com/client"
    assert belongs_to_app("https://files.slack.com/x", slack)
    assert belongs_to_app("https://accounts.google.com/o/oauth2", slack)
    assert not belongs_to_app("https://www.google.com/search", slack)
    assert not belongs_to_app("javascript:alert(1)", slack)
    # A custom address on a known service's host is treated as that service.
    assert belongs_to_app("https://login.microsoftonline.com/x", "https://teams.live.com/")


def test_t_chat_04_media_only_for_the_app_itself() -> None:
    teams = CHAT_PRESETS["teams"].url
    assert may_use_media("https://teams.microsoft.com", teams, "teams")
    assert may_use_media("https://teams.cloud.microsoft", teams, "teams")
    assert not may_use_media("https://example.com", teams, "teams")
    meet = CHAT_PRESETS["meet"].url
    assert may_use_media("https://meet.google.com", meet, "meet")
    assert not may_use_media("https://zoom.us", meet, "meet")
    slack = "https://app.slack.com/client"
    assert may_use_media("https://app.slack.com", slack)
    assert not may_use_media("https://accounts.google.com", slack)  # sign-in: no camera
    assert not may_use_media("file:///etc/passwd", slack)
    assert not may_use_media("", slack)
