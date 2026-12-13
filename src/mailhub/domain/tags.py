"""Tags (TAG-1): pure rules for names and colours. No I/O.

Tags are local to mailhub: they are not written to the server as IMAP keywords (out of scope
for Sprint 3), so they never go through the outbox.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from mailhub.domain.errors import ValidationError

MAX_NAME = 50
_WS = re.compile(r"\s+")
_HEX = re.compile(r"^#[0-9a-f]{6}$")

# Each colour keeps a contrast of at least 4.5:1 with its chip text (see ``text_color``),
# and the set is spread around the hue circle so neighbours are easy to tell apart.
PALETTE: tuple[tuple[str, str], ...] = (
    ("#b91c1c", "Red"),
    ("#c2410c", "Orange"),
    ("#a16207", "Amber"),
    ("#4d7c0f", "Lime"),
    ("#15803d", "Green"),
    ("#0f766e", "Teal"),
    ("#0e7490", "Cyan"),
    ("#1d4ed8", "Blue"),
    ("#4338ca", "Indigo"),
    ("#6d28d9", "Violet"),
    ("#a21caf", "Fuchsia"),
    ("#be185d", "Pink"),
    ("#475569", "Slate"),
    ("#78350f", "Brown"),
)
PALETTE_COLORS: tuple[str, ...] = tuple(c for c, _ in PALETTE)
DARK_TEXT = "#000000"  # pure black: with white, one of the two always reaches 4.5:1
LIGHT_TEXT = "#ffffff"


def normalize_name(raw: str) -> str:
    """Trim, collapse inner whitespace to one space, and check the result.

    Raises ``ValidationError`` for an empty name, more than 50 characters, or control
    characters (which would break layouts and make look-alike names).
    """
    if not isinstance(raw, str):
        raise ValidationError("tag name must be text")
    # Tabs and newlines are collapsed below like spaces; other control/format chars are refused.
    if any(unicodedata.category(ch).startswith("C") and not ch.isspace() for ch in raw):
        raise ValidationError("tag name must not contain control characters")
    name = _WS.sub(" ", raw).strip()
    if not name:
        raise ValidationError("tag name must not be empty")
    if len(name) > MAX_NAME:
        raise ValidationError(f"tag name must be at most {MAX_NAME} characters")
    return name


def name_key(name: str) -> str:
    """The uniqueness key: "Urgent", " urgent " and "URGENT" share one key."""
    return normalize_name(name).casefold()


def normalize_color(raw: str) -> str:
    """Only ``#rrggbb`` is accepted (it goes into a style attribute). Returned lower-case."""
    value = raw.strip().lower() if isinstance(raw, str) else ""
    if not _HEX.match(value):
        raise ValidationError("colour must look like #rrggbb")
    return value


def default_color(used: Iterable[str]) -> str:
    """The first palette colour no tag uses yet; when all are taken, cycle through them."""
    taken = [c.lower() for c in used]
    for c in PALETTE_COLORS:
        if c not in taken:
            return c
    return PALETTE_COLORS[len(taken) % len(PALETTE_COLORS)]


def _channel(v: int) -> float:
    s = v / 255
    return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4


def luminance(color: str) -> float:
    c = normalize_color(color)
    r, g, b = (int(c[i : i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def contrast_ratio(a: str, b: str) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def safe_color(value: str) -> str:
    """For style attributes: a stored colour if it is valid ``#rrggbb``, else Slate."""
    try:
        return normalize_color(value)
    except ValidationError:
        return "#475569"


def text_color(background: str) -> str:
    """Dark or white chip text, whichever contrasts more with the background (always >= 4.5
    for the palette; for any #rrggbb the better of the two is at least about 4.6)."""
    dark = contrast_ratio(background, DARK_TEXT)
    light = contrast_ratio(background, LIGHT_TEXT)
    return LIGHT_TEXT if light >= dark else DARK_TEXT


@dataclass(frozen=True, slots=True)
class TagChip:
    """A tag as shown on a message: id, name and a validated colour."""

    id: int
    name: str
    color: str

    @property
    def css_color(self) -> str:
        return safe_color(self.color)

    @property
    def text_color(self) -> str:
        return text_color(self.css_color)


@dataclass(frozen=True, slots=True)
class TagSummary:
    """A tag with how many messages carry it (within some account scope)."""

    id: int
    name: str
    color: str
    count: int

    @property
    def css_color(self) -> str:
        return safe_color(self.color)

    @property
    def text_color(self) -> str:
        return text_color(self.css_color)

    @property
    def chip(self) -> TagChip:
        return TagChip(self.id, self.name, self.color)


def union_tags(groups: Iterable[Iterable[TagChip]]) -> list[TagChip]:
    """All distinct tags across several messages (a conversation's aggregate), by name."""
    seen: dict[int, TagChip] = {}
    for g in groups:
        for t in g:
            seen.setdefault(t.id, t)
    return sorted(seen.values(), key=lambda t: (t.name.casefold(), t.id))


def parse_tag_ids(raw: str | None) -> frozenset[int]:
    """The ``tags=`` query value: ``1,2`` (empty or missing: no tag filter)."""
    if raw is None:
        return frozenset()
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    try:
        ids = frozenset(int(p) for p in parts)
    except ValueError as exc:
        raise ValidationError(f"invalid tag list: {raw!r}") from exc
    if any(i <= 0 for i in ids):
        raise ValidationError(f"invalid tag list: {raw!r}")
    return ids
