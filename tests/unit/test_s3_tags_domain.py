"""Sprint 3 tags, pure rules (T-TAG-01 unit part): names, keys, colours, palette, contrast."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mailhub.domain.errors import ValidationError
from mailhub.domain.tags import (
    DARK_TEXT,
    LIGHT_TEXT,
    MAX_NAME,
    PALETTE,
    PALETTE_COLORS,
    TagChip,
    TagSummary,
    contrast_ratio,
    default_color,
    name_key,
    normalize_color,
    normalize_name,
    parse_tag_ids,
    safe_color,
    text_color,
    union_tags,
)


def test_t_tag_01_name_is_trimmed_and_collapsed() -> None:
    assert normalize_name("  Urgent  ") == "Urgent"
    assert normalize_name("Follow \t up\nsoon") == "Follow up soon"
    assert normalize_name("x" * MAX_NAME) == "x" * MAX_NAME
    assert normalize_name("Ünïcode 名前") == "Ünïcode 名前"


@pytest.mark.parametrize("bad", ["", "   ", "\n\t", "x" * (MAX_NAME + 1), "a\x00b", "a\x1bb", "a‎b"])
def test_t_tag_01_bad_names_rejected(bad: str) -> None:
    with pytest.raises(ValidationError):
        normalize_name(bad)


def test_t_tag_01_name_must_be_text() -> None:
    with pytest.raises(ValidationError):
        normalize_name(123)  # type: ignore[arg-type]


def test_t_tag_01_name_key_ignores_case_and_spacing() -> None:
    assert name_key("Urgent") == name_key(" urgent ") == name_key("URGENT")
    assert name_key("To  do") == name_key("to do")
    assert name_key("To do") != name_key("Todo")


def test_t_tag_01_colours_validated() -> None:
    assert normalize_color(" #A1B2C3 ") == "#a1b2c3"
    for bad in ["red", "#abc", "#12345g", "#1234567", "", "url(x)", "#123456;x:y"]:
        with pytest.raises(ValidationError):
            normalize_color(bad)
    with pytest.raises(ValidationError):
        normalize_color(None)  # type: ignore[arg-type]
    assert safe_color("#ABCDEF") == "#abcdef"
    assert safe_color("javascript:alert(1)") == "#475569"


def test_t_tag_01_palette_has_12_distinct_accessible_colours() -> None:
    assert len(PALETTE) >= 12
    assert len(set(PALETTE_COLORS)) == len(PALETTE_COLORS)
    assert len({n for _, n in PALETTE}) == len(PALETTE)
    for c in PALETTE_COLORS:
        assert normalize_color(c) == c
        assert contrast_ratio(c, text_color(c)) >= 4.5, c


@given(st.from_regex(r"#[0-9a-f]{6}", fullmatch=True))
def test_t_tag_01_any_colour_gets_readable_text(color: str) -> None:
    assert text_color(color) in (DARK_TEXT, LIGHT_TEXT)
    assert contrast_ratio(color, text_color(color)) >= 4.5


def test_contrast_ratio_extremes() -> None:
    assert contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0)
    assert contrast_ratio("#777777", "#777777") == pytest.approx(1.0)
    assert text_color("#ffffff") == DARK_TEXT and text_color("#000000") == LIGHT_TEXT


def test_default_colour_is_first_unused_then_cycles() -> None:
    assert default_color([]) == PALETTE_COLORS[0]
    assert default_color([PALETTE_COLORS[0].upper()]) == PALETTE_COLORS[1]
    assert default_color([PALETTE_COLORS[0], PALETTE_COLORS[2]]) == PALETTE_COLORS[1]
    everything = list(PALETTE_COLORS)
    assert default_color(everything) == PALETTE_COLORS[0]
    assert default_color([*everything, "#000000"]) == PALETTE_COLORS[1]


def test_parse_tag_ids() -> None:
    assert parse_tag_ids(None) == frozenset()
    assert parse_tag_ids("") == frozenset()
    assert parse_tag_ids("1, 2,2,") == frozenset({1, 2})
    for bad in ["x", "1,a", "0", "-3"]:
        with pytest.raises(ValidationError):
            parse_tag_ids(bad)


def test_chips_and_union() -> None:
    a, b, c = TagChip(1, "beta", "#1d4ed8"), TagChip(2, "Alpha", "#b91c1c"), TagChip(3, "x", "bad")
    assert c.css_color == "#475569" and a.text_color == LIGHT_TEXT
    assert union_tags([[a], [b, a], []]) == [b, a]
    s = TagSummary(5, "n", "#ffffff", 3)
    assert s.chip == TagChip(5, "n", "#ffffff") and s.text_color == DARK_TEXT
    assert s.css_color == "#ffffff"
