"""Colour themes for the UI (pure; no I/O).

A theme is a preset (a full set of colour tokens) plus optional custom overrides and a text
size. Presets are served as one stylesheet (``/ui/theme.css``); overrides go in the ``<html>``
element's ``style`` attribute as CSS variables. Every colour is a validated ``#rrggbb`` value,
so nothing user-typed reaches CSS unchecked. Text colours on the accent and on the top bar are
chosen automatically (black or white, whichever contrasts more).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from mailhub.domain.errors import ValidationError

HEX = re.compile(r"^#[0-9a-fA-F]{6}$")

# Token -> CSS variable. The stylesheets use only these variables for colour.
TOKENS = (
    "bg",  # list and reading pane background
    "surface",  # sidebar and panels
    "fg",  # body text
    "muted",  # secondary text (dates, previews)
    "line",  # borders
    "accent",  # buttons, links, focus
    "accent_fg",  # text on accent
    "sel",  # selected row
    "hover",  # hovered row
    "topbar_bg",
    "topbar_fg",
    "warn_bg",
    "err_bg",
    "ok_bg",
    "danger",  # error text, flags
    "ok",  # success text
    "mark_bg",  # search highlight
)

# Overrides a user may set in the custom theme; the rest follow from the base preset.
CUSTOMIZABLE = ("accent", "bg", "surface", "fg", "topbar_bg")
AUTO_TEXT = {"accent": "accent_fg", "topbar_bg": "topbar_fg"}

FONT_SIZES = {"small": 13, "medium": 14, "large": 16, "x-large": 18}
DEFAULT_PRESET = "light"


@dataclass(frozen=True)
class Preset:
    name: str
    label: str
    description: str
    scheme: str  # "light" or "dark": tells the browser which form controls to draw
    colors: dict[str, str]


def _p(name: str, label: str, description: str, scheme: str, **colors: str) -> Preset:
    missing = set(TOKENS) - set(colors)
    if missing:  # pragma: no cover - guarded by tests
        raise ValueError(f"preset {name} lacks {sorted(missing)}")
    return Preset(name, label, description, scheme, colors)


PRESETS: dict[str, Preset] = {
    p.name: p
    for p in (
        _p(
            "light",
            "Light",
            "White reading area, light grey sidebar, blue top bar and accent.",
            "light",
            bg="#ffffff",
            surface="#f5f5f5",
            fg="#242424",
            muted="#5c5c5c",
            line="#e0e0e0",
            accent="#0f6cbd",
            accent_fg="#ffffff",
            sel="#e1edf9",
            hover="#f0f0f0",
            topbar_bg="#0f6cbd",
            topbar_fg="#ffffff",
            warn_bg="#fff4ce",
            err_bg="#fde7e9",
            ok_bg="#dff6dd",
            danger="#b10e1c",
            ok="#0e700e",
            mark_bg="#fff3a3",
        ),
        _p(
            "soft",
            "Soft",
            "Warm off-white with low glare, for long reading sessions.",
            "light",
            bg="#fbf8f3",
            surface="#f1ece3",
            fg="#2b2b2b",
            muted="#5f584e",
            line="#ddd5c8",
            accent="#2b6a99",
            accent_fg="#ffffff",
            sel="#e3ebf2",
            hover="#f2ede5",
            topbar_bg="#e8e0d2",
            topbar_fg="#2b2b2b",
            warn_bg="#f8edc9",
            err_bg="#f7e1dc",
            ok_bg="#e1efd9",
            danger="#a3271b",
            ok="#2f6b1f",
            mark_bg="#f6e7a1",
        ),
        _p(
            "dark",
            "Dark",
            "Dark grey surfaces with soft text, for low light.",
            "dark",
            bg="#1f1f1f",
            surface="#292929",
            fg="#e6e6e6",
            muted="#adadad",
            line="#3d3d3d",
            accent="#479ef5",
            accent_fg="#000000",
            sel="#1e3a57",
            hover="#2e2e2e",
            topbar_bg="#292929",
            topbar_fg="#e6e6e6",
            warn_bg="#463100",
            err_bg="#442726",
            ok_bg="#1d3b1d",
            danger="#f1707b",
            ok="#6ccb5f",
            mark_bg="#6b5800",
        ),
        _p(
            "contrast",
            "High contrast",
            "Black on white with strong borders, for maximum legibility.",
            "light",
            bg="#ffffff",
            surface="#ffffff",
            fg="#000000",
            muted="#333333",
            line="#000000",
            accent="#0037a5",
            accent_fg="#ffffff",
            sel="#cce0ff",
            hover="#e8e8e8",
            topbar_bg="#000000",
            topbar_fg="#ffffff",
            warn_bg="#fff1a8",
            err_bg="#ffd6d6",
            ok_bg="#d4f5d4",
            danger="#9e0000",
            ok="#005c00",
            mark_bg="#ffe100",
        ),
    )
}
# "system" follows the operating system: Light by day, Dark when the OS is in dark mode.
SYSTEM = "system"
CHOICES = (*PRESETS, SYSTEM)


# -- contrast (WCAG 2.x) ---------------------------------------------------------------------


def _channel(c: int) -> float:
    s = c / 255
    return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4


def luminance(color: str) -> float:
    r, g, b = (int(color[i : i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def contrast(a: str, b: str) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def text_on(color: str) -> str:
    """Black or white, whichever is more readable on ``color``."""
    return "#000000" if contrast(color, "#000000") >= contrast(color, "#ffffff") else "#ffffff"


# -- user settings ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ThemeSettings:
    preset: str = DEFAULT_PRESET
    custom: dict[str, str] = field(default_factory=dict)  # token -> #rrggbb, CUSTOMIZABLE only
    font_size: str = "medium"

    def to_json(self) -> dict[str, Any]:
        return {"preset": self.preset, "custom": dict(self.custom), "font_size": self.font_size}

    @classmethod
    def from_json(cls, data: object) -> ThemeSettings:
        """Lenient: anything invalid in stored data falls back to the default."""
        if not isinstance(data, dict):
            return cls()
        try:
            return validate(
                str(data.get("preset", DEFAULT_PRESET)),
                {str(k): str(v) for k, v in dict(data.get("custom") or {}).items()},
                str(data.get("font_size", "medium")),
            )
        except (ValidationError, TypeError, ValueError):
            return cls()


def validate(preset: str, custom: dict[str, str], font_size: str = "medium") -> ThemeSettings:
    """Check a theme the user submitted. Refuses unreadable text (below WCAG AA, 4.5:1)."""
    if preset not in CHOICES:
        raise ValidationError(f"Unknown theme {preset!r}.")
    if font_size not in FONT_SIZES:
        raise ValidationError(f"Unknown text size {font_size!r}.")
    clean: dict[str, str] = {}
    for key, value in custom.items():
        if key not in CUSTOMIZABLE:
            raise ValidationError(f"{key!r} cannot be customised.")
        value = value.strip()
        if not value:
            continue
        if not HEX.match(value):
            raise ValidationError(f"{key.replace('_', ' ')} must be a colour like #1a2b3c.")
        clean[key] = value.lower()
    if clean and preset == SYSTEM:
        raise ValidationError("Pick Light, Soft, Dark or High contrast to customise colours.")
    settings = ThemeSettings(preset, clean, font_size)
    if clean:
        colors = resolved(settings)
        for text, back, what in (
            ("fg", "bg", "Text on the background"),
            ("fg", "surface", "Text on the sidebar"),
        ):
            ratio = contrast(colors[text], colors[back])
            if ratio < 4.5:
                raise ValidationError(
                    f"{what} would be hard to read (contrast {ratio:.1f}:1; needs 4.5:1). "
                    "Choose a lighter background or a darker text colour, or the reverse."
                )
    return settings


def resolved(settings: ThemeSettings) -> dict[str, str]:
    """All colour tokens for a (non-system) theme, overrides applied."""
    base = PRESETS[settings.preset if settings.preset in PRESETS else DEFAULT_PRESET]
    colors = {**base.colors, **settings.custom}
    for key, text_key in AUTO_TEXT.items():
        if key in settings.custom:
            colors[text_key] = text_on(colors[key])
    if "bg" in settings.custom and "surface" not in settings.custom:
        colors["surface"] = colors["bg"]
    return colors


def css_var(token: str) -> str:
    return "--" + token.replace("_", "-")


def inline_style(settings: ThemeSettings) -> str:
    """The ``style`` attribute for ``<html>``: custom colours and the text size only."""
    parts = [f"--font-size: {FONT_SIZES[settings.font_size]}px"]
    if settings.custom:
        colors = resolved(settings)
        base = PRESETS[settings.preset].colors
        parts += [f"{css_var(t)}: {colors[t]}" for t in TOKENS if colors[t] != base[t]]
    return "; ".join(parts)


def color_scheme(settings: ThemeSettings) -> str:
    if settings.preset == SYSTEM:
        return "light dark"
    return PRESETS[settings.preset].scheme


def _block(selector: str, preset: Preset) -> str:
    body = " ".join(f"{css_var(t)}: {preset.colors[t]};" for t in TOKENS)
    return f"{selector} {{ color-scheme: {preset.scheme}; {body} }}"


def stylesheet() -> str:
    """All presets as CSS. Light is also the fallback for a missing or unknown theme."""
    out = [
        "/* Generated from mailhub.domain.theme; do not edit. */",
        _block(':root, :root[data-theme="system"]', PRESETS[DEFAULT_PRESET]),
    ]
    out += [_block(f':root[data-theme="{p.name}"]', p) for p in PRESETS.values()]
    out.append(
        "@media (prefers-color-scheme: dark) { "
        + _block(':root[data-theme="system"]', PRESETS["dark"])
        + " }"
    )
    return "\n".join(out) + "\n"
