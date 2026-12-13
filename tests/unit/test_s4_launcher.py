"""``mailhub --install-launcher``: the Linux app menu entry (T-UI-32)."""

from __future__ import annotations

from pathlib import Path

from mailhub.desktop.launcher import desktop_entry, install


def test_t_ui_32_install_launcher_writes_entry_and_icon(tmp_path: Path) -> None:
    done = install(tmp_path, python="/home/me/my apps/mailhub/.venv/bin/python")
    assert done.entry == tmp_path / "applications" / "mailhub.desktop"
    assert done.icon == tmp_path / "icons" / "hicolor" / "scalable" / "apps" / "mailhub.svg"
    assert done.icon.read_text().startswith("<svg")
    text = done.entry.read_text()
    assert "Name=MailHub\n" in text and f"Icon={done.icon}\n" in text
    assert "Exec='/home/me/my apps/mailhub/.venv/bin/python' -m mailhub --window\n" in text
    assert "StartupWMClass=mailhub\n" in text
    # Running it again updates the entry.
    again = install(tmp_path, python="/usr/bin/python3")
    assert "Exec=/usr/bin/python3 -m mailhub --window" in again.entry.read_text()


def test_t_ui_32_entry_fields_are_single_lines() -> None:
    text = desktop_entry("/p/python", Path("/i/mailhub.svg"))
    assert text.startswith("[Desktop Entry]\n")
    assert all("=" in line for line in text.splitlines()[1:])
