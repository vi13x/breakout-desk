"""Table helpers must escape untrusted cells unless markup is explicitly trusted."""

from __future__ import annotations

from pathlib import Path

UI = Path(__file__).resolve().parents[1] / "src" / "walt_breakout" / "ui"


def test_table_helpers_escape_cells_by_default():
    for name in ("workbench.js", "decision_league.js"):
        source = (UI / name).read_text(encoding="utf-8")
        assert "const renderCell =" in source, name
        assert "const html = value =>" in source, name
        table = source.split("function table(", 1)[1].split("\n  }", 1)[0]
        assert "renderCell(cell)" in table, name
        assert "'<td>' + cell +" not in table, name
