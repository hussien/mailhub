# ruff: noqa: RUF002  (Arabic examples in the docstring on purpose)
"""Search text handling (SRCH-1): one normalizer for the full-text index and for queries, a safe
FTS5 query builder, and highlighting on the original text. Pure functions, no I/O.

Normalization (``normalize_for_index``), applied to every indexed column and to every query term:

* NFKC compatibility folding (full-width letters, ligatures such as U+FEFB, presentation forms).
* Every combining mark (Unicode category Mn/Me) and format character (Cf: ZWJ/ZWNJ, LRM/RLM) is
  removed. SQLite's ``unicode61`` tokenizer treats Arabic tashkeel (U+064B..U+065F, U+0670) as
  separators, so "مَرْحَبًا" would be split into single letters; without the marks it stays one
  word. For Latin text this is what ``remove_diacritics 2`` does anyway (café -> cafe).
* Tatweel (U+0640) is removed.
* Alef forms أ إ آ ٱ -> ا (أ إ آ fall out of the decomposition, ٱ is mapped explicitly). The
  same decomposition also folds ؤ -> و and ئ -> ي (hamza carriers), which is what users type.
* ى (alef maksura) -> ي and ة (taa marbuta) -> ه. Both are commonly typed either way, so a search
  for "مدرسه" finds "مدرسة" and the other way round. Persian ی and ک map to Arabic ي and ك.

Highlighting works on the ORIGINAL text: ``normalize_with_map`` keeps, for each normalized
character, the index of the original character it came from, so a match found in the
normalized text is cut out of the original (with its diacritics) for display.

Query syntax: bare words (prefix match), "quoted phrases" (exact sequence), and the operators
``from:``, ``to:`` and ``subject:``. Everything else is literal text: FTS5 operators (AND, OR,
NOT, NEAR), ``*``, parentheses, column filters and lone quotes typed by the user never reach
FTS5 as syntax. Each term is emitted as an FTS5 string made only of letter/digit tokens.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache

MAX_QUERY_CHARS = 1000
MAX_TERMS = 32
MAX_TOKEN_CHARS = 100

_DROP_CATEGORIES = frozenset({"Mn", "Me", "Cf"})
_TATWEEL = "\u0640"
_CHAR_MAP = {
    "\u0671": "\u0627",  # alef wasla -> alef
    "\u0649": "\u064a",  # alef maksura -> yeh
    "\u0629": "\u0647",  # taa marbuta -> heh
    "\u06cc": "\u064a",  # Farsi yeh -> Arabic yeh
    "\u06a9": "\u0643",  # keheh -> kaf
}
# Python's \w without "_" is letters and digits: the same token characters as unicode61's
# default "L* N*" categories (Co is too rare to matter).
_TOKEN = re.compile(r"[^\W_]+")
_INPUT = re.compile(r'(?:(?P<field>[A-Za-z]+):)?(?:"(?P<phrase>[^"]*)"|(?P<word>[^\s"]+))')
_WS = re.compile(r"\s+")

# User operator -> FTS5 column.
FIELD_COLUMNS = {"from": "sender", "to": "recipients", "subject": "subject"}
FTS_COLUMNS = ("subject", "sender", "recipients", "body", "attachment_names")


@lru_cache(maxsize=8192)
def _fold_char(ch: str) -> str:
    out = []
    for c in unicodedata.normalize("NFKD", ch):
        if c == _TATWEEL or unicodedata.category(c) in _DROP_CATEGORIES:
            continue
        out.append(_CHAR_MAP.get(c, c))
    return unicodedata.normalize("NFC", "".join(out))


def normalize_for_index(text: str) -> str:
    """The text as it is stored in (and searched against) the full-text index."""
    return "".join(map(_fold_char, text))


def normalize_with_map(text: str) -> tuple[str, list[int]]:
    """Normalized text plus, for each of its characters, the index in ``text`` it came from."""
    out: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text):
        folded = _fold_char(ch)
        if folded:
            out.append(folded)
            index.extend([i] * len(folded))
    return "".join(out), index


def _canon(token: str) -> str:
    """Case-folded index form of one token (lower() can add marks, e.g. İ -> i + U+0307)."""
    return normalize_for_index(token.lower())


def tokenize(text: str) -> list[str]:
    """Index tokens of ``text`` after normalization, lower-cased, as unicode61 would see them."""
    return [_canon(m.group())[:MAX_TOKEN_CHARS] for m in _TOKEN.finditer(normalize_for_index(text))]


# -- parsing --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Term:
    tokens: tuple[str, ...]
    raw: str  # what the user typed (without operator and quotes), for server search
    phrase: bool = False
    field: str | None = None  # from, to, subject

    @property
    def prefix(self) -> bool:
        """Bare words match as prefixes ("rep" finds "report"); phrases match exactly."""
        return not self.phrase

    @property
    def column(self) -> str | None:
        return FIELD_COLUMNS.get(self.field) if self.field else None

    def fts(self) -> str:
        body = " ".join(self.tokens).replace('"', '""')
        expr = f'"{body}"' + ("*" if self.prefix else "")
        return f"{self.column} : {expr}" if self.column else expr


@dataclass(frozen=True)
class ParsedQuery:
    terms: tuple[Term, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.terms

    def fts_match(self) -> str | None:
        """The FTS5 MATCH expression (terms ANDed), or None when there is nothing to match."""
        return " ".join(t.fts() for t in self.terms) or None

    def matcher(self, column: str | None = None) -> Matcher:
        """Highlighter for one column: terms without an operator plus those aimed at it."""
        return Matcher.of([t for t in self.terms if t.column is None or t.column == column])

    def words(self, field_name: str | None = None) -> tuple[str, ...]:
        return tuple(t.raw for t in self.terms if t.field == field_name)


def _strip_punct(word: str) -> str:
    m = list(_TOKEN.finditer(word))
    return word[m[0].start() : m[-1].end()] if m else ""


def parse_query(text: str | None) -> ParsedQuery:
    """Turn what the user typed into terms. Never raises; unusable input gives no terms."""
    if not text:
        return ParsedQuery()
    text = text[:MAX_QUERY_CHARS].replace("\x00", " ")
    if text.count('"') % 2:  # a lone quote is ignored
        i = text.rfind('"')
        text = text[:i] + " " + text[i + 1 :]
    terms: list[Term] = []
    for m in _INPUT.finditer(text):
        fld = (m.group("field") or "").lower() or None
        phrase = m.group("phrase")
        word = m.group("word")
        if fld is not None and fld not in FIELD_COLUMNS:  # e.g. "http://x": literal text
            if phrase is not None:
                terms.extend(_term(m.group("field") + ":", False, None))
                terms.extend(_term(phrase, True, None))
                continue
            word = f"{m.group('field')}:{word}"
            fld = None
        if phrase is not None:
            terms.extend(_term(phrase, True, fld))
        elif word is not None:
            terms.extend(_term(word, False, fld))
        if len(terms) >= MAX_TERMS:
            break
    return ParsedQuery(tuple(terms[:MAX_TERMS]))


def _term(raw: str, phrase: bool, fld: str | None) -> list[Term]:
    tokens = tuple(tokenize(raw))
    if not tokens:
        return []
    shown = raw.strip() if phrase else _strip_punct(raw)
    return [Term(tokens, _WS.sub(" ", shown), phrase, fld)]


# -- highlighting ---------------------------------------------------------------------------

Segment = tuple[str, bool]  # (text, is_match)


@dataclass(frozen=True)
class Matcher:
    exact: frozenset[str] = frozenset()
    prefixes: tuple[str, ...] = ()

    @classmethod
    def of(cls, terms: list[Term]) -> Matcher:
        exact: set[str] = set()
        prefixes: list[str] = []
        for t in terms:
            exact.update(t.tokens)
            if t.prefix:
                prefixes.append(t.tokens[-1])
        return cls(frozenset(exact), tuple(prefixes))

    def __bool__(self) -> bool:
        return bool(self.exact)

    def matches(self, token: str) -> bool:
        return token in self.exact or any(token.startswith(p) for p in self.prefixes)

    def spans(self, text: str) -> list[tuple[int, int]]:
        """Match spans in the ORIGINAL ``text`` (including marks attached to the word)."""
        if not self.exact:
            return []
        norm, index = normalize_with_map(text)
        kept = set(index)
        spans: list[tuple[int, int]] = []
        for m in _TOKEN.finditer(norm):
            if not self.matches(_canon(m.group())):
                continue
            start, end = index[m.start()], index[m.end() - 1] + 1
            while end < len(text) and end not in kept and not text[end].isspace():
                end += 1  # trailing tashkeel/tatweel belong to the word
            if spans and start <= spans[-1][1]:
                spans[-1] = (spans[-1][0], max(end, spans[-1][1]))
            else:
                spans.append((start, end))
        return spans


@dataclass(frozen=True)
class Highlighted:
    segments: list[Segment] = field(default_factory=list)
    matched: bool = False

    @property
    def text(self) -> str:
        return "".join(s for s, _ in self.segments)


def _cut(text: str, spans: list[tuple[int, int]], lo: int, hi: int) -> list[Segment]:
    out: list[Segment] = []
    pos = lo
    for s, e in spans:
        s, e = max(s, lo), min(e, hi)
        if e <= s:
            continue
        if s > pos:
            out.append((text[pos:s], False))
        out.append((text[s:e], True))
        pos = e
    if pos < hi:
        out.append((text[pos:hi], False))
    return [(_WS.sub(" ", t), hit) for t, hit in out if t]


def highlight(text: str, matcher: Matcher) -> Highlighted:
    """The whole text, cut into plain and matching segments."""
    spans = matcher.spans(text)
    return Highlighted(_cut(text, spans, 0, len(text)), bool(spans))


def snippet(text: str, matcher: Matcher, *, before: int = 60, width: int = 220) -> Highlighted:
    """A window of ``text`` around the first match, or an unmatched empty result."""
    spans = matcher.spans(text)
    if not spans:
        return Highlighted()
    first_start, first_end = spans[0]
    lo = max(0, first_start - before)
    if lo > 0:
        space = text.find(" ", lo, first_start)
        lo = space + 1 if space != -1 else lo
    hi = min(len(text), max(lo + width, first_end))
    if hi < len(text):
        space = text.rfind(" ", first_end, hi)
        hi = space if space != -1 else hi
    segs = _cut(text, spans, lo, hi)
    if segs and not segs[0][1]:
        segs[0] = (segs[0][0].lstrip(), False)
    if segs and not segs[-1][1]:
        segs[-1] = (segs[-1][0].rstrip(), False)
    if lo > 0:
        segs.insert(0, ("… ", False))
    if hi < len(text):
        segs.append((" …", False))
    return Highlighted([s for s in segs if s[0]], True)


# -- server search --------------------------------------------------------------------------


@dataclass(frozen=True)
class ServerQuery:
    """Provider-neutral server search (IMAP SEARCH): every given criterion must hold."""

    text: tuple[str, ...] = ()
    subject: tuple[str, ...] = ()
    from_: tuple[str, ...] = ()
    to: tuple[str, ...] = ()
    since: date | None = None  # on or after
    before: date | None = None  # strictly before
    unread: bool = False
    flagged: bool = False
    limit: int = 100  # newest hits per folder

    @property
    def is_empty(self) -> bool:
        """No text criterion: a date/flag-only server search would list whole folders."""
        return not (self.text or self.subject or self.from_ or self.to)


# -- attachment types -----------------------------------------------------------------------

# name -> (content-type prefixes, filename extensions)
ATTACHMENT_TYPES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "pdf": (("application/pdf",), ("pdf",)),
    "image": (("image/",), ("png", "jpg", "jpeg", "gif", "webp", "heic", "bmp", "tif", "tiff")),
    "document": (
        (
            "application/msword",
            "application/vnd.openxmlformats-officedocument.wordprocessingml",
            "application/vnd.oasis.opendocument.text",
            "application/rtf",
        ),
        ("doc", "docx", "odt", "rtf"),
    ),
    "spreadsheet": (
        (
            "application/vnd.ms-excel",
            "application/vnd.openxmlformats-officedocument.spreadsheetml",
            "application/vnd.oasis.opendocument.spreadsheet",
            "text/csv",
        ),
        ("xls", "xlsx", "ods", "csv"),
    ),
    "presentation": (
        (
            "application/vnd.ms-powerpoint",
            "application/vnd.openxmlformats-officedocument.presentationml",
            "application/vnd.oasis.opendocument.presentation",
        ),
        ("ppt", "pptx", "odp"),
    ),
    "archive": (
        (
            "application/zip",
            "application/x-zip",
            "application/x-7z",
            "application/x-rar",
            "application/vnd.rar",
            "application/gzip",
            "application/x-tar",
        ),
        ("zip", "7z", "rar", "gz", "tgz", "tar"),
    ),
    "calendar": (("text/calendar",), ("ics",)),
}
_EXT = re.compile(r"^[a-z0-9]{1,10}$")
_MIME = re.compile(r"^[a-z0-9.+-]+/[a-z0-9.+*-]*$")


def attachment_patterns(kind: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """Content-type prefixes and extensions for a type name (``pdf``), a bare extension
    (``key``) or a MIME type (``application/pdf``, ``image/*``). None if it is none of these."""
    k = kind.strip().lower().lstrip(".")
    if k in ATTACHMENT_TYPES:
        return ATTACHMENT_TYPES[k]
    if _MIME.match(k):
        return ((k.rstrip("*"),), ())
    if _EXT.match(k):
        return ((), (k,))
    return None
