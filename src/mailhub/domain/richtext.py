"""Rich (HTML) mail bodies written in mailhub: the outgoing sanitizer, HTML -> plain text,
plain text -> HTML, signatures and reply quoting as HTML, and the final document sent.

Everything the editor produces is untrusted until it passes ``sanitize_outgoing_html``: the
server runs it on every draft save and again before sending. The allow-list is narrower than
the reader's (``domain/sanitize.py``): only what the editor can make plus what pasted or quoted
mail commonly needs (tables, colours, alignment, direction).

Images in outgoing mail are inline only (``cid:``). Remote ``http(s)`` images are removed: the
editor cannot show them (the app CSP allows only local images), they would leak the reader's
address to whoever hosts them, and a quoted original's tracking pixels must not be re-sent.
``data:`` images (pasted HTML) are handed to the caller, which stores them as inline parts and
returns their new ``cid:`` URL.
"""

from __future__ import annotations

import base64
import binascii
import html
import re
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser

import nh3

from mailhub.domain.compose import SIGNATURE_SEPARATOR, sanitize_signature_html
from mailhub.domain.sanitize import safe_link, sanitize_style


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


OUTGOING_TAGS: frozenset[str] = _words(
    """a b blockquote br caption code col colgroup del div em h1 h2 h3 h4 h5 h6 hr i img ins li
    ol p pre s span strike strong sub sup table tbody td tfoot th thead tr u ul font center"""
)
DROP_CONTENT_TAGS: frozenset[str] = _words(
    """script style title head template iframe frame frameset object embed applet svg math
    noembed noframes noscript xmp plaintext textarea select option button form input"""
)
_COMMON = {"dir", "style", "align", "class", "lang", "title"}
OUTGOING_ATTRIBUTES: dict[str, set[str]] = {
    "*": _COMMON,
    "a": {"href"},
    "img": {"src", "alt", "width", "height"},
    "td": {"colspan", "rowspan", "valign", "width"},
    "th": {"colspan", "rowspan", "valign", "width", "scope"},
    "table": {"border", "cellpadding", "cellspacing", "width"},
    "col": {"span", "width"},
    "colgroup": {"span"},
    "ol": {"start", "type"},
    "ul": {"type"},
    "li": {"value"},
    "blockquote": {"type"},
    "font": {"color", "size", "face"},
}
# Class names the editor itself uses; every other class is dropped.
ALLOWED_CLASSES: frozenset[str] = _words(
    """mh-signature mh-quote mh-forward mh-color mh-font mh-size mh-highlight align-left
    align-right align-center align-justify"""
)
# The outgoing style allow-list: text formatting, spacing, borders, alignment, direction.
# No positioning, no backgrounds images, no url() at all.
OUTGOING_CSS: frozenset[str] = _words(
    """color background-color font-family font-size font-style font-weight text-decoration
    text-decoration-line text-align direction unicode-bidi line-height vertical-align
    margin margin-left margin-right margin-top margin-bottom padding padding-left padding-right
    padding-top padding-bottom border border-left border-right border-top border-bottom
    border-color border-style border-width border-collapse border-spacing width height
    min-width max-width list-style-type white-space text-indent"""
)
_DIRS = frozenset({"ltr", "rtl", "auto"})
_DATA_IMAGE = re.compile(r"^data:(image/(?:png|gif|jpeg|webp));base64,([a-z0-9+/=\s]*)$", re.I)
_CID_SRC = re.compile(r"""<img\b[^>]*?\bsrc="cid:([^"]+)\"""", re.I)
BLOCK_TAGS: frozenset[str] = _words(
    """address article aside blockquote caption center div dl dt dd figure footer h1 h2 h3 h4
    h5 h6 header hr li main nav ol p pre section table tbody td tfoot th thead tr ul"""
)
VOID_TAGS: frozenset[str] = _words("area br col hr img wbr")

ImageHook = Callable[[str], str | None]
"""Decides an image source: gets the raw ``src``, returns the URL to keep or None to remove
the image. The default keeps ``cid:`` sources only."""


def parse_data_image(url: str) -> tuple[str, bytes] | None:
    """(content type, bytes) of a base64 ``data:image/...`` URL, or None."""
    m = _DATA_IMAGE.match(url.strip())
    if not m:
        return None
    try:
        data = base64.b64decode("".join(m.group(2).split()), validate=True)
    except (binascii.Error, ValueError):
        return None
    return m.group(1).lower(), data


