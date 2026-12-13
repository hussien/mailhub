"""Desktop window start-up on Linux: library clashes (Kerberos via conda) are handled."""

from __future__ import annotations

from pathlib import Path

import pytest

from mailhub.desktop import libcheck
from mailhub.desktop.libcheck import (
    cleaned_library_path,
    explain_import_error,
    python_is_foreign,
)

KRB = ImportError(
    "/usr/lib/x86_64-linux-gnu/libgssapi_krb5.so.2: undefined symbol: k5_buf_cstring, "
    "version krb5support_0_MIT"
)


def test_conda_and_snap_entries_removed_from_library_path() -> None:
    env = {
        "LD_LIBRARY_PATH": (
            "/home/h/anaconda3/lib:/opt/cuda/lib64:/snap/core22/x/lib:/home/h/miniforge3/lib"
        )
    }
    assert cleaned_library_path(env) == "/opt/cuda/lib64"
    assert cleaned_library_path({"LD_LIBRARY_PATH": "/home/h/miniconda3/lib"}) == ""
    assert cleaned_library_path({"LD_LIBRARY_PATH": "/opt/cuda/lib64"}) is None
    assert cleaned_library_path({}) is None


def test_foreign_python_detected(tmp_path: Path) -> None:
    assert python_is_foreign("/home/h/anaconda3")
    (tmp_path / "conda-meta").mkdir()
    assert python_is_foreign(str(tmp_path))
    assert not python_is_foreign("/home/h/.local/share/uv/python/cpython-3.12.8-linux-x86_64-gnu")


def test_kerberos_clash_explained_with_exact_fix() -> None:
    msg = explain_import_error(KRB, base_prefix="/home/h/anaconda3")
    assert msg is not None
    assert "k5_buf_cstring" in msg and "Anaconda" in msg
    assert "UV_PYTHON_PREFERENCE=only-managed uv sync" in msg and "rm -rf .venv" in msg
    other = explain_import_error(KRB, base_prefix="/usr")
    assert other is not None and "clean terminal" in other
    assert explain_import_error(ModuleNotFoundError("No module named 'PySide6'")) is None


def test_reexec_once_without_conda_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, list[str], dict[str, str]]] = []
    monkeypatch.setattr(libcheck.sys, "platform", "linux")
    monkeypatch.setattr(
        libcheck.os, "execve", lambda exe, argv, env: calls.append((exe, argv, env))
    )
    monkeypatch.setenv("LD_LIBRARY_PATH", "/home/h/anaconda3/lib:/opt/x/lib")
    monkeypatch.delenv(libcheck.REEXEC_FLAG, raising=False)
    libcheck.reexec_without_foreign_libs()
    assert len(calls) == 1
    _, argv, env = calls[0]
    assert env["LD_LIBRARY_PATH"] == "/opt/x/lib" and env[libcheck.REEXEC_FLAG] == "1"
    assert argv  # same arguments
    monkeypatch.setenv(libcheck.REEXEC_FLAG, "1")  # second start: never loops
    libcheck.reexec_without_foreign_libs()
    monkeypatch.delenv(libcheck.REEXEC_FLAG)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/x/lib")  # nothing to remove
    libcheck.reexec_without_foreign_libs()
    assert len(calls) == 1


def test_run_window_prints_fix_on_clash(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import builtins

    from mailhub.config import Settings
    from mailhub.desktop import app

    real_import = builtins.__import__

    def fake_import(name: str, *a: object, **k: object) -> object:
        if name.startswith("PySide6"):
            raise KRB
        return real_import(name, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(app, "reexec_without_foreign_libs", lambda: None)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert app.run_window(Settings(port=1)) == 3
    assert "UV_PYTHON_PREFERENCE=only-managed" in capsys.readouterr().err
