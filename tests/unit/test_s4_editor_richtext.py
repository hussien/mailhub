"""Sprint 4 rich editor, domain side (``domain/richtext.py``): the outgoing HTML sanitizer
(T-SEC-04-style hostile vectors), HTML -> text, signatures and quoting as HTML, direction."""

from __future__ import annotations

import base64

import pytest

from mailhub.domain.richtext import (
    cid_references,
    collapse_quotes,
    forward_html,
    html_to_plain,
    outgoing_document,
    parse_data_image,
    parse_fragment,
    quote_html,
    replace_signature,
    resolve_auto_dir,
    sanitize_outgoing_html,
    serialize,
    signature_html,
    text_to_html,
)

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAEAQMAAACTPww9AAAAA1BMVEX/AAAZ4gk3AAAAC0lEQVQI12NgwAUAABAAAU"
    "nDdQkAAAAASUVORK5CYII="
)
DATA_URL = "data:image/png;base64," + base64.b64encode(PNG).decode()

HOSTILE = [
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    '<a href="javascript:alert(1)">x</a>',
    '<a href="jav&#x09;ascript:alert(1)">x</a>',
    '<a href=" JaVaScRiPt:alert(1)">x</a>',
    '<a href="data:text/html,<script>alert(1)</script>">x</a>',
    '<a href="vbscript:msgbox(1)">x</a>',
    "<svg onload=alert(1)><circle r=5></circle></svg>",
    "<math><mi xlink:href=javascript:alert(1)>x</mi></math>",
    '<iframe src="https://evil.test"></iframe>',
    '<object data="https://evil.test/x.swf"></object>',
    '<embed src="https://evil.test/x.swf">',
    '<form action="https://evil.test"><input name=pw><button>go</button></form>',
    "<style>body{background:url(https://evil.test/x)}</style>",
    '<link rel=stylesheet href="https://evil.test/x.css">',
    '<meta http-equiv="refresh" content="0;url=https://evil.test">',
    '<base href="https://evil.test/">',
    '<div style="background-image:url(https://evil.test/bg.png)">x</div>',
    '<div style="width: expression(alert(1))">x</div>',
    '<div style="behavior: url(x.htc); -moz-binding: url(x.xml#x)">x</div>',
    '<div style="position: fixed; top: 0; left: 0; z-index: 9">overlay</div>',
    '<p onclick="alert(1)" onmouseover="alert(2)">x</p>',
    '<img src="https://tracker.test/pixel.gif">',
    '<img src="javascript:alert(1)">',
    '<details open ontoggle="alert(1)">x</details>',
    "<template><script>alert(1)</script></template>",
    '<noscript><p title="</noscript><img src=x onerror=alert(1)>"></noscript>',
    "<textarea><script>alert(1)</script></textarea>",
    '<a href="https://ok.test" target="_top" ping="https://evil.test">x</a>',
]
NEVER = (
    "<script",
    "onerror",
    "onclick",
    "onload",
    "ontoggle",
    "onmouseover",
    "javascript:",
    "vbscript:",
    "data:text",
    "<iframe",
    "<object",
    "<embed",
    "<form",
    "<input",
    "<button",
    "<svg",
    "<math",
    "<style",
    "<link",
    "<meta",
    "<base",
    "url(",
    "expression",
    "behavior",
    "binding",
    "position",
    "evil.test",
    "tracker.test",
    "target=",
    "ping=",
)


@pytest.mark.parametrize("vector", HOSTILE)
def test_s4_editor_sanitizer_hostile_vectors_are_inert(vector: str) -> None:
    clean = sanitize_outgoing_html(f"<div>before</div>{vector}<div>after</div>")
    for bad in NEVER:
        assert bad not in clean.lower(), (vector, clean)
    assert "before" in clean and "after" in clean
    assert sanitize_outgoing_html(clean) == clean  # idempotent


def test_s4_editor_sanitizer_keeps_editor_formatting() -> None:
    markup = (
        '<div dir="auto" class="mh-size evil" style="font-size: 18px; color: #cf222e">'
        "<b>b</b><i>i</i><u>u</u><s>s</s><strike>x</strike></div>"
        "<h1>T</h1><h2>T2</h2><h3>T3</h3>"
        '<ul><li>a<ol start="3"><li value="5">n</li></ol></li></ul>'
        '<blockquote type="cite" style="margin: 0 0 0 0.8ex">q</blockquote><hr>'
        '<div class="align-center" style="text-align: center; margin-left: 40px">c</div>'
        '<span class="mh-highlight" style="background-color: #fff8c5">h</span>'
        '<table border="1" cellpadding="4" style="border-collapse: collapse">'
        '<tbody><tr><td colspan="2" style="border: 1px solid #8c959f; padding: 4px">x</td>'
        "</tr></tbody></table>"
    )
    clean = sanitize_outgoing_html(markup)
    for keep in (
        'dir="auto"',
        'class="mh-size"',
        "font-size: 18px",
        "color: #cf222e",
        "<b>b</b>",
        "<i>i</i>",
        "<u>u</u>",
        "<s>s</s>",
        "<h1>T</h1>",
        '<ol start="3">',
        '<li value="5">',
        '<blockquote type="cite"',
        "<hr>",
        "text-align: center",
        "margin-left: 40px",
        "background-color: #fff8c5",
        '<table border="1" cellpadding="4"',
        'colspan="2"',
        "border: 1px solid #8c959f",
    ):
        assert keep in clean, keep
    assert "evil" not in clean


