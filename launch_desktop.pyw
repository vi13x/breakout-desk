"""Source checkout launcher; application state belongs to the current user."""

import os
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
os.chdir(ROOT)

try:
    from walt_breakout.terminal import main

    main()
except Exception as exc:
    diagnostic = (
        Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
        / "BreakoutDesk"
        / "diagnostics"
        / "startup-error.log"
    )
    diagnostic.parent.mkdir(parents=True, exist_ok=True)
    diagnostic.write_text(
        type(exc).__name__ + "\n" + "".join(traceback.format_tb(exc.__traceback__)),
        encoding="utf-8",
    )
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    messagebox.showerror(
        "Breakout Desk",
        "Не удалось открыть приложение. Проверьте установку Python и зависимости проекта.",
    )
    root.destroy()
