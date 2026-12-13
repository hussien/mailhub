"""Attachment rules (Sprint 4): how each type is previewed, and safe file names.

Pure functions, no I/O. Used by ``services/attachments.py`` and the attachment routes.

Preview kinds:

* ``pdf``: shown by PDF.js in the app (the browser never runs the PDF itself).
* ``image``: raster images only (PNG, JPEG, GIF, WebP, BMP), shown in an ``<img>``.
* ``text``: text and code, shown as escaped, highlighted source. HTML and SVG are text too:
  their source is shown, never rendered, so no script inside them can run (T-ATT-04).
* ``none``: no preview; the viewer offers a download.
"""

from __future__ import annotations

import enum
import re
import unicodedata
from pathlib import PurePosixPath
from urllib.parse import quote

MAX_TEXT_PREVIEW = 2 * 1024 * 1024  # bigger text files are offered as a download only

RASTER_IMAGES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"})
_IMAGE_EXT = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif"}
_IMAGE_EXT |= {"webp": "image/webp", "bmp": "image/bmp"}

# Extension -> Pygments lexer alias. Also decides that a file is previewable as text.
TEXT_LANGUAGES: dict[str, str] = {
    "txt": "text",
    "log": "text",
    "md": "markdown",
    "rst": "rst",
    "csv": "text",
    "tsv": "text",
    "py": "python",
    "pyi": "python",
    "ipynb": "json",
    "js": "javascript",
    "mjs": "javascript",
    "ts": "typescript",
    "tsx": "tsx",
    "jsx": "jsx",
    "json": "json",
    "xml": "xml",
    "html": "html",
    "htm": "html",
    "svg": "xml",
    "css": "css",
    "yaml": "yaml",
    "yml": "yaml",
    "toml": "toml",
    "ini": "ini",
    "cfg": "ini",
    "sh": "bash",
    "bash": "bash",
    "ps1": "powershell",
    "bat": "batch",
    "c": "c",
    "h": "c",
    "cpp": "cpp",
    "cc": "cpp",
    "hpp": "cpp",
    "java": "java",
    "kt": "kotlin",
    "cs": "csharp",
    "go": "go",
    "rs": "rust",
    "rb": "ruby",
    "php": "php",
    "pl": "perl",
    "r": "r",
    "m": "matlab",
    "jl": "julia",
    "scala": "scala",
    "swift": "swift",
    "sql": "sql",
    "tex": "latex",
    "bib": "bibtex",
    "sty": "latex",
    "cls": "latex",
    "diff": "diff",
    "patch": "diff",
}
_TEXT_TYPES = {
    "text/html": "html",
    "image/svg+xml": "xml",
    "application/json": "json",
    "application/xml": "xml",
    "application/x-sh": "bash",
    "application/javascript": "javascript",
    "application/x-tex": "latex",
}


class PreviewKind(enum.StrEnum):
    PDF = "pdf"
    IMAGE = "image"
    TEXT = "text"
    NONE = "none"


def extension(filename: str) -> str:
    name = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name.strip(".") else ""


def preview_kind(filename: str, content_type: str, size: int = 0) -> PreviewKind:
    """How the viewer shows this attachment. Mail often says ``application/octet-stream``,
    so the extension decides when the content type says nothing useful."""
    ctype = content_type.split(";")[0].strip().lower()
    ext = extension(filename)
    if ctype == "application/pdf" or ext == "pdf":
        return PreviewKind.PDF
    if ctype in RASTER_IMAGES or (ctype in ("", "application/octet-stream") and ext in _IMAGE_EXT):
        return PreviewKind.IMAGE
    if text_language(filename, content_type) is not None:
        return PreviewKind.TEXT if size <= MAX_TEXT_PREVIEW else PreviewKind.NONE
    return PreviewKind.NONE


def text_language(filename: str, content_type: str) -> str | None:
    """Pygments lexer alias for a text or code attachment, or None if it is not text."""
    ctype = content_type.split(";")[0].strip().lower()
    ext = extension(filename)
    if ext in TEXT_LANGUAGES:
        return TEXT_LANGUAGES[ext]
    if ctype in _TEXT_TYPES:
        return _TEXT_TYPES[ctype]
    if ctype.startswith("text/"):
        return "text"
    return None


def image_type(filename: str, content_type: str) -> str:
    """The raster image type to serve an image preview as (never SVG)."""
    ctype = content_type.split(";")[0].strip().lower()
    if ctype in RASTER_IMAGES:
        return ctype
    return _IMAGE_EXT.get(extension(filename), "application/octet-stream")


_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_FORBIDDEN = re.compile(r'[<>:"/\\|?*]')
_RESERVED = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)
MAX_NAME_BYTES = 200


def safe_filename(name: str, fallback: str = "attachment") -> str:
    """A file name that is safe on Linux, Windows and macOS (T-ATT-03).

    Drops any directory part (``../../etc/passwd`` becomes ``passwd``), control characters
    (NUL, CR, LF), characters Windows forbids, leading dots and trailing dots or spaces;
    renames Windows device names (``CON.txt`` becomes ``_CON.txt``); keeps the extension when
    the name is cut to ``MAX_NAME_BYTES`` bytes of UTF-8.
    """
    value = unicodedata.normalize("NFC", name or "")
    value = _CONTROL.sub("", value)
    value = re.split(r"[/\\]", value)[-1]
    value = _FORBIDDEN.sub("_", value)
    value = value.strip().lstrip(".").rstrip(". ")
    if not value:
        return fallback
    stem, dot, ext = value.rpartition(".")
    if not dot:
        stem, ext = value, ""
    if stem.split(".")[0].strip().lower() in _RESERVED or (not stem and value.lower() in _RESERVED):
        value = "_" + value
        stem, dot, ext = value.rpartition(".")
        if not dot:
            stem, ext = value, ""
    if len(value.encode("utf-8")) > MAX_NAME_BYTES:
        suffix = f".{ext}"[:20] if dot else ""
        room = MAX_NAME_BYTES - len(suffix.encode("utf-8"))
        cut = stem.encode("utf-8")[:room].decode("utf-8", "ignore").rstrip(". ")
        value = (cut or fallback) + suffix
    return value


def path_inside(folder: str, name: str) -> PurePosixPath:
    """``folder/safe_filename(name)``; never leaves ``folder`` whatever ``name`` holds."""
    return PurePosixPath(folder) / safe_filename(name)


def content_disposition(filename: str, *, inline: bool = False) -> str:
    """A ``Content-Disposition`` value that header injection cannot break: an ASCII fallback
    name in quotes plus the full UTF-8 name in RFC 5987 form."""
    safe = safe_filename(filename)
    ascii_name = safe.encode("ascii", "ignore").decode("ascii").replace('"', "")
    ext = extension(safe)
    if not ascii_name.removesuffix(f".{ext}" if ext else "").strip(". "):
        ascii_name = f"attachment.{ext}" if ext.isascii() and ext else "attachment"
    kind = "inline" if inline else "attachment"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(safe, safe='')}"