def test_s4_editor_sanitizer_links_and_direction() -> None:
    clean = sanitize_outgoing_html(
        '<a href="https://a.test/x?y=1&amp;z=2">h</a> <a href="http://b.test">p</a> '
        '<a href="mailto:ana@ex.test">m</a> <a href="/relative">rel</a> <a href="ftp://f">f</a>'
        '<div dir="rtl">ع</div><div dir="ltr">l</div><div dir="sideways">s</div>'
    )
    assert 'href="https://a.test/x?y=1&amp;z=2"' in clean
    assert 'href="http://b.test"' in clean and 'href="mailto:ana@ex.test"' in clean
    assert "rel" in clean and "/relative" not in clean and "ftp:" not in clean
    assert 'dir="rtl"' in clean and 'dir="ltr"' in clean and "sideways" not in clean
    assert "rel=" not in clean  # no rel/target added to outgoing mail


def test_s4_editor_sanitizer_images() -> None:
    markup = (
        '<img src="cid:abc@x" alt="a" width="40" height="999999">'
        '<img src="https://remote.test/r.png" alt="remote">'
        f'<img src="{DATA_URL}" alt="pasted">'
        '<img alt="nosrc">'
    )
    default = sanitize_outgoing_html(markup)
    assert default == '<img src="cid:abc@x" alt="a" width="40">'  # cid only; bad height dropped
    seen: list[str] = []

    def hook(src: str) -> str | None:
        seen.append(src)
        if src.startswith("data:"):
            return "cid:new@mailhub"
        return src if src.startswith("cid:") else None

    clean = sanitize_outgoing_html(markup, on_image=hook)
    assert 'src="cid:new@mailhub" alt="pasted"' in clean
    assert "remote" not in clean and "nosrc" not in clean
    assert any(s.startswith("https://remote.test") for s in seen)
    assert cid_references(clean) == ["abc@x", "new@mailhub"]
    assert cid_references(clean + clean) == ["abc@x", "new@mailhub"]


def test_s4_editor_parse_data_image() -> None:
    assert parse_data_image(DATA_URL) == ("image/png", PNG)
    assert parse_data_image("data:image/svg+xml;base64,PHN2Zz4=") is None
    assert parse_data_image("data:image/png;base64,***") is None
    assert parse_data_image("https://x.test/a.png") is None


# -- HTML -> plain text ----------------------------------------------------------------------


def test_s4_editor_html_to_text_blocks_lists_links_tables_quotes() -> None:
    markup = (
        "<div><b>Hello</b>   world</div><div><br></div>"
        "<ul><li>one</li><li>two<ul><li>deep</li></ul></li></ul>"
        '<ol start="3"><li>three</li><li>four</li></ol>'
        '<div>See <a href="https://ex.test/a">the docs</a>, '
        '<a href="https://ex.test/b">https://ex.test/b</a> or '
        '<a href="mailto:ana@ex.test">ana@ex.test</a></div>'
        "<table><tr><th>Name</th><th>Qty</th></tr><tr><td>Tea\nleaves</td><td>2</td></tr>"
        "</table>"
        "<blockquote><div>quoted</div><div><br></div><div>more</div></blockquote>"
        "<hr><p>para one</p><p>para two</p>"
        '<img src="cid:x" alt="chart"><pre>  keep   spaces\n  here</pre>'
    )
    assert html_to_plain(markup) == (
        "Hello world\n"
        "\n"
        "- one\n"
        "- two\n"
        "  - deep\n"
        "3. three\n"
        "4. four\n"
        "See the docs <https://ex.test/a>, https://ex.test/b or ana@ex.test\n"
        "Name | Qty\n"
        "Tea leaves | 2\n"
        "> quoted\n"
        ">\n"
        "> more\n"
        "--------------------\n"
        "para one\n"
        "\n"
        "para two\n"
        "\n"
        "[chart]\n"
        "  keep   spaces\n"
        "  here"
    )


