"""Linux library clashes that stop Qt WebEngine from loading, and how to get around them.

Seen in the wild: ``libgssapi_krb5.so.2: undefined symbol: k5_buf_cstring, version
krb5support_0_MIT``. Qt loads the system Kerberos library, but an older ``libkrb5support`` from
another environment (Anaconda/Miniconda/Mamba, a snap, or a Python built against those) is found
first, through ``LD_LIBRARY_PATH`` or the Python interpreter's own library path.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

FOREIGN_MARKERS = ("conda", "mamba", "miniforge", "mambaforge", "/snap/")
REEXEC_FLAG = "MAILHUB_LIBPATH_CLEANED"

FIX_COMMANDS = (
    "    conda deactivate            # if a conda environment is active (repeat until none)\n"
    "    cd mailhub\n"
    "    rm -rf .venv\n"
    "    UV_PYTHON_PREFERENCE=only-managed uv sync\n"
    "    uv run mailhub --window"
)


def _foreign(path: str) -> bool:
    low = path.lower()
    return any(m in low for m in FOREIGN_MARKERS)


def cleaned_library_path(env: Mapping[str, str]) -> str | None:
    """``LD_LIBRARY_PATH`` without conda/snap folders, or None when nothing needs removing."""
    value = env.get("LD_LIBRARY_PATH", "")
    parts = [p for p in value.split(":") if p]
    keep = [p for p in parts if not _foreign(p)]
    if len(keep) == len(parts):
        return None
    return ":".join(keep)  # LD_LIBRARY_PATH is colon-separated on every OS


def python_is_foreign(base_prefix: str | None = None) -> bool:
    """True when this Python comes from conda/mamba/snap (it brings its own old libraries)."""
    prefix = base_prefix if base_prefix is not None else sys.base_prefix
    return _foreign(prefix) or os.path.isdir(os.path.join(prefix, "conda-meta"))


def reexec_without_foreign_libs() -> None:
    """On Linux, restart this process once without conda/snap entries in ``LD_LIBRARY_PATH``.

    The dynamic loader reads ``LD_LIBRARY_PATH`` only at start-up, so the process is replaced
    (same interpreter, same arguments). Does nothing elsewhere or when already done."""
    if not sys.platform.startswith("linux") or os.environ.get(REEXEC_FLAG) == "1":
        return
    cleaned = cleaned_library_path(os.environ)
    if cleaned is None:
        return
    env = dict(os.environ)
    env[REEXEC_FLAG] = "1"
    if cleaned:
        env["LD_LIBRARY_PATH"] = cleaned
    else:
        env.pop("LD_LIBRARY_PATH", None)
    argv = list(getattr(sys, "orig_argv", [])) or [sys.executable, *sys.argv]
    os.execve(sys.executable, argv, env)  # noqa: S606 - same interpreter, same arguments


def explain_import_error(exc: BaseException, base_prefix: str | None = None) -> str | None:
    """A plain explanation and fix for a library clash, or None for other import errors."""
    text = str(exc)
    if "undefined symbol" not in text and "version `" not in text:
        return None
    lines = [
        "The desktop window could not start because two versions of a system library clash:",
        f"    {text}",
        "",
    ]
    if python_is_foreign(base_prefix):
        lines += [
            "mailhub is running on a Python from Anaconda/conda (or a snap), which brings its own",
            "older libraries. Give mailhub its own Python instead:",
        ]
    else:
        lines += [
            "A library from another environment (often Anaconda/conda) is being loaded instead of",
            "the system one. Run mailhub from a clean terminal with its own Python:",
        ]
    lines += ["", FIX_COMMANDS, "", "Browser mode (`uv run mailhub`) is not affected."]
    return "\n".join(lines)
