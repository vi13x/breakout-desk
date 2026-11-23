"""Optional system tray icon for the desktop terminal.

If pystray/Pillow are unavailable the icon silently degrades to a no-op; the
application keeps working with its normal window.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

log = logging.getLogger(__name__)


class TrayIcon:
    def __init__(self, on_show, on_quit, icon_path: Path | None = None):
        self._on_show = on_show
        self._on_quit = on_quit
        self._icon_path = icon_path
        self._icon = None
        self._thread: threading.Thread | None = None

    @staticmethod
    def available() -> bool:
        try:
            import PIL  # noqa: F401
            import pystray  # noqa: F401
        except ImportError:
            return False
        return True

    def start(self) -> bool:
        if not self.available():
            return False
        import pystray
        from PIL import Image, ImageDraw

        if self._icon_path and self._icon_path.is_file():
            image = Image.open(self._icon_path)
        else:
            image = Image.new("RGBA", (64, 64), "#112936")
            draw = ImageDraw.Draw(image)
            draw.rectangle((14, 14, 50, 50), fill="#25b58f")
            draw.rectangle((24, 30, 40, 36), fill="#112936")
        self._icon = pystray.Icon(
            "BreakoutDesk",
            image,
            "Breakout Desk",
            menu=pystray.Menu(
                pystray.MenuItem("Открыть терминал", lambda *_: self._on_show(), default=True),
                pystray.MenuItem("Выход", lambda *_: self._on_quit()),
            ),
        )
        self._thread = threading.Thread(target=self._icon.run, daemon=True, name="breakout-tray")
        self._thread.start()
        return True

    def stop(self) -> None:
        icon, self._icon = self._icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                log.debug("tray stop failed", exc_info=True)


class NullTray:
    """Used in tests and environments without desktop support."""

    def start(self) -> bool:
        return False

    def stop(self) -> None:
        return None


def icon_path() -> Path | None:
    try:
        from .app_paths import resource_path

        return resource_path("assets/breakout.ico")
    except (OSError, ValueError, RuntimeError):
        return None