def _keep_cid_only(src: str) -> str | None:
    return src if src.lower().startswith("cid:") and len(src) > 4 else None


def _clean_style(value: str) -> str | None:
    kept = []
    for decl in sanitize_style(value).split("; "):
        prop = decl.split(":", 1)[0].strip()
        if prop in OUTGOING_CSS and "url(" not in decl.lower():
            kept.append(decl)
    return "; ".join(kept) or None


# -- a minimal DOM over sanitized markup ---------------------------------------------------------


@dataclass
class Element:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[Node] = field(default_factory=list)

    def text(self) -> str:
        return "".join(c if isinstance(c, str) else c.text() for c in self.children)

    def iter(self) -> Iterator[Element]:
        for c in self.children:
            if isinstance(c, Element):
                yield c
                yield from c.iter()


Node = Element | str


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Element("#root")
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        el = Element(tag, {k: v or "" for k, v in attrs})
        self.stack[-1].children.append(el)
        if tag not in VOID_TAGS:
            self.stack.append(el)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.stack[-1].children.append(Element(tag, {k: v or "" for k, v in attrs}))

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)


def parse_fragment(markup: str) -> Element:
    """Parse (already sanitized) HTML into a small tree. Not a sanitizer."""
    b = _TreeBuilder()
    b.feed(markup or "")
    b.close()
    return b.root


def serialize(node: Node) -> str:
    if isinstance(node, str):
        return html.escape(node, quote=False)
    inner = "".join(serialize(c) for c in node.children)
    if node.tag == "#root":
        return inner
    attrs = "".join(f' {k}="{html.escape(v, quote=True)}"' for k, v in node.attrs.items())
    if node.tag in VOID_TAGS:
        return f"<{node.tag}{attrs}>"
    return f"<{node.tag}{attrs}>{inner}</{node.tag}>"


def _prune(node: Element) -> None:
    """Remove images without a source and empty links (left by the attribute filter)."""
    out: list[Node] = []
    for c in node.children:
        if isinstance(c, Element):
            if c.tag == "img" and not c.attrs.get("src"):
                continue
            _prune(c)
            if c.tag == "a" and "href" not in c.attrs:
                out.extend(c.children)  # keep the link text, drop the dead link
                continue
        out.append(c)
    node.children = out


# -- the outgoing sanitizer ---------------------------------------------------------------------


def sanitize_outgoing_html(markup: str, *, on_image: ImageHook | None = None) -> str:
    """Safe HTML for a draft and for sending. Idempotent: cleaning clean output changes
    nothing, so a repeated save compares equal."""
    image_hook = on_image or _keep_cid_only

    def attribute_filter(tag: str, attr: str, value: str) -> str | None:
        if attr.startswith("on"):
            return None
        if attr == "style":
            return _clean_style(value)
        if attr == "dir":
            v = value.strip().lower()
            return v if v in _DIRS else None
        if attr == "class":
            kept = [c for c in value.split() if c in ALLOWED_CLASSES]
            return " ".join(kept) or None
        if tag == "img" and attr == "src":
            return image_hook(re.sub(r"[\x00-\x20]+", "", value))
        if tag == "a" and attr == "href":
            return safe_link(value)
        if attr in ("width", "height", "border", "cellpadding", "cellspacing", "span"):
            return value if re.fullmatch(r"\d{1,4}%?", value.strip()) else None
        return value

    cleaned = nh3.clean(
        markup or "",
        tags=set(OUTGOING_TAGS),
        clean_content_tags=set(DROP_CONTENT_TAGS),
        attributes={k: set(v) for k, v in OUTGOING_ATTRIBUTES.items()},
        attribute_filter=attribute_filter,
        strip_comments=True,
        link_rel=None,
        url_schemes={"http", "https", "mailto", "cid", "data"},
        url_relative="deny",
    )
    tree = parse_fragment(cleaned)
    _prune(tree)
    return serialize(tree)


def cid_references(markup: str) -> list[str]:
    """The ``cid:`` ids referenced by images, in order, without duplicates."""
    seen: dict[str, None] = {}
    for m in _CID_SRC.finditer(markup or ""):
        seen.setdefault(html.unescape(m.group(1)), None)
    return list(seen)


# -- HTML -> plain text -------------------------------------------------------------------------

_BREAK = "\x00"


class _TextRenderer:
    def __init__(self) -> None:
        self.parts: list[str] = []

    def emit(self, text: str) -> None:
        if text:
            self.parts.append(text)

    def block(self) -> None:
        self.parts.append(_BREAK)

    def result(self) -> str:
        out: list[str] = []
        for p in self.parts:
            if p == _BREAK:
                if out and not out[-1].endswith("\n"):
                    out.append("\n")
            else:
                out.append(p)
        return "".join(out)


