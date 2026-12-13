"""Search text handling (domain/search_query.py): T-SRCH-02 (safe FTS5 queries) and the
normalization behind T-SRCH-03 (Arabic), plus highlighting on the original text."""

# ruff: noqa: RUF001  (Arabic sample text on purpose)
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import date

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from mailhub.domain.search_query import (
    ServerQuery,
    attachment_patterns,
    highlight,
    normalize_for_index,
    normalize_with_map,
    parse_query,
    snippet,
    tokenize,
)

NASTY = [
    '"',
    '""',
    '"""',
    "*",
    "**",
    "foo*",
    "(",
    ")",
    "(foo",
    "foo)",
    "( ) ( )",
    "AND",
    "OR",
    "NOT",
    "NEAR",
    "foo AND",
    "OR bar",
    "NEAR(foo bar, 2)",
    "foo NOT bar",
    "'; DROP TABLE message; --",
    "1=1; SELECT * FROM message",
    "subject:",
    "from:",
    'from:"',
    "body:foo",
    "{subject}: x",
    "^foo",
    "-foo",
    "+foo",
    "foo:bar:baz",
    'a"b"c',
    "\x00",
    "\\",
    "%_",
    "",
    "   ",
    "\t\n",
]


@pytest.fixture
def fts() -> Iterator[sqlite3.Connection]:
    con = sqlite3.connect(":memory:")
    con.execute(  # same definition as migration 0001
        "CREATE VIRTUAL TABLE message_fts USING fts5(subject, sender, recipients, body, "
        "attachment_names, tokenize = 'unicode61 remove_diacritics 2')"
    )
    con.execute("CREATE TABLE message (id INTEGER PRIMARY KEY)")
    rows = [
        (1, "Quarterly report", "Alice <alice@example.com>", "bob@example.com", "drop table now"),
        (2, "Lunch", "Carol <carol@x.org>", "me@x.org", "the exact phrase is here"),
        (3, "مَرْحَبًا بالعالم", "سارة <sara@example.com>", "me@x.org", "نص عربي"),
    ]
    for rid, subj, sender, rcpt, body in rows:
        con.execute("INSERT INTO message(id) VALUES (?)", (rid,))
        con.execute(
            "INSERT INTO message_fts(rowid, subject, sender, recipients, body, attachment_names) "
            "VALUES (?, ?, ?, ?, ?, '')",
            (rid, *(normalize_for_index(x) for x in (subj, sender, rcpt, body))),
        )
    yield con
    con.close()


def run(con: sqlite3.Connection, text: str) -> list[int]:
    expr = parse_query(text).fts_match()
    if expr is None:
        return []
    rows = con.execute(
        "SELECT rowid FROM message_fts WHERE message_fts MATCH ? ORDER BY rowid", (expr,)
    ).fetchall()
    return [r[0] for r in rows]


@pytest.mark.parametrize("text", NASTY)
def test_t_srch_02_special_input_is_sanitized(fts: sqlite3.Connection, text: str) -> None:
    expr = parse_query(text).fts_match()
    if expr is not None:
        # Only quoted strings (of letters/digits), column filters and "*" after a string.
        assert "(" not in expr and ")" not in expr and "'" not in expr and ";" not in expr
    run(fts, text)  # no sqlite3.OperationalError
    assert fts.execute("SELECT count(*) FROM message").fetchone()[0] == 3  # nothing dropped


def test_t_srch_02_operators_are_literal_words(fts: sqlite3.Connection) -> None:
    assert parse_query("foo AND bar").fts_match() == '"foo"* "and"* "bar"*'
    assert parse_query("NEAR(a b)").fts_match() == '"near a"* "b"*'
    assert run(fts, "drop table") == [1]  # the words, as text
    assert run(fts, "'; DROP TABLE message; --") == []  # "message" is not in row 1
    assert run(fts, "OR") == [2, 3]  # a literal prefix: "x.org"
    assert run(fts, "NOT") == []


def test_t_srch_02_empty_and_punctuation_only_give_no_query() -> None:
    for text in ("", "   ", "\t\n", "*", "( )", '"', '""', "--", None):
        assert parse_query(text).is_empty
        assert parse_query(text).fts_match() is None


def test_t_srch_02_quoted_phrase_matches_exactly(fts: sqlite3.Connection) -> None:
    assert run(fts, '"exact phrase"') == [2]
    assert run(fts, '"phrase exact"') == []
    assert run(fts, '"exact phr"') == []  # phrases are not prefixes
    assert run(fts, "exact phr") == [2]  # bare words are
    assert parse_query('"exact phrase"').terms[0].phrase


def test_t_srch_02_lone_quote_is_ignored(fts: sqlite3.Connection) -> None:
    assert parse_query('report"').fts_match() == '"report"*'
    assert parse_query('"exact phrase" "lone').fts_match() == '"exact phrase" "lone"*'
    assert run(fts, '"quarterly') == [1]


def test_t_srch_02_field_operators_map_to_columns(fts: sqlite3.Connection) -> None:
    q = parse_query('from:alice to:bob subject:"quarterly report" Body:x')
    assert q.fts_match() == (
        'sender : "alice"* recipients : "bob"* subject : "quarterly report" "body x"*'
    )
    assert run(fts, "from:alice") == [1]
    assert run(fts, "from:bob") == []
    assert run(fts, "to:bob") == [1]
    assert run(fts, "subject:lunch") == [2]
    assert run(fts, "http://x.org") == []  # unknown operator stays text
    assert parse_query("http://x.org").terms[0].field is None
    assert parse_query('x:"a b"').fts_match() == '"x"* "a b"'


