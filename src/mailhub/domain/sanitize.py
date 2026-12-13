"""Mail HTML sanitizer: a strict allow-list built on ``nh3`` (Python binding of the Rust
``ammonia`` crate, which parses with the html5ever HTML5 parser, so the output is what a
browser would build, not what a regex guesses).

Defence in depth: the sanitized HTML is only ever shown inside a sandboxed iframe (no scripts,
opaque origin) served with a strict Content-Security-Policy (see ``web/pages/reader.py``).

What this module does on top of ammonia's tag/attribute allow-list:

* URLs in every URL attribute are re-checked after whitespace/control characters are removed
  (``jav&#x09;ascript:`` and friends) and must use an allowed scheme; relative URLs are dropped.
* Remote images (``<img src>``, ``background=`` and CSS ``url()``) are blocked unless the
  caller allows them; blocked images become a local placeholder and are counted, so the reader
  can offer "Show remote images". Tracking pixels therefore never load until allowed.
* ``cid:`` images are resolved by a caller-supplied function (to ``data:`` URLs).
* CSS, in ``style`` attributes and in ``<style>`` blocks, is decoded (escapes, comments) and
  filtered per declaration with a property allow-list; ``expression()``, ``behavior``,
  ``-moz-binding``, ``@import``, ``image-set()`` and non-allowed ``url()`` are removed.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser

import nh3

# A grey box shown in place of a blocked or unresolvable image. Built here, never from mail.
PLACEHOLDER_IMAGE = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16'%3E"
    "%3Crect width='16' height='16' fill='%23d0d7de'/%3E%3C/svg%3E"
)
MAX_CSS_CHARS = 200_000


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


ALLOWED_TAGS: frozenset[str] = _words(
    """a abbr address article aside b bdi bdo big blockquote br caption center cite code col
    colgroup dd del details dfn div dl dt em figcaption figure font footer h1 h2 h3 h4 h5 h6
    header hr i img ins kbd li main mark nav ol p pre q s samp section small span strike strong
    sub summary sup table tbody td tfoot th thead time tr tt u ul var wbr"""
)
# Removed together with everything inside them.
DROP_CONTENT_TAGS: frozenset[str] = _words(
    """script style title head template iframe frame frameset object embed applet svg math
    noembed noframes xmp plaintext textarea select option button"""
)
_COMMON_ATTRS = {"align", "dir", "lang", "title", "style", "class", "valign", "width", "height"}
ALLOWED_ATTRIBUTES: dict[str, set[str]] = {
    "*": _COMMON_ATTRS,
    "a": {"href", "name"},
    "img": {"src", "alt", "border", "hspace", "vspace"},
    "font": {"color", "face", "size"},
    "table": {"border", "cellpadding", "cellspacing", "bgcolor", "background", "summary"},
    "td": {"colspan", "rowspan", "bgcolor", "background", "nowrap", "abbr", "headers", "scope"},
    "th": {"colspan", "rowspan", "bgcolor", "background", "nowrap", "abbr", "headers", "scope"},
    "tr": {"bgcolor"},
    "tbody": {"bgcolor"},
    "col": {"span"},
    "colgroup": {"span"},
    "ol": {"start", "type", "reversed"},
    "ul": {"type"},
    "li": {"value"},
    "blockquote": {"cite"},
    "q": {"cite"},
    "del": {"cite", "datetime"},
    "ins": {"cite", "datetime"},
    "time": {"datetime"},
    "hr": {"size", "noshade", "color"},
    "div": {"bgcolor"},
    "details": {"open"},
}
LINK_SCHEMES = ("http", "https", "mailto")
# Schemes ammonia may pass through to our filter, which then decides per attribute.
_NH3_SCHEMES = {"http", "https", "mailto", "cid", "data"}
_IMAGE_ATTRS = {("img", "src"), ("table", "background"), ("td", "background")}
_IMAGE_ATTRS |= {("th", "background")}
_URL_ATTRS = {"href", "src", "background", "cite"}

_CTRL_WS = re.compile(r"[\x00-\x20\x7f-\x9f]+")
_SCHEME = re.compile(r"^([a-z][a-z0-9+.\-]*):", re.I)
_DATA_IMAGE = re.compile(r"^data:image/(png|gif|jpe?g|webp|bmp);base64,[a-z0-9+/=]*$", re.I)
_CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\r\n\f]?|(\n)|(.))", re.S)
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|$)", re.S)
_CSS_URL = re.compile(r"url\(\s*(?:\"([^\"]*)\"|'([^']*)'|([^)]*?))\s*\)", re.I)
_PROPERTY = re.compile(r"^-?[a-z][a-z0-9-]*$")
_FORBIDDEN_CSS = (
    "expression",
    "javascript:",
    "vbscript:",
    "livescript:",
    "behavior",
    "binding",
    "@import",
    "image-set(",
    "image(",
    "cross-fade(",
    "element(",
    "src(",
    "\\",
    "<",
)

# CSS properties mail may use. Anything else is dropped (``behavior``, custom properties, ...).
ALLOWED_CSS_PROPERTIES: frozenset[str] = _words(
    """background background-color background-image background-position background-repeat
    background-size border border-bottom border-bottom-color border-bottom-left-radius
    border-bottom-right-radius border-bottom-style border-bottom-width border-collapse
    border-color border-left border-left-color border-left-style border-left-width border-radius
    border-right border-right-color border-right-style border-right-width border-spacing
    border-style border-top border-top-color border-top-left-radius border-top-right-radius
    border-top-style border-top-width border-width bottom box-shadow box-sizing caption-side
    clear color column-count column-gap direction display empty-cells float font font-family
    font-size font-style font-variant font-weight height left letter-spacing line-height
    list-style list-style-position list-style-type margin margin-bottom margin-left margin-right
    margin-top max-height max-width min-height min-width opacity outline overflow overflow-wrap
    overflow-x overflow-y padding padding-bottom padding-left padding-right padding-top position
    right table-layout text-align text-decoration text-indent text-overflow text-transform top
    unicode-bidi vertical-align visibility white-space width word-break word-spacing word-wrap
    z-index mso-line-height-rule mso-table-lspace mso-table-rspace"""
)


@dataclass
class SanitizedHtml:
    html: str
    css: str
    remote_blocked: int = 0
    remote_allowed: int = 0

    @property
    def has_remote(self) -> bool:
        return bool(self.remote_blocked or self.remote_allowed)


CidResolver = Callable[[str], str | None]


@dataclass
class _Ctx:
    allow_remote: bool
    resolve_cid: CidResolver | None
    blocked: int = 0
    allowed: int = 0


def _compact(url: str) -> str:
    """Remove whitespace and control characters, as browsers do when parsing URLs."""
    return _CTRL_WS.sub("", url)


def _scheme(url: str) -> str | None:
    m = _SCHEME.match(url)
    return m.group(1).lower() if m else None


def safe_link(url: str) -> str | None:
    """An absolute http(s)/mailto URL, or None."""
    compact = _compact(url)
    if _scheme(compact) in LINK_SCHEMES and "\\" not in compact:
        return url.strip()
    return None


def _image_url(url: str, ctx: _Ctx) -> str:
    """Decide what an image source becomes. Always returns something safe to load."""
    compact = _compact(url)
    scheme = _scheme(compact)
    if scheme in ("http", "https") and "\\" not in compact:
        if ctx.allow_remote:
            ctx.allowed += 1
            return url.strip()
        ctx.blocked += 1
        return PLACEHOLDER_IMAGE
    if scheme == "cid" and ctx.resolve_cid is not None:
        resolved = ctx.resolve_cid(compact[4:])
        if resolved is not None and _DATA_IMAGE.match(resolved):
            return resolved
        return PLACEHOLDER_IMAGE
    if scheme == "data" and _DATA_IMAGE.match(compact):
        return compact
    return PLACEHOLDER_IMAGE


# -- CSS ------------------------------------------------------------------------------------


def _decode_css(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        if m.group(1):
            cp = int(m.group(1), 16)
            return chr(cp) if 0 < cp <= 0x10FFFF and not 0xD800 <= cp <= 0xDFFF else "�"
        if m.group(2):
            return ""
        return m.group(3)

    return _CSS_ESCAPE.sub(repl, _CSS_COMMENT.sub(" ", text)).replace("\x00", "�")


def _split_top(text: str, sep: str) -> list[str]:
    """Split on ``sep`` outside quotes and parentheses (``data:...;base64`` stays whole)."""
    out: list[str] = []
    buf: list[str] = []
    depth, quote = 0, ""
    for ch in text:
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == sep and depth == 0:
            out.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    out.append("".join(buf))
    return out


def _filter_declaration(decl: str, ctx: _Ctx) -> str | None:
    if ":" not in decl:
        return None
    prop, value = decl.split(":", 1)
    prop = prop.strip().lower()
    value = value.strip()
    if not value or prop not in ALLOWED_CSS_PROPERTIES or not _PROPERTY.match(prop):
        return None
    lowered = _compact(value).lower()
    if any(bad in lowered for bad in _FORBIDDEN_CSS):
        return None
    if "url(" in lowered:
        urls = list(_CSS_URL.finditer(value))
        if lowered.count("url(") != len(urls):
            return None  # an url( we could not parse: drop the whole declaration

        def repl(m: re.Match[str]) -> str:
            raw = m.group(1) if m.group(1) is not None else (m.group(2) or m.group(3) or "")
            new = _image_url(raw, ctx)
            if new == PLACEHOLDER_IMAGE or any(c in new for c in "\"'()"):
                return "none"  # no placeholder tiles in backgrounds; just no image
            return f'url("{new}")'

        value = _CSS_URL.sub(repl, value)
    return f"{prop}: {value}"


def sanitize_style(style: str, *, allow_remote: bool = False) -> str:
    """Filter a ``style`` attribute value. Public for tests."""
    return _style_attr(style, _Ctx(allow_remote, None))


def _style_attr(style: str, ctx: _Ctx) -> str:
    decls = []
    for part in _split_top(_decode_css(style), ";"):
        kept = _filter_declaration(part, ctx)
        if kept is not None:
            decls.append(kept)
    return "; ".join(decls)


def _css_block(css: str, ctx: _Ctx) -> str:
    """Filter a stylesheet: style rules keep allowed declarations, ``@media`` recurses,
    every other at-rule (``@import``, ``@font-face``, ``@keyframes``...) is dropped."""
    text = _decode_css(css[:MAX_CSS_CHARS]).replace("<", " ")
    out: list[str] = []
    i, n = 0, len(text)
    depth_stack: list[str] = []  # "media" frames
    while i < n:
        j = i
        while j < n and text[j] not in "{};":
            j += 1
        prelude = text[i:j].strip()
        if j >= n:
            break
        ch = text[j]
        if ch == ";":  # top-level statement such as @import or @charset: drop
            i = j + 1
            continue
        if ch == "}":
            if depth_stack:
                depth_stack.pop()
                out.append("}\n")
            i = j + 1
            continue
        # ch == "{"
        low = prelude.lower()
        if low.startswith("@media") or low.startswith("@supports"):
            cond = "@" + re.sub(r"[^a-z0-9 ():,.\-]", "", low[1:])
            out.append(f"{cond} {{\n")
            depth_stack.append("media")
            i = j + 1
            continue
        end = _matching_brace(text, j)
        if low.startswith("@") or not prelude:
            i = end + 1
            continue
        body = text[j + 1 : end]
        decls = _style_attr(body, ctx)
        if decls and "{" not in body:
            selector = re.sub(r"[{};@]", "", prelude)
            out.append(f"{selector} {{ {decls} }}\n")
        i = end + 1
    out.extend("}\n" for _ in depth_stack)
    return "".join(out)


def _matching_brace(text: str, start: int) -> int:
    depth = 0
    for k in range(start, len(text)):
        if text[k] == "{":
            depth += 1
        elif text[k] == "}":
            depth -= 1
            if depth == 0:
                return k
    return len(text)


class _StyleCollector(HTMLParser):
    """Collects the text of ``<style>`` elements (the HTML itself is cleaned by nh3)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.styles: list[str] = []
        self._in_style = False
        self._foreign = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("svg", "math"):
            self._foreign += 1
        self._in_style = tag == "style" and not self._foreign

    def handle_endtag(self, tag: str) -> None:
        if tag in ("svg", "math"):
            self._foreign = max(0, self._foreign - 1)
        if tag == "style":
            self._in_style = False

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self.styles.append(data)