def _render(node: Element, r: _TextRenderer, pre: bool = False, list_depth: int = 0) -> None:
    kids = node.children
    # A trailing <br> in a block only closes the line (as browsers render it).
    if (
        node.tag in BLOCK_TAGS
        and kids
        and isinstance(kids[-1], Element)
        and kids[-1].tag == "br"
        and any(not (isinstance(k, Element) and k.tag == "br") for k in kids[:-1])
    ):
        kids = kids[:-1]
    counter = int(node.attrs.get("start", "1") or 1) if node.tag == "ol" else 0
    for c in kids:
        if isinstance(c, str):
            r.emit(c if pre else re.sub(r"[ \t\r\n\f]+", " ", c))
            continue
        tag = c.tag
        if tag == "br":
            r.emit("\n")
        elif tag == "hr":
            r.block()
            r.emit("-" * 20)
            r.block()
        elif tag == "img":
            alt = c.attrs.get("alt", "").strip()
            r.emit(f"[{alt}]" if alt else "")
        elif tag == "a":
            label = _inline_text(c)
            href = c.attrs.get("href", "")
            r.emit(label)
            plain = href[7:] if href.lower().startswith("mailto:") else href
            if href and plain.strip() != label.strip():
                r.emit(f" <{plain}>")
        elif tag == "blockquote":
            sub = _TextRenderer()
            _render(c, sub, pre)
            body = sub.result().strip("\n")
            r.block()
            r.emit("\n".join(">" if not ln.strip() else f"> {ln}" for ln in body.split("\n")))
            r.block()
        elif tag in ("ul", "ol"):
            r.block()
            _render(c, r, pre, list_depth + 1)
            r.block()
        elif tag == "li":
            r.block()
            if node.tag == "ol":
                if c.attrs.get("value", "").isdigit():
                    counter = int(c.attrs["value"])
                bullet = f"{counter}. "
                counter += 1
            else:
                bullet = "- "
            r.emit("  " * max(0, list_depth - 1) + bullet)
            _render(c, r, pre, list_depth)
            r.block()
        elif tag == "table":
            r.block()
            for row in (e for e in c.iter() if e.tag == "tr"):
                cells = [
                    e for e in row.children if isinstance(e, Element) and e.tag in ("td", "th")
                ]
                r.emit(" | ".join(" ".join(_cell_text(cell).split()) for cell in cells))
                r.block()
        elif tag in ("p", "h1", "h2", "h3", "h4", "h5", "h6"):
            r.block()
            _render(c, r, pre, list_depth)
            r.block()
            if tag == "p":
                r.emit("\n")
        elif tag in BLOCK_TAGS:
            r.block()
            _render(c, r, pre or tag == "pre", list_depth)
            r.block()
        else:
            _render(c, r, pre, list_depth)


def _inline_text(node: Element) -> str:
    r = _TextRenderer()
    _render(node, r)
    return r.result().strip()


def _cell_text(node: Element) -> str:
    return _inline_text(node).replace("\n", " ")


def html_to_plain(markup: str) -> str:
    """The text/plain alternative of an HTML body: lines, ``- `` and ``1. `` lists, ``> ``
    quotes, ``text <url>`` links, ``a | b`` table rows, the ``-- `` signature line kept."""
    r = _TextRenderer()
    _render(parse_fragment(markup), r)
    lines = [ln if ln == SIGNATURE_SEPARATOR else ln.rstrip() for ln in r.result().split("\n")]
    text = "\n".join(lines).replace("\xa0", " ")
    return text.rstrip("\n")


# -- plain text -> HTML, signatures, quotes -------------------------------------------------------


