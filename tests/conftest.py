from dataclasses import replace
from pathlib import Path

import pytest

from walt_breakout.config import load_config
from walt_breakout.models import Account, Quote, Signal, dec

ROOT = Path(__file__).resolve().parents[1]
AT = 1_767_225_600_000


@pytest.fixture
def cfg(tmp_path):
    base = load_config(ROOT / "config/paper-isolated.toml")
    return replace(
        base,
        state_path=tmp_path / "test.sqlite3",
        log_dir=tmp_path / "logs",
        kill_file=tmp_path / "STOP",
    )


@pytest.fixture
def account():
    return Account(dec("5"), dec("5"), dec("5"))


@pytest.fixture
def quote():
    return Quote("SOL", AT, dec("99.995"), dec("100.005"))


@pytest.fixture
def signal():
    return Signal("SOL", "long", "1m", AT, dec("100"), dec("98"), dec("105"), dec("99"), dec("1.3"))
