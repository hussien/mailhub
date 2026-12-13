"""Themes: presets are readable, custom colours are validated, CSS output is safe."""

from __future__ import annotations

import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mailhub.domain.errors import ValidationError
from mailhub.domain.theme import (
    CHOICES,
    PRESETS,
    TOKENS,
    ThemeSettings,
    color_scheme,
    contrast,
    inline_style,
    resolved,
    stylesheet,
    text_on,
    validate,
)

hex_colors = st.from_regex(r"\A#[0-9a-f]{6}\Z")


@pytest.mark.parametrize("name", list(PRESETS))
def test_every_preset_is_readable(name: str) -> None:
    c = PRESETS[name].colors
    assert set(c) == set(TOKENS)
    pairs = [
        ("fg", "bg"),
        ("fg", "surface"),
        ("muted", "bg"),
        ("muted", "surface"),
        ("accent_fg", "accent"),
        ("topbar_fg", "topbar_bg"),
        ("danger", "bg"),
        ("fg", "sel"),
        ("fg", "hover"),
        ("fg", "mark_bg"),
        ("fg", "warn_bg"),
        ("fg", "err_bg"),
        ("ok", "ok_bg"),
        ("accent", "bg"),
    ]
    for text, back in pairs:
        ratio = contrast(c[text], c[back])
        assert ratio >= 4.5, f"{name}: {text} on {back} is {ratio:.2f}:1"
    if name == "contrast":
        assert contrast(c["fg"], c["bg"]) >= 7


def test_default_is_light_with_blue_top_bar() -> None:
    t = ThemeSettings()
    assert t.preset == "light" and t.font_size == "medium"
    light = PRESETS["light"].colors
    assert light["bg"] == "#ffffff" and light["topbar_bg"] == light["accent"]
    assert color_scheme(t) == "light"
    assert color_scheme(ThemeSettings("system")) == "light dark"
    assert color_scheme(ThemeSettings("dark")) == "dark"


def test_stylesheet_has_every_preset_and_system_media_query() -> None:
    css = stylesheet()
    for name in PRESETS:
        assert f':root[data-theme="{name}"]' in css
    assert "@media (prefers-color-scheme: dark)" in css
    assert css.count("{") == css.count("}")
    # Light is the fallback for no or unknown data-theme.
    assert (
        css.startswith("/*") and ':root, :root[data-theme="system"] { color-scheme: light;' in css
    )


def test_custom_colours_validated_and_text_picked_automatically() -> None:
    t = validate("light", {"accent": " #FFD700 ", "topbar_bg": "#f0f0f0", "bg": ""}, "large")
    assert t.custom == {"accent": "#ffd700", "topbar_bg": "#f0f0f0"}
    c = resolved(t)
    assert c["accent_fg"] == "#000000" and c["topbar_fg"] == "#000000"
    assert resolved(validate("light", {"topbar_bg": "#202020"}))["topbar_fg"] == "#ffffff"
    style = inline_style(t)
    assert style.startswith("--font-size: 16px")
    assert "--accent: #ffd700" in style and "--accent-fg: #000000" in style
    assert "--topbar-fg: #000000" in style and "--bg:" not in style
    assert inline_style(ThemeSettings()) == "--font-size: 14px"


@pytest.mark.parametrize(
    ("preset", "custom", "size", "message"),
    [
        ("neon", {}, "medium", "Unknown theme"),
        ("light", {}, "huge", "Unknown text size"),
        ("light", {"danger": "#000000"}, "medium", "cannot be customised"),
        ("light", {"accent": "red"}, "medium", "must be a colour"),
        ("light", {"accent": "#12345"}, "medium", "must be a colour"),
        ("light", {"accent": "#123456;}body{x:y"}, "medium", "must be a colour"),
        ("light", {"fg": "#eeeeee"}, "medium", "hard to read"),
        ("dark", {"bg": "#e0e0e0"}, "medium", "hard to read"),
        ("light", {"surface": "#333333"}, "medium", "Text on the sidebar"),
        ("system", {"accent": "#123456"}, "medium", "to customise colours"),
    ],
)
def test_invalid_themes_refused(
    preset: str, custom: dict[str, str], size: str, message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        validate(preset, custom, size)


def test_custom_background_also_sets_sidebar_unless_given() -> None:
    c = resolved(validate("light", {"bg": "#fafaf0"}))
    assert c["surface"] == "#fafaf0"
    c = resolved(validate("light", {"bg": "#fafaf0", "surface": "#eeeeee"}))
    assert c["surface"] == "#eeeeee"


def test_stored_garbage_falls_back_to_default() -> None:
    for data in (None, "x", [], {"preset": "neon"}, {"custom": {"fg": "#ffffff"}}, {"custom": 5}):
        assert ThemeSettings.from_json(data) == ThemeSettings()
    t = ThemeSettings.from_json({"preset": "dark", "custom": {}, "font_size": "small"})
    assert (t.preset, t.font_size) == ("dark", "small")
    assert ThemeSettings.from_json(t.to_json()) == t
    assert set(CHOICES) == {*PRESETS, "system"}


@given(hex_colors)
def test_text_on_any_colour_is_readable(color: str) -> None:
    assert contrast(text_on(color), color) >= 4.5


@given(st.dictionaries(st.sampled_from(["accent", "topbar_bg"]), hex_colors))
def test_inline_style_only_contains_safe_declarations(custom: dict[str, str]) -> None:
    style = inline_style(validate("light", custom))
    for decl in style.split("; "):
        assert re.fullmatch(r"--[a-z-]+: (#[0-9a-f]{6}|\d+px)", decl), decl
