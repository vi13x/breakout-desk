import os

import pytest

from walt_breakout import autostart


@pytest.fixture
def startup(tmp_path, monkeypatch):
    directory = tmp_path / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    directory.mkdir(parents=True)
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(autostart.sys, "frozen", True, raising=False)
    monkeypatch.setattr(autostart.sys, "executable", str(tmp_path / "BreakoutDesk.exe"))
    return directory


def test_startup_shortcut_starts_minimized(startup):
    assert autostart.supported() is True
    assert autostart.status() is False
    assert autostart.enable() is True
    body = (startup / autostart.SHORTCUT).read_text(encoding="ascii")
    assert autostart.FLAG in body
    assert "BreakoutDesk.exe" in body
    assert autostart.status() is True


def test_disable_removes_only_our_shortcut(startup):
    (startup / autostart.SHORTCUT).write_text("old", encoding="ascii")
    (startup / "Other.cmd").write_text("keep", encoding="ascii")
    assert autostart.disable() is True
    assert autostart.status() is False
    assert (startup / "Other.cmd").read_text(encoding="ascii") == "keep"
