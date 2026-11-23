"""Per-mode fine settings without live access, account reset or eager storage writes."""

import copy
import json
import shutil
import sqlite3
import threading
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from walt_breakout.config import StrategyConfig
from walt_breakout.desktop_core import DesktopController
from walt_breakout.models import Candle
from walt_breakout.strategy import BreakoutStrategy
from walt_breakout.strategy_catalog import STRATEGY_MODES
from walt_breakout.strategy_preferences import (
    DECIMAL_LIMITS,
    INTEGER_LIMITS,
    PARAMETER_FIELDS,
    StrategyParameterConflict,
    StrategyParameterStore,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def parameters(tmp_path):
    return StrategyParameterStore(tmp_path / "settings" / "strategy-parameters.sqlite3")


def test_constructor_read_and_apply_do_not_create_missing_storage(parameters, cfg):
    assert not parameters.path.parent.exists()
    values = parameters.get("breakout", cfg.strategy)
    assert values["revision"] == 0 and not values["overridden"]
    assert values["mode"] == "breakout" and values["parameters"] == values["defaults"]
    assert set(values["parameters"]) == PARAMETER_FIELDS
    applied = parameters.apply(cfg)
    assert applied.strategy == cfg.strategy and applied.state_identity == cfg.state_identity
    assert not parameters.path.exists() and not parameters.path.parent.exists()


def test_default_values_come_from_supplied_profile_not_a_global_preset(parameters):
    defaults = replace(StrategyConfig(), lookback=33, min_atr_pct=Decimal(".0003"), ema_slow=19)
    result = parameters.get("adaptive", defaults)
    assert result["parameters"]["lookback"] == 33
    assert result["parameters"]["min_atr_pct"] == "0.0003"
    assert result["parameters"]["ema_slow"] == 19
    assert result["mode"] == "adaptive"


def test_saved_patch_persists_and_merges_against_current_mode(parameters):
    defaults = StrategyConfig()
    first = parameters.save("breakout", {"lookback": 30, "volume_multiplier": "2.0"}, defaults, 0)
    assert first["revision"] == 1 and first["overridden"]
    assert first["parameters"]["volume_multiplier"] == "2"
    second = parameters.save("breakout", {"buffer_atr": ".2"}, defaults, 1)
    assert second["revision"] == 2 and second["parameters"]["lookback"] == 30
    assert second["parameters"]["volume_multiplier"] == "2"
    restored = StrategyParameterStore(parameters.path).get("breakout", defaults)
    assert restored == second
    assert restored["defaults"]["lookback"] == 20
    assert all(type(restored["parameters"][field]) is int for field in INTEGER_LIMITS)
    assert all(isinstance(restored["parameters"][field], str) for field in DECIMAL_LIMITS)
    json.dumps(restored, allow_nan=False)


def test_modes_have_independent_overrides_and_all_catalog_modes_are_selectable(parameters):
    defaults = StrategyConfig()
    parameters.save("breakout", {"lookback": 30}, defaults, 0)
    parameters.save("trend_pullback", {"lookback": 40}, defaults, 0)
    assert parameters.get("breakout", defaults)["parameters"]["lookback"] == 30
    assert parameters.get("trend_pullback", defaults)["parameters"]["lookback"] == 40
    for mode in STRATEGY_MODES:
        saved = parameters.get(mode, defaults)
        assert saved["mode"] == mode
        if mode not in {"breakout", "trend_pullback"}:
            assert saved["revision"] == 0 and saved["parameters"]["lookback"] == 20


def test_reset_retains_tombstone_revision_and_uses_current_profile_defaults(parameters):
    defaults = StrategyConfig()
    parameters.save("adaptive", {"lookback": 30}, defaults, 0)
    reset = parameters.reset("adaptive", defaults, 1)
    assert reset["revision"] == 2 and not reset["overridden"]
    assert reset["parameters"]["lookback"] == 20
    changed_defaults = replace(defaults, lookback=35)
    reopened = StrategyParameterStore(parameters.path).get("adaptive", changed_defaults)
    assert reopened["revision"] == 2 and reopened["parameters"]["lookback"] == 35
    with pytest.raises(StrategyParameterConflict):
        parameters.save("adaptive", {"lookback": 45}, defaults, 1)
    next_save = parameters.save("adaptive", {"lookback": 45}, changed_defaults, 2)
    assert next_save["revision"] == 3 and next_save["parameters"]["lookback"] == 45


def test_reset_absent_mode_invalidates_prior_zero_revision_form(parameters):
    defaults = StrategyConfig()
    reset = parameters.reset("breakout", defaults, 0)
    assert reset["revision"] == 1 and not reset["overridden"]
    with pytest.raises(StrategyParameterConflict):
        parameters.save("breakout", {"lookback": 30}, defaults, 0)


def test_none_revision_is_allowed_for_creation_but_not_existing_parameters(parameters):
    defaults = StrategyConfig()
    parameters.save("breakout", {"lookback": 30}, defaults, None)
    with pytest.raises(StrategyParameterConflict):
        parameters.save("breakout", {"lookback": 40}, defaults, None)
    assert parameters.get("breakout", defaults)["parameters"]["lookback"] == 30


def test_cross_instance_same_revision_has_one_winner_and_preserves_winner(parameters):
    defaults = StrategyConfig()
    parameters.save("breakout", {"lookback": 30}, defaults, 0)
    peer = StrategyParameterStore(parameters.path)
    barrier = threading.Barrier(2)
    results = []

    def update(store, lookback):
        barrier.wait(timeout=2)
        try:
            result = store.save("breakout", {"lookback": lookback}, defaults, 1)
            results.append(("saved", result["parameters"]["lookback"]))
        except StrategyParameterConflict:
            results.append(("conflict", lookback))

    threads = [
        threading.Thread(target=update, args=(parameters, 40)),
        threading.Thread(target=update, args=(peer, 50)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=4)
        assert not thread.is_alive()
    assert sorted(status for status, _ in results) == ["conflict", "saved"]
    current = parameters.get("breakout", defaults)
    assert current["revision"] == 2
    assert current["parameters"]["lookback"] == next(
        value for status, value in results if status == "saved"
    )


def test_apply_keeps_risk_positions_paths_and_existing_ledger_identity(parameters, cfg):
    original = copy.deepcopy(cfg)
    parameters.save("breakout", {"lookback": 35, "stop_atr": "2.2"}, cfg.strategy, 0)
    applied = parameters.apply(cfg)
    assert applied.strategy.lookback == 35 and applied.strategy.stop_atr == Decimal("2.2")
    assert applied.state_identity == original.state_identity
    assert applied.state_path == original.state_path and applied.risk == original.risk
    assert cfg == original
    already_anchored = replace(cfg, ledger_identity="existing-account-anchor")
    assert parameters.apply(already_anchored).ledger_identity == "existing-account-anchor"


def test_long_period_parameters_expand_the_actual_candle_buffer_without_resetting_risk(
    parameters, cfg
):
    original = replace(cfg, feed=replace(cfg.feed, history_bars=60, recovery_max_bars=60))
    parameters.save(
        "breakout",
        {"lookback": 100, "atr_period": 100, "ema_fast": 50, "ema_slow": 100},
        original.strategy,
        0,
    )
    applied = parameters.apply(original)
    strategy = BreakoutStrategy(applied.strategy, applied.feed.history_bars)
    for index in range(150):
        strategy.add(
            Candle(
                "BTC",
                "1m",
                index * 60_000,
                (index + 1) * 60_000,
                Decimal("100"),
                Decimal("102"),
                Decimal("99"),
                Decimal("101"),
                Decimal("10"),
            ),
            evaluate=False,
        )
    retained = strategy.history[("BTC", "1m")]
    assert len(retained) >= 103
    assert applied.feed.recovery_max_bars >= len(retained)
    assert retained[-1].end_ms == 150 * 60_000
    assert applied.risk == original.risk and applied.state_identity == original.state_identity
    assert applied.state_path == original.state_path and original.feed.history_bars == 60


def test_short_period_overrides_do_not_discard_a_larger_existing_history(parameters, cfg):
    original = replace(cfg, feed=replace(cfg.feed, history_bars=400))
    parameters.save("breakout", {"lookback": 5, "atr_period": 2}, original.strategy, 0)
    applied = parameters.apply(original)
    assert applied.feed == original.feed


def test_supplied_defaults_can_change_without_replacing_saved_parameters(parameters):
    first = parameters.save("breakout", {"lookback": 30}, StrategyConfig(), 0)
    other = replace(StrategyConfig(), atr_period=20)
    read = parameters.get("breakout", other)
    assert read["defaults"]["atr_period"] == 20
    assert read["parameters"]["atr_period"] == first["parameters"]["atr_period"] == 14


@pytest.mark.parametrize(
    "values",
    [
        {"lookback": True},
        {"lookback": 4},
        {"lookback": 101},
        {"atr_period": 1},
        {"ema_fast": 1},
        {"ema_slow": 101},
        {"ema_fast": 20, "ema_slow": 20},
        {"min_atr_pct": ".05", "max_atr_pct": ".01"},
        {"min_atr_pct": ".00001"},
        {"max_atr_pct": ".6"},
        {"volume_multiplier": "NaN"},
        {"volume_multiplier": float("inf")},
        {"stop_atr": False},
        {"reward_risk": "9"},
        {"buffer_atr": "-1"},
        {"min_body_fraction": "1.1"},
        {"buffer_atr": "1e-1000000000"},
        {"api_key": "must-not-persist"},
        {"per_trade_pct": ".5"},
        {"endpoint": "https://example.test"},
    ],
)
def test_invalid_parameter_save_does_not_create_file_or_directory(parameters, values):
    with pytest.raises(ValueError):
        parameters.save("breakout", values, StrategyConfig(), 0)
    assert not parameters.path.exists() and not parameters.path.parent.exists()


def test_patch_cross_validation_uses_current_override_not_only_base_defaults(parameters):
    defaults = StrategyConfig()
    parameters.save("breakout", {"ema_slow": 40}, defaults, 0)
    updated = parameters.save("breakout", {"ema_fast": 20}, defaults, 1)
    assert updated["parameters"]["ema_fast"] == 20 and updated["parameters"]["ema_slow"] == 40
    with pytest.raises(ValueError):
        parameters.save("breakout", {"ema_slow": 15}, defaults, 2)
    assert parameters.get("breakout", defaults) == updated


@pytest.mark.parametrize("mode", [None, [], "unknown", "../guarded"])
def test_unknown_modes_are_rejected_without_io(parameters, mode):
    with pytest.raises(ValueError):
        parameters.get(mode, StrategyConfig())
    assert not parameters.path.exists()


@pytest.mark.parametrize("revision", [True, -1, "0", 1.5])
def test_invalid_revision_never_changes_saved_parameters(parameters, revision):
    with pytest.raises(ValueError):
        parameters.save("breakout", {"lookback": 30}, StrategyConfig(), revision)
    assert not parameters.path.exists()


def test_other_database_schema_is_refused_before_any_ddl_or_bytes_change(tmp_path):
    target = tmp_path / "guarded.sqlite3"
    with sqlite3.connect(target) as connection:
        connection.execute("CREATE TABLE state(id INTEGER PRIMARY KEY,payload TEXT)")
        connection.execute("INSERT INTO state VALUES (1,'protected-account')")
    before = target.read_bytes()
    with pytest.raises(ValueError, match="ledger"):
        StrategyParameterStore(target)
    assert target.read_bytes() == before


def test_schema_replaced_after_construction_is_still_refused(parameters):
    parameters.path.parent.mkdir(parents=True)
    with sqlite3.connect(parameters.path) as connection:
        connection.execute("CREATE TABLE actions(id INTEGER PRIMARY KEY,token TEXT)")
    before = parameters.path.read_bytes()
    with pytest.raises(ValueError, match="ledger"):
        parameters.save("breakout", {"lookback": 30}, StrategyConfig(), 0)
    assert parameters.path.read_bytes() == before


def test_corrupt_saved_payload_fails_closed_and_never_echoes_secret(parameters):
    parameters.save("breakout", {"lookback": 30}, StrategyConfig(), 0)
    with sqlite3.connect(parameters.path) as connection:
        connection.execute(
            "UPDATE strategy_parameters SET parameters_json=?",
            ('{"access_token":"secret-should-not-be-exposed"}',),
        )
    before = parameters.path.read_bytes()
    with pytest.raises(ValueError) as caught:
        parameters.get("breakout", StrategyConfig())
    assert "secret-should-not-be-exposed" not in str(caught.value)
    assert parameters.path.read_bytes() == before


def test_unknown_schema_version_does_not_migrate_or_reset_storage(parameters):
    parameters.save("breakout", {"lookback": 30}, StrategyConfig(), 0)
    with sqlite3.connect(parameters.path) as connection:
        connection.execute("UPDATE strategy_parameter_meta SET version=99")
    before = parameters.path.read_bytes()
    with pytest.raises(ValueError):
        parameters.reset("breakout", StrategyConfig(), 1)
    assert parameters.path.read_bytes() == before


def test_reads_return_copies_and_numeric_strings_are_canonical(parameters):
    first = parameters.save(
        "breakout", {"lookback": "030", "buffer_atr": "0.2000"}, StrategyConfig(), 0
    )
    assert first["parameters"]["lookback"] == 30 and first["parameters"]["buffer_atr"] == "0.2"
    first["parameters"]["lookback"] = 90
    first["defaults"]["lookback"] = 99
    assert parameters.get("breakout", StrategyConfig())["parameters"]["lookback"] == 30


def test_desktop_applies_parameter_store_after_selected_mode_without_reset(tmp_path):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    controller = DesktopController(tmp_path)
    path = controller.data_dir / "strategy-parameters.sqlite3"
    identities = {
        profile: controller._config(profile).state_identity
        for profile in ("guarded", "isolated", "catalog", "pro")
    }
    assert controller.strategy_preferences.path == path
    assert not path.exists()
    controller.trading_preferences.save_policy({"strategy_mode": "trend_pullback"})
    defaults = controller._config("guarded").strategy
    controller.strategy_preferences.save("trend_pullback", {"lookback": 38}, defaults, 0)
    for profile, identity in identities.items():
        current = controller._config(profile)
        assert current.strategy.mode == "trend_pullback" and current.strategy.lookback == 38
        assert current.state_identity == identity
        assert current.risk.per_trade_pct == Decimal(".005")
        base = controller._config(profile, apply_strategy_parameters=False)
        assert base.strategy.lookback == 20 and base.state_identity == identity
