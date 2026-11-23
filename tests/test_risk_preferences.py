"""Validated non-secret risk policy patches and ledger-preserving application."""

import json
import shutil
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from walt_breakout.config import load_config
from walt_breakout.desktop_core import DesktopController
from walt_breakout.models import Account, dec
from walt_breakout.store import Store, read_events
from walt_breakout.trading_settings import (
    DECIMAL_LIMITS,
    INTEGER_LIMITS,
    STRATEGY_MODES,
    PolicyError,
    TradingSettingsStore,
    default_policy,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def policy(tmp_path):
    return TradingSettingsStore(tmp_path / "policy.json")


def test_default_policy_keeps_operational_limits_and_uses_low_adaptive_risk(policy):
    original = load_config(ROOT / "config/paper.toml")
    values = policy.get()
    assert all(values[key] == value for key, value in default_policy().items())
    assert values["strategy_mode"] == "auto_adaptive"
    assert values["analysis_interval_seconds"] == 1
    assert values["max_positions"] == 1
    for key in DECIMAL_LIMITS:
        if key == "max_notional_pct":
            assert Decimal(values["risk"][key]) == Decimal("0.25")
        else:
            assert Decimal(values["risk"][key]) == getattr(original.risk, key)
    for key in INTEGER_LIMITS:
        assert values["risk"][key] == getattr(original.risk, key)


def test_partial_updates_roundtrip_and_legacy_position_save_preserves_policy(policy):
    updated = policy.save_policy(
        {
            "strategy_mode": "adaptive",
            "risk": {
                "per_trade_pct": "0.0075",
                "manual_per_trade_pct": "0.015",
                "total_risk_pct": "0.02",
                "capital_limit": "12",
                "cooldown_seconds": "15",
            },
        }
    )
    assert updated["risk"]["per_trade_pct"] == "0.0075"
    assert updated["risk"]["manual_per_trade_pct"] == "0.015"
    assert updated["risk"]["cooldown_seconds"] == 15
    assert updated["risk"]["capital_limit"] == "12"
    assert updated["risk"]["daily_loss_pct"] == "0.02"
    assert policy.save("4")["strategy_mode"] == "adaptive"
    restored = TradingSettingsStore(policy.path).get()
    assert restored["max_positions"] == restored["risk"]["max_positions"] == 4
    assert restored["risk"] == {**updated["risk"], "max_positions": 4}
    saved = json.loads(policy.path.read_text())
    assert saved["version"] == 3
    assert saved["strategy_mode"] == "adaptive"
    assert saved["profiles"]["low"]["per_trade_pct"] == "0.0075"
    assert not list(policy.path.parent.glob("*.tmp"))


@pytest.mark.parametrize("mode", STRATEGY_MODES)
def test_all_supported_strategy_choices_persist(policy, mode):
    assert policy.save_policy({"strategy_mode": mode})["strategy_mode"] == mode
    assert TradingSettingsStore(policy.path).get()["strategy_mode"] == mode


@pytest.mark.parametrize("value", [True, False, "NaN", "Infinity", "-Infinity", None, [], {}, ""])
def test_nonfinite_bool_or_non_numeric_risk_cannot_overwrite_saved_policy(policy, value):
    policy.save_policy({"strategy_mode": "adaptive", "max_positions": 3})
    before = policy.path.read_bytes()
    with pytest.raises(ValueError):
        policy.save_policy({"strategy_mode": "range_reversal", "risk": {"per_trade_pct": value}})
    assert policy.path.read_bytes() == before
    assert policy.get()["strategy_mode"] == "adaptive"


@pytest.mark.parametrize("name", DECIMAL_LIMITS)
def test_each_decimal_bound_is_enforced_before_write(policy, name):
    lower, upper, _ = DECIMAL_LIMITS[name]
    policy.save(2)
    before = policy.path.read_bytes()
    for value in (Decimal(lower) - Decimal("0.00001"), Decimal(upper) + Decimal("0.00001")):
        with pytest.raises(ValueError):
            policy.save_policy({"risk": {name: value}})
        assert policy.path.read_bytes() == before


@pytest.mark.parametrize("name", INTEGER_LIMITS)
def test_integer_bounds_and_types_are_strict(policy, name):
    lower, upper, _ = INTEGER_LIMITS[name]
    policy.save(2)
    before = policy.path.read_bytes()
    for value in (lower - 1, upper + 1, True, float(lower), "1.5", None):
        with pytest.raises(ValueError):
            policy.save_policy({"risk": {name: value}})
        assert policy.path.read_bytes() == before


@pytest.mark.parametrize(
    "patch",
    [
        {"risk": {"per_trade_pct": "0.02", "total_risk_pct": "0.01"}},
        {"risk": {"manual_per_trade_pct": "0.02", "total_risk_pct": "0.01"}},
        {"risk": {"daily_loss_pct": "0.10", "max_drawdown_pct": "0.05"}},
        {"risk": {"reserve_quote": "5", "capital_limit": "5"}},
        {"max_positions": 2, "risk": {"max_positions": 3}},
        {"risk": {"leverage": 2}},
        {"risk": {"mystery": "0.1"}},
        {"risk": []},
        {"strategy_mode": "magic_profit"},
        {"strategy_mode": True},
        {"unknown": 2},
        {"analysis_interval_seconds": 0},
        {"analysis_interval_seconds": True},
    ],
)
def test_cross_field_unknown_and_cadence_changes_are_atomic(policy, patch):
    policy.save(3)
    before = policy.path.read_bytes()
    with pytest.raises(ValueError):
        policy.save_policy(patch)
    assert policy.path.read_bytes() == before
    assert policy.get()["max_positions"] == 3


def test_legacy_position_only_document_is_read_without_secret_or_account_state(policy):
    policy.path.write_text('{"version": 1, "max_positions": 7}')
    values = policy.get()
    assert values["max_positions"] == values["risk"]["max_positions"] == 7
    assert values["strategy_mode"] == "breakout"
    assert values["risk"]["per_trade_pct"] == "0.005"
    assert json.loads(policy.path.read_text())["version"] == 1  # Read is side-effect free.


@pytest.mark.parametrize("corruption", ["incomplete", "invalid_field", "unknown_field", "bad_json"])
def test_corrupt_policy_blocks_trading_until_explicit_recovery(policy, corruption):
    policy.save_policy({"strategy_mode": "adaptive", "max_positions": 8})
    raw = json.loads(policy.path.read_text())
    if corruption == "incomplete":
        raw["profiles"]["low"].pop("daily_loss_pct")
    elif corruption == "invalid_field":
        raw["profiles"]["low"]["per_trade_pct"] = "NaN"
    elif corruption == "unknown_field":
        raw["profiles"]["low"]["allow_unlimited"] = True
    policy.path.write_text("{" if corruption == "bad_json" else json.dumps(raw))
    before = policy.path.read_bytes()
    with pytest.raises(PolicyError):
        policy.get()
    assert policy.path.read_bytes() == before


def test_apply_updates_only_exposed_limits_and_keeps_anchor_identity(policy):
    original = load_config(ROOT / "config/paper.toml")
    policy.save_policy(
        {
            "strategy_mode": "trend_pullback",
            "max_positions": 3,
            "risk": {
                "per_trade_pct": "0.0075",
                "total_risk_pct": "0.015",
                "capital_limit": "15",
                "reserve_quote": "1",
            },
        }
    )
    configured = policy.apply(original)
    assert configured.risk.per_trade_pct == dec("0.0075")
    assert configured.risk.total_risk_pct == dec("0.015")
    assert configured.risk.capital_limit == dec("15")
    assert configured.risk.max_positions == 3
    assert configured.strategy.mode == "trend_pullback"
    assert configured.risk.leverage == 1
    assert configured.risk.fee_rate == original.risk.fee_rate
    assert configured.risk.slippage_bps == original.risk.slippage_bps
    assert configured.state_identity == original.state_identity
    assert policy.apply(configured).state_identity == original.state_identity
    independently_changed = replace(
        original, risk=replace(original.risk, per_trade_pct=dec("0.0075"))
    )
    assert independently_changed.state_identity != original.state_identity


def test_desktop_policy_change_reopens_same_paper_account_without_resetting_cash_or_history(
    tmp_path,
):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    (tmp_path / "data" / "desktop").mkdir(parents=True)
    controller = DesktopController(tmp_path)
    initial = controller._config("pro")
    account = Account(dec("4.25"), dec("5"), dec("5"))
    store = Store(initial.state_path, initial.state_identity, account)
    store.commit(account, 1_767_225_600_000, [{"type": "existing_history"}])
    store.close()
    controller.trading_preferences.save_policy(
        {
            "strategy_mode": "adaptive",
            "max_positions": 5,
            "risk": {"per_trade_pct": "0.006", "total_risk_pct": "0.015"},
        }
    )
    modified = controller._config("pro")
    assert modified.state_identity == initial.state_identity
    assert modified.strategy.mode == "adaptive"
    assert modified.risk.max_positions == 5
    assert modified.risk.per_trade_pct == dec("0.006")
    store = Store(
        modified.state_path, modified.state_identity, Account(dec("99"), dec("99"), dec("99"))
    )
    try:
        assert store.load().cash == dec("4.25")
        assert len(read_events(modified.state_path)) == 1
    finally:
        store.close()
