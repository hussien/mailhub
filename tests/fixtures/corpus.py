"""Deterministic test mail corpus (about 300 messages), built in memory.

Covers plain text, HTML, multipart/alternative, inline images, attachments (PDF, DOCX, PNG,
ZIP), non-UTF-8 charsets, RFC 2047 headers, malformed MIME, long threads, missing Message-ID,
and academic-system notifications (OpenReview, CMT, EasyChair, journals). Hand-collected real
samples are added under ``tests/fixtures/mail/`` as later sprints need them.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.header import Header
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478"
    "9c6360000002000154a24f5d0000000049454e44ae426082"
)
PDF_MIN = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
START = datetime(2026, 2, 1, 8, 0, tzinfo=UTC)


@dataclass(frozen=True)
class Sample:
    name: str
    category: str
    raw: bytes


def _base(
    rng: random.Random, i: int, subject: str, sender: str = "alice@example.com"
) -> EmailMessage:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = "me@university.edu"
    m["Subject"] = subject
    m["Date"] = format_datetime(START + timedelta(hours=i, minutes=rng.randint(0, 59)))
    m["Message-ID"] = make_msgid(idstring=f"c{i}", domain="corpus.test")
    return m


def _plain(rng: random.Random, i: int) -> Sample:
    m = _base(rng, i, f"Plain note {i}")
    m.set_content(f"Hello,\n\nThis is plain message {i}.\n")
    return Sample(f"plain-{i}.eml", "plain", m.as_bytes())


def _html(rng: random.Random, i: int) -> Sample:
    m = _base(rng, i, f"Newsletter {i}", "news@list.example.com")
    m["List-Unsubscribe"] = "<mailto:unsub@list.example.com>"
    m.set_content(f"Text version {i}")
    m.add_alternative(
        f"<p>HTML <b>version</b> {i}<img src='https://track.example/p.gif'></p>", subtype="html"
    )
    return Sample(f"alt-{i}.eml", "multipart_alternative", m.as_bytes())


def _inline_image(rng: random.Random, i: int) -> Sample:
    m = _base(rng, i, f"Figure draft {i}")
    m.set_content("See figure.")
    cid = make_msgid(domain="corpus.test")
    m.add_alternative(f"<p>Figure:</p><img src='cid:{cid[1:-1]}'>", subtype="html")
    m.get_payload()[1].add_related(PNG_1PX, "image", "png", cid=cid)
    return Sample(f"inline-{i}.eml", "inline_image", m.as_bytes())


def _attachments(rng: random.Random, i: int) -> Sample:
    m = _base(rng, i, f"Invoice March {i}", "billing@vendor.example")
    m.set_content("Attached.")
    kind = i % 4
    if kind == 0:
        m.add_attachment(PDF_MIN, "application", "pdf", filename=f"invoice_{i}.pdf")
    elif kind == 1:
        m.add_attachment(
            b"PK\x03\x04docx",
            "application",
            "vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename=f"paper_v{i % 3 + 1}.docx",
        )
    elif kind == 2:
        m.add_attachment(PNG_1PX, "image", "png", filename=f"plot_{i}.png")
    else:
        m.add_attachment(b"PK\x05\x06" + b"\0" * 18, "application", "zip", filename="data.zip")
    return Sample(f"att-{i}.eml", "attachment", m.as_bytes())


def _charset(rng: random.Random, i: int) -> Sample:
    charsets = [
        ("iso-2022-jp", "会議の資料"),
        ("iso-8859-1", "Réunion à Paris"),
        ("windows-1256", "اجتماع المشروع"),
        ("koi8-r", "Отчёт"),
    ]
    cs, text = charsets[i % len(charsets)]
    m = _base(rng, i, "")
    del m["Subject"]
    m["Subject"] = Header(text, cs).encode()  # RFC 2047 encoded-word
    m.set_content(text + "\n", charset=cs) if cs != "iso-2022-jp" else m.set_content(
        text.encode(cs), maintype="text", subtype="plain", cte="7bit", params={"charset": cs}
    )  # type: ignore[call-arg]
    return Sample(f"charset-{i}.eml", "charset", m.as_bytes())


def _malformed(rng: random.Random, i: int) -> Sample:
    date = format_datetime(START + timedelta(hours=i))
    variants = [
        # missing Message-ID, broken boundary
        f"From: x@y.z\r\nSubject: broken {i}\r\nDate: {date}\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/mixed; boundary="zzz"\r\n\r\n--zzz\r\nContent-Type: text/plain'
        "\r\n\r\nbody without closing boundary\r\n",
        # wrong declared charset
        f"From: x@y.z\r\nMessage-ID: <bad{i}@c>\r\nSubject: wrong charset\r\nDate: {date}\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n\r\n\xe9t\xe9\r\n",
        # garbage date and header without colon
        f"From: x@y.z\r\nMessage-ID: <bad2{i}@c>\r\nDate: not a date\r\nGarbage header line\r\n"
        "Subject: odd\r\n\r\nbody\r\n",
    ]
    return Sample(f"malformed-{i}.eml", "malformed", variants[i % len(variants)].encode("latin-1"))


def _thread(rng: random.Random, start: int, length: int) -> Iterator[Sample]:
    root_id = make_msgid(idstring=f"t{start}", domain="corpus.test")
    refs: list[str] = []
    for k in range(length):
        m = _base(
            rng,
            start + k,
            ("Re: " if k else "") + f"Project plan {start}",
            "bob@example.com" if k % 2 else "alice@example.com",
        )
        if k:
            del m["Message-ID"]
            m["Message-ID"] = make_msgid(idstring=f"t{start}-{k}", domain="corpus.test")
            m["In-Reply-To"] = refs[-1]
            m["References"] = " ".join(refs)
        else:
            del m["Message-ID"]
            m["Message-ID"] = root_id
        refs.append(m["Message-ID"])
        m.set_content(f"Reply {k} in thread {start}")
        yield Sample(f"thread-{start}-{k}.eml", "thread", m.as_bytes())


ACADEMIC = [
    ("noreply@openreview.net", "[ICLR 2027] Submission received: Sparse Attention Revisited"),
    ("noreply@openreview.net", "[NeurIPS 2026] Decision on your submission #4211"),
    ("email@msr-cmt.org", "VLDB 2027: Invitation to review"),
    ("noreply@easychair.org", "SIGMOD 2027 notification for paper 187"),
    ("onbehalfof@manuscriptcentral.com", "Manuscript ID TKDE-2026-11-0042 - Revision requested"),
    ("em@editorialmanager.com", "Your submission to Information Systems - Accept"),
    ("noreply@openreview.net", "OpenReview newsletter: new features"),  # must NOT be detected
]


def _academic(rng: random.Random, i: int) -> Sample:
    sender, subject = ACADEMIC[i % len(ACADEMIC)]
    m = _base(rng, i, subject, sender)
    m.set_content(f"Dear author,\n\n{subject}.\n\nBest,\nProgram chairs\n")
    return Sample(f"academic-{i}.eml", "academic", m.as_bytes())


def build_corpus(seed: int = 7) -> list[Sample]:
    rng = random.Random(seed)
    out: list[Sample] = []
    i = 0
    for maker, n in [
        (_plain, 72),
        (_html, 40),
        (_inline_image, 20),
        (_attachments, 40),
        (_charset, 20),
        (_malformed, 15),
        (_academic, 35),
    ]:
        for _ in range(n):
            out.append(maker(rng, i))
            i += 1
    for length in (2, 3, 5, 8, 40):  # 58 messages, one very long thread
        out.extend(_thread(rng, i, length))
        i += length
    return out