def _collect_styles(markup: str) -> str:
    p = _StyleCollector()
    try:
        p.feed(markup)
        p.close()
    except Exception:  # pragma: no cover - html.parser is lenient; styles are optional
        return ""
    return "\n".join(p.styles)


# -- HTML -----------------------------------------------------------------------------------


def sanitize_html(
    markup: str, *, allow_remote: bool = False, resolve_cid: CidResolver | None = None
) -> SanitizedHtml:
    """Clean mail HTML. The result's ``html`` and ``css`` are safe to place in the reader frame
    (``css`` inside a ``<style>`` element; it never contains ``<``)."""
    ctx = _Ctx(allow_remote, resolve_cid)

    def attribute_filter(tag: str, attr: str, value: str) -> str | None:
        if tag not in ALLOWED_TAGS:
            return None
        if attr.startswith("on"):
            return None
        if attr == "style":
            return _style_attr(value, ctx) or None
        if (tag, attr) in _IMAGE_ATTRS:
            url = _image_url(value, ctx)
            # A blocked background is simply left out rather than tiled with the placeholder.
            return None if attr == "background" and url == PLACEHOLDER_IMAGE else url
        if attr in _URL_ATTRS:
            return safe_link(value)
        return value

    cleaned = nh3.clean(
        markup,
        tags=set(ALLOWED_TAGS),
        clean_content_tags=set(DROP_CONTENT_TAGS),
        attributes={k: set(v) for k, v in ALLOWED_ATTRIBUTES.items()},
        attribute_filter=attribute_filter,
        strip_comments=True,
        link_rel="noopener noreferrer",
        set_tag_attribute_values={"a": {"target": "_blank"}},
        url_schemes=set(_NH3_SCHEMES),
        url_relative="deny",
    )
    css = _css_block(_collect_styles(markup), ctx)
    return SanitizedHtml(
        html=cleaned, css=css, remote_blocked=ctx.blocked, remote_allowed=ctx.allowed
    )


# -- plain text -----------------------------------------------------------------------------

_URL_IN_TEXT = re.compile(r"\b(?:https?://|mailto:)[^\s<>\"']+", re.I)
_TRAILING = ".,;:!?)]}'\""


@dataclass(frozen=True)
class TextSegment:
    text: str
    href: str | None = None


def linkify(text: str) -> list[list[TextSegment]]:
    """Split plain text into paragraphs of segments; URLs become link segments. The template
    escapes every segment, so nothing here is trusted markup."""
    paragraphs = re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n"))
    out: list[list[TextSegment]] = []
    for para in paragraphs:
        if not para.strip():
            continue
        segs: list[TextSegment] = []
        pos = 0
        for m in _URL_IN_TEXT.finditer(para):
            url = m.group(0).rstrip(_TRAILING)
            start, end = m.start(), m.start() + len(url)
            if start > pos:
                segs.append(TextSegment(para[pos:start]))
            href = safe_link(url)
            segs.append(TextSegment(url, href))
            pos = end
        if pos < len(para):
            segs.append(TextSegment(para[pos:]))
        out.append(segs)
    return out