def test_t_srch_02_long_input_is_capped() -> None:
    q = parse_query(" ".join(f"w{i}" for i in range(500)))
    assert len(q.terms) == 32
    assert len(parse_query("x" * 5000).terms[0].tokens[0]) == 100


@settings(max_examples=300, deadline=None)
@given(st.text(max_size=200))
def test_t_srch_02_property_random_text_never_raises(text: str) -> None:
    con = sqlite3.connect(":memory:")
    try:
        con.execute(
            "CREATE VIRTUAL TABLE t USING fts5(a, b, tokenize='unicode61 remove_diacritics 2')"
        )
        con.execute("INSERT INTO t(a, b) VALUES ('hello world', 'x')")
        q = parse_query(text)
        expr = q.fts_match()
        if expr is not None:
            expr = expr.replace("sender :", "a :").replace("recipients :", "a :")
            expr = expr.replace("subject :", "a :")
            con.execute("SELECT rowid FROM t WHERE t MATCH ?", (expr,)).fetchall()
        highlight(text, q.matcher())
        snippet(text, q.matcher())
    finally:
        con.close()


# -- Arabic and normalization (T-SRCH-03, unit part) ---------------------------------------


def test_t_srch_03_normalizer_strips_tashkeel_and_tatweel() -> None:
    assert normalize_for_index("مَرْحَبًا") == "مرحبا"
    assert normalize_for_index("مـــرحبا") == "مرحبا"
    assert normalize_for_index("هٰذا") == "هذا"  # superscript alef U+0670


def test_t_srch_03_normalizer_folds_alef_yeh_teh_marbuta() -> None:
    for form in ("أحمد", "إحمد", "آحمد", "ٱحمد"):
        assert normalize_for_index(form) == "احمد"
    assert normalize_for_index("مستشفى") == normalize_for_index("مستشفي")
    assert normalize_for_index("مدرسة") == normalize_for_index("مدرسه")
    assert normalize_for_index("ﻻ") == "لا"  # NFKC: lam-alef ligature
    assert normalize_for_index("Ｃafé") == "Cafe"


def test_t_srch_03_arabic_search_ignores_diacritics(fts: sqlite3.Connection) -> None:
    assert run(fts, "مرحبا") == [3]
    assert run(fts, "مَرْحَبًا") == [3]
    assert run(fts, "سارة") == [3]  # sender
    assert run(fts, "ساره") == [3]


def test_normalize_with_map_points_back_to_original() -> None:
    text = "قال مَرْحَبًا"
    norm, index = normalize_with_map(text)
    assert norm == "قال مرحبا"
    assert len(index) == len(norm)
    assert [text[i] for i in index] == list(norm)


def test_highlight_returns_original_text_with_marks() -> None:
    q = parse_query("مرحبا اهلا")
    h = highlight("قال: مَرْحَبًا يا أهلاً وسهلاً", q.matcher())
    assert h.matched
    assert h.text == "قال: مَرْحَبًا يا أهلاً وسهلاً"
    assert [t for t, hit in h.segments if hit] == ["مَرْحَبًا", "أهلاً"]


def test_highlight_prefix_case_and_mixed_direction() -> None:
    q = parse_query("REP مرح")
    h = highlight("The Report: مَرْحَبًا Reply", q.matcher())
    assert [t for t, hit in h.segments if hit] == ["Report", "مَرْحَبًا", "Reply"]
    assert not highlight("nothing here", q.matcher()).matched
    assert highlight("anything", parse_query("").matcher()).segments == [("anything", False)]


def test_highlight_phrase_tokens_are_exact() -> None:
    q = parse_query('"exact phrase"')
    hits = [t for t, hit in highlight("exactly the exact phrase", q.matcher()).segments if hit]
    assert hits == ["exact", "phrase"]  # not "exactly"


def test_matcher_respects_columns() -> None:
    q = parse_query("from:alice report")
    assert [t for t, h in highlight("alice report", q.matcher("body")).segments if h] == ["report"]
    assert [t for t, h in highlight("alice", q.matcher("sender")).segments if h] == ["alice"]


def test_snippet_window_around_first_match() -> None:
    text = "intro " * 40 + "the zebracorn\n\nappears   here " + "tail " * 100
    s = snippet(text, parse_query("zebra").matcher(), before=30, width=80)
    assert s.matched
    assert s.segments[0] == ("… ", False)
    assert s.segments[-1] == (" …", False)
    assert ("zebracorn", True) in s.segments
    assert "\n" not in s.text and "   " not in s.text
    assert len(s.text) < 100
    assert not snippet("no match", parse_query("zebra").matcher()).matched


def test_snippet_short_text_has_no_ellipsis() -> None:
    s = snippet("a zebra", parse_query("zebra").matcher())
    assert s.segments == [("a ", False), ("zebra", True)]


def test_tokenize_matches_unicode61_words() -> None:
    assert tokenize("Alice <alice@example.com>") == ["alice", "alice", "example", "com"]
    assert tokenize("İstanbul") == ["istanbul"]
    assert tokenize("snake_case") == ["snake", "case"]


def test_attachment_patterns() -> None:
    assert attachment_patterns("PDF") == (("application/pdf",), ("pdf",))
    assert attachment_patterns(".key") == ((), ("key",))
    assert attachment_patterns("image/*") == (("image/",), ())
    assert attachment_patterns("application/zip") == (("application/zip",), ())
    assert attachment_patterns("no such thing!") is None
    assert attachment_patterns("") is None


def test_server_query_emptiness() -> None:
    assert ServerQuery().is_empty
    assert ServerQuery(since=date(2026, 1, 1), unread=True).is_empty
    assert not ServerQuery(text=("x",)).is_empty
    assert parse_query('from:alice "big deal" x*').words(None) == ("big deal", "x")
    assert parse_query("from:alice").words("from") == ("alice",)
