"""The packaged config mirror must not drift from the canonical ``config/`` tree."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "sync_resources.py"


def _module():
    spec = importlib.util.spec_from_file_location("sync_resources", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_packaged_config_matches_canonical_config():
    assert SCRIPT.is_file(), "scripts/sync_resources.py is missing"
    problems = _module().differences()
    assert not problems, (
        "config/ and src/walt_breakout/resources/config/ diverged: "
        + "; ".join(problems)
        + ". Run `python scripts/sync_resources.py`."
    )
