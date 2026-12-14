"""T-ATT-03: malicious attachment file names are sanitized, saved only inside the target
folder, and give a Content-Disposition that header injection cannot break."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote

import pytest

from mailhub.domain.attachments import (
    MAX_NAME_BYTES,
    content_disposition,
    path_inside,
    safe_filename,
)

MALICIOUS = [
    "../../etc/passwd",
    "..\\..\\Windows\\System32\\drivers\\etc\\hosts",
    "/etc/shadow",
    "C:\\boot.ini",
    "report\x00.pdf.exe",
    "\x00",
    "invoice.pdf\r\nSet-Cookie: x=1",
    'a"; filename="evil.exe',
    "CON",
    "con.txt",
    "NUL.tar.gz",
    "LPT1",
    "com9.pdf",
    "aux .txt",
    "...",
    ". .",
    ".bashrc",
    "trailing. . ",
    "x" * 1000 + ".pdf",
    "ب" * 400 + ".pdf",
    "تقرير المشروع.pdf",
    "",
    "a/b\\c:d*e?f<g>h|i.txt",
]


@pytest.mark.parametrize("name", MALICIOUS)
def test_t_att_03_safe_filename_rules(name: str) -> None:
    safe = safe_filename(name)
    assert safe
    assert "/" not in safe and "\\" not in safe
    assert not any(ord(ch) < 32 or ord(ch) == 127 for ch in safe)
    assert not any(ch in safe for ch in '<>:"|?*')
    assert safe not in (".", "..") and not safe.startswith(".")
    assert not safe.endswith((".", " "))
    assert len(safe.encode("utf-8")) <= MAX_NAME_BYTES
    stem = safe.split(".")[0].strip().lower()
    assert stem not in {"con", "prn", "aux", "nul", "com9", "lpt1"}


def test_t_att_03_specific_names() -> None:
    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename("report\x00.pdf") == "report.pdf"
    assert safe_filename("CON.txt") == "_CON.txt"
    assert safe_filename("nul") == "_nul"
    assert safe_filename("") == "attachment"
    assert safe_filename("تقرير المشروع.pdf") == "تقرير المشروع.pdf"
    long = safe_filename("x" * 1000 + ".pdf")
    assert long.endswith(".pdf") and len(long.encode()) <= MAX_NAME_BYTES
    arabic = safe_filename("ب" * 400 + ".pdf")
    assert arabic.endswith(".pdf") and len(arabic.encode()) <= MAX_NAME_BYTES
    arabic.encode("utf-8").decode("utf-8")  # not cut inside a character


@pytest.mark.parametrize("name", MALICIOUS)
@pytest.mark.parametrize("inline", [False, True])
def test_t_att_03_content_disposition_is_one_safe_header(name: str, inline: bool) -> None:
    value = content_disposition(name, inline=inline)
    assert "\r" not in value and "\n" not in value and "\x00" not in value
    value.encode("latin-1")  # a header value that HTTP can carry
    assert value.startswith("inline;" if inline else "attachment;")
    # Exactly one quoted ASCII name and one RFC 5987 name, nothing injected around them.
    assert value.count('filename="') == 1 and value.count("filename*=UTF-8''") == 1
    quoted = value.split('filename="', 1)[1].split('"', 1)[0]
    assert quoted.isascii() and quoted and '"' not in quoted
    encoded = value.split("filename*=UTF-8''", 1)[1]
    assert ";" not in encoded and " " not in encoded
    assert unquote(encoded) == safe_filename(name)


def test_t_att_03_content_disposition_arabic() -> None:
    value = content_disposition("تقرير المشروع.pdf")
    assert 'filename="attachment.pdf"' in value
    assert unquote(value.split("''", 1)[1]) == "تقرير المشروع.pdf"
    header_injection = content_disposition("a.pdf\r\nX-Evil: 1")
    assert "\r" not in header_injection and "\n" not in header_injection
    assert "X-Evil: " not in header_injection


@pytest.mark.parametrize("name", MALICIOUS)
def test_t_att_03_save_never_escapes_target_folder(name: str, tmp_path: Path) -> None:
    target = tmp_path / "downloads"
    target.mkdir()
    dest = Path(str(path_inside(str(target), name)))
    assert dest.parent == target
    dest.write_bytes(b"data")
    assert dest.resolve().parent == target.resolve()
    assert [p.name for p in target.iterdir()] == [dest.name]
    # Nothing was written anywhere else under tmp_path.
    others = [p for p in tmp_path.rglob("*") if p.is_file() and p != dest]
    assert others == []
