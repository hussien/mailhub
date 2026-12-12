"""T-SYNC-09: non-UTF-8 and malformed messages decode, store and never crash the parser."""

from __future__ import annotations

from email.header import Header
from email.message import EmailMessage

from hypothesis import given, settings
from hypothesis import strategies as st

from mailhub.domain.mime import decode_bytes, parse_message, synthetic_message_id
from tests.fixtures.corpus import build_corpus


def test_t_sync_09_whole_corpus_parses() -> None:
    for sample in build_corpus():
        p = parse_message(sample.raw)
        assert p.message_id.startswith("<") and p.message_id.endswith(">")
        assert isinstance(p.subject, str) and isinstance(p.preview, str)


def test_t_sync_09_iso_2022_jp_and_rfc2047() -> None:
    m = EmailMessage()
    m["From"] = str(Header("山田 太郎", "iso-2022-jp").encode()) + " <yamada@example.jp>"
    m["To"] = "me@example.org"
    m["Subject"] = Header("会議の資料", "iso-2022-jp").encode()
    m["Message-ID"] = "<jp1@example.jp>"
    m.set_content(
        "会議の資料です".encode("iso-2022-jp"),
        maintype="text",
        subtype="plain",
        cte="7bit",
        params={"charset": "iso-2022-jp"},
    )
    p = parse_message(m.as_bytes())
    assert p.subject == "会議の資料"
    assert p.from_addr == "山田 太郎 <yamada@example.jp>"
    assert p.text_body.strip() == "会議の資料です"


def test_t_sync_09_wrong_declared_charset_falls_back() -> None:
    raw = (
        b"From: x@y.z\r\nMessage-ID: <w@c>\r\nSubject: =?utf-8?b?Q2Fmw6k=?=\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n\xe9t\xe9 \xe0 Paris\r\n"
    )
    p = parse_message(raw)
    assert p.subject == "Café"
    assert p.text_body.strip() == "été à Paris"  # invalid UTF-8 decoded as Windows-1252


def test_t_sync_09_unknown_charset_and_arabic_windows_1256() -> None:
    assert decode_bytes("اجتماع".encode("cp1256"), "windows-1256") == "اجتماع"
    assert decode_bytes(b"plain", "x-unknown-charset") == "plain"


def test_t_sync_09_missing_message_id_gets_stable_synthetic_id() -> None:
    raw = b"From: a@b.c\r\nSubject: no id\r\n\r\nbody\r\n"
    p1, p2 = parse_message(raw), parse_message(raw)
    assert p1.synthetic_id and p1.message_id == p2.message_id == synthetic_message_id(raw)
    assert p1.message_id.endswith("@mailhub.local>")
    assert parse_message(raw + b"x").message_id != p1.message_id


def test_t_sync_09_broken_mime_and_bad_date() -> None:
    raw = (
        b"From: x@y.z\r\nDate: not a date\r\nGarbage header line\r\nSubject: odd\r\n"
        b'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="zz"\r\n\r\n'
        b"--zz\r\nContent-Type: text/plain\r\n\r\nunterminated body\r\n"
    )
    p = parse_message(raw)
    assert p.date is None
    assert "unterminated body" in p.text_body


def test_threading_headers_and_attachments() -> None:
    corpus = {s.name: s for s in build_corpus()}
    reply = next(v for k, v in corpus.items() if k.startswith("thread-") and k.endswith("-2.eml"))
    p = parse_message(reply.raw)
    assert p.in_reply_to and len(p.references) == 2 and p.thread_root == p.references[0]
    att = parse_message(
        corpus["att-180.eml"].raw
        if "att-180.eml" in corpus
        else next(v.raw for k, v in corpus.items() if k.startswith("att-"))
    )
    assert att.attachments and att.attachments[0].size > 0
    inline = parse_message(next(v.raw for k, v in corpus.items() if k.startswith("inline-")))
    assert inline.attachments[0].inline and inline.attachments[0].content_id


@settings(max_examples=300, deadline=None)
@given(st.binary(max_size=2000))
def test_t_sync_09_never_raises_on_random_bytes(raw: bytes) -> None:
    parse_message(raw)