def text_to_html(text: str) -> str:
    """Escaped text, one ``<div dir="auto">`` per line (empty lines kept)."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "".join(
        f'<div dir="auto">{html.escape(ln, quote=False) or "<br>"}</div>' for ln in lines
    )


_BLOCK_EDGE_NL = re.compile(r"(</?(?:p|div|ul|ol|li|blockquote)\b[^>]*>)\n|\n(?=</?(?:p|div)\b)")


def signature_html(markup: str) -> str:
    """The signature block of an HTML body ("-- " line, then the signature), or "".

    Stored signatures keep typed line breaks as raw newlines; they become ``<br>``."""
    clean = sanitize_signature_html(markup or "").strip()
    if not re.sub(r"<[^>]+>", "", clean).strip():
        return ""
    clean = _BLOCK_EDGE_NL.sub(lambda m: m.group(1) or "", clean).replace("\n", "<br>")
    return f'<div class="mh-signature" dir="auto">{SIGNATURE_SEPARATOR}<br>{clean}</div>'


def blank_lines(n: int = 2) -> str:
    return '<div dir="auto"><br></div>' * n


_SIG_START = re.compile(r'<div class="mh-signature"[^>]*>')
_DIV_TOKEN = re.compile(r"<div\b|</div>")


def replace_signature(markup: str, old_block: str, new_block: str) -> str:
    """Swap the signature block of a (sanitized) body. If the user edited or removed the
    signature, the body stays as it is; an empty body gets nothing new."""
    m = _SIG_START.search(markup)
    if m is None:
        return markup
    depth, end = 0, len(markup)
    for t in _DIV_TOKEN.finditer(markup, m.start()):
        depth += 1 if t.group(0) == "<div" else -1
        if depth == 0:
            end = t.end()
            break
    current = markup[m.start() : end]
    if old_block and current != old_block:
        return markup
    return markup[: m.start()] + new_block + markup[end:]


_QUOTE_STYLE = "margin: 0 0 0 0.8ex; border-left: 2px solid #ccc; padding-left: 1ex"


def quote_html(attribution: str, original: str) -> str:
    """A reply quote: the "On ..., X wrote:" line and the original in a blockquote."""
    return (
        f'<div class="mh-quote"><div dir="auto">{html.escape(attribution, quote=False)}</div>'
        f'<blockquote type="cite" style="{_QUOTE_STYLE}">{original}</blockquote></div>'
    )


def forward_html(header_lines: list[str], original: str, notes: list[str]) -> str:
    head = "<br>".join(html.escape(h, quote=False) for h in header_lines)
    tail = "".join(f'<div dir="auto">{html.escape(n, quote=False)}</div>' for n in notes)
    tail = f'<div dir="auto"><br></div>{tail}' if tail else ""
    return (
        f'<div class="mh-forward"><div dir="auto">{head}</div><div dir="auto"><br></div>'
        f"<div>{original}</div>{tail}</div>"
    )


# -- sending --------------------------------------------------------------------------------------


def _first_strong(text: str) -> str | None:
    for ch in text:
        bidi = unicodedata.bidirectional(ch)
        if bidi in ("R", "AL"):
            return "rtl"
        if bidi == "L":
            return "ltr"
    return None


def resolve_auto_dir(markup: str) -> str:
    """Make ``dir="auto"`` explicit (``rtl`` / ``ltr`` from the first strong character), as
    some mail clients ignore ``auto``. Blocks with no letters keep ``auto``."""
    tree = parse_fragment(markup)
    for el in tree.iter():
        if el.attrs.get("dir") == "auto":
            found = _first_strong(el.text())
            if found:
                el.attrs["dir"] = found
    return serialize(tree)


def outgoing_document(markup: str) -> str:
    """The complete text/html part sent for a body."""
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8"></head>'
        '<body><div style="font-family: Arial, Helvetica, sans-serif; font-size: 14px">'
        f"{resolve_auto_dir(markup)}</div></body></html>"
    )


# -- the reader: collapsible quotes ---------------------------------------------------------------


def collapse_quotes(markup: str, *, min_chars: int = 1) -> str:
    """Wrap each outermost quote (``<blockquote>``, Gmail's ``div.gmail_quote``) in a
    ``<details>`` element ("Show quoted text"): it opens without any script."""
    tree = parse_fragment(markup)
    changed = _wrap_quotes(tree, min_chars)
    return serialize(tree) if changed else markup


def _is_quote(el: Element) -> bool:
    if el.tag == "blockquote":
        return True
    classes = el.attrs.get("class", "").split()
    return el.tag == "div" and ("gmail_quote" in classes or "mh-quote" in classes)


def _wrap_quotes(node: Element, min_chars: int) -> bool:
    changed = False
    for i, c in enumerate(node.children):
        if not isinstance(c, Element):
            continue
        if _is_quote(c) and len(c.text().strip()) >= min_chars:
            summary = Element("summary", {"class": "mh-quote-toggle"}, ["Show quoted text"])
            node.children[i] = Element("details", {"class": "mh-quoted"}, [summary, c])
            changed = True
        elif _wrap_quotes(c, min_chars):
            changed = True
    return changed
