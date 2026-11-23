"""Windows startup shortcut that launches Breakout Desk minimized to the tray.

Nothing is written unless the owner explicitly enables it, and disabling simply
removes the shortcut. No registry edits and no administrator rights are needed.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

SHORTCUT = "BreakoutDesk.cmd"
FLAG = "--start-minimized"


def startup_directory() -> Path | None:
    if os.name != "nt":
        return None
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    directory = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    return directory if directory.is_dir() else None


def supported() -> bool:
    return startup_directory() is not None


def status() -> bool:
    directory = startup_directory()
    return bool(directory and (directory / SHORTCUT).is_file())


def _launch_line() -> str | None:
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable).resolve()
        return f'start "" /D "{executable.parent}" "{executable}" {FLAG}'
    launcher = Path(sys.argv[0]).resolve()
    if launcher.name.lower().endswith(".pyw") and launcher.is_file():
        python = Path(sys.executable).with_name("pythonw.exe")
        executable = python if python.is_file() else Path(sys.executable)
        return f'start "" /D "{launcher.parent}" "{executable}" "{launcher}" {FLAG}'
    return None


def enable() -> bool:
    directory = startup_directory()
    line = _launch_line()
    if directory is None or line is None:
        return False
    target = directory / SHORTCUT
    temporary = target.with_suffix(".tmp")
    temporary.write_text("@echo off\r\n" + line + "\r\n", encoding="ascii")
    temporary.replace(target)
    return True


def disable() -> bool:
    directory = startup_directory()
    if directory is None:
        return False
    (directory / SHORTCUT).unlink(missing_ok=True)
    return True