def test_s4_editor_html_to_text_rtl_and_signature() -> None:
    markup = (
        '<div dir="rtl">مرحبا بالعالم</div><div dir="auto">שלום, <b>world</b></div>'
        + '<div dir="auto"><br></div>'
        + signature_html("د. علي\nLab")
    )
    expected = "مرحبا بالعالم\nשלום, world\n\n-- \nد. علي\nLab"  # noqa: RUF001
    assert html_to_plain(markup) == expected


def test_s4_editor_text_to_html_escapes_and_keeps_lines() -> None:
    assert text_to_html("a <b>&\n\nع") == (
        '<div dir="auto">a &lt;b&gt;&amp;</div><div dir="auto"><br></div><div dir="auto">ع</div>'
    )
    assert html_to_plain(text_to_html("one\n\ntwo")) == "one\n\ntwo"


# -- signatures, quotes, direction -----------------------------------------------------------


def test_s4_editor_signature_html() -> None:
    sig = signature_html('<p onclick="x()">Ada <b>Lovelace</b></p><script>alert(1)</script>')
    assert sig == '<div class="mh-signature" dir="auto">-- <br><p>Ada <b>Lovelace</b></p></div>'
    assert signature_html("Ana 🚀\nLine two") == (
        '<div class="mh-signature" dir="auto">-- <br>Ana 🚀<br>Line two</div>'
    )
    assert signature_html("") == "" and signature_html("<script>x</script>") == ""
    assert sanitize_outgoing_html(sig) == sig


def test_s4_editor_replace_signature() -> None:
    a, b = signature_html("Ada"), signature_html("Bob <i>B</i>")
    body = f"<div>Hi</div>{a}<div>after</div>"
    assert replace_signature(body, a, b) == f"<div>Hi</div>{b}<div>after</div>"
    assert replace_signature(body, a, "") == "<div>Hi</div><div>after</div>"
    edited = body.replace("Ada", "Ada (edited)")
    assert replace_signature(edited, a, b) == edited  # the user changed it: leave it alone
    assert replace_signature("<div>no sig</div>", a, b) == "<div>no sig</div>"
    nested = signature_html("<div>x</div><div>y</div>")
    assert replace_signature(f"{nested}<div>z</div>", nested, b) == f"{b}<div>z</div>"


def test_s4_editor_reply_quote_and_forward_html() -> None:
    q = quote_html("On Mon, Carol <carol@ext.test> wrote:", "<div>Shall we <b>meet</b>?</div>")
    assert "On Mon, Carol &lt;carol@ext.test&gt; wrote:" in q
    assert '<blockquote type="cite"' in q and "<b>meet</b>" in q
    assert sanitize_outgoing_html(q) == q
    assert html_to_plain(q) == "On Mon, Carol <carol@ext.test> wrote:\n> Shall we meet?"
    f = forward_html(["From: <x@y>", "Subject: S"], "<div>body</div>", ["note & more"])
    assert "From: &lt;x@y&gt;<br>Subject: S" in f and "note &amp; more" in f
    assert html_to_plain(f) == "From: <x@y>\nSubject: S\n\nbody\n\nnote & more"


def test_s4_editor_resolve_auto_dir_and_document() -> None:
    out = resolve_auto_dir(
        '<div dir="auto">مرحبا hi</div><div dir="auto">hi مرحبا</div>'
        '<div dir="auto">123 !</div><div dir="rtl">x</div>'
    )
    assert out == (
        '<div dir="rtl">مرحبا hi</div><div dir="ltr">hi مرحبا</div>'
        '<div dir="auto">123 !</div><div dir="rtl">x</div>'
    )
    doc = outgoing_document('<div dir="auto">שלום</div>')
    assert doc.startswith("<!DOCTYPE html><html>") and '<meta charset="utf-8">' in doc
    assert '<div dir="rtl">שלום</div>' in doc


def test_s4_editor_collapse_quotes_for_the_reader() -> None:
    markup = (
        "<p>x</p><blockquote>a<blockquote>b</blockquote></blockquote>"
        '<div class="gmail_quote">g</div>'
    )
    out = collapse_quotes(markup)
    assert out.count("<details") == 2  # outermost quotes only
    assert out.count("<summary") == 2 and "Show quoted text" in out
    assert collapse_quotes("<p>nothing quoted</p>") == "<p>nothing quoted</p>"
    assert collapse_quotes("<blockquote> </blockquote>") == "<blockquote> </blockquote>"


def test_s4_editor_tree_roundtrip_escapes() -> None:
    tree = parse_fragment('<p title="a &quot;q&quot;">1 &lt; 2 &amp; <br/>x</p><img src="cid:a">')
    assert serialize(tree) == '<p title="a &quot;q&quot;">1 &lt; 2 &amp; <br>x</p><img src="cid:a">'
