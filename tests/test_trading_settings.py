import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from walt_breakout.desktop_core import DesktopController
from walt_breakout.models import Account, dec
from walt_breakout.store import Store
from walt_breakout.terminal import TerminalApi
from walt_breakout.trading_settings import PolicyError, TradingSettingsStore, default_policy

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("value", [True, False, 0, 11, -1, 1.5, "2.5", "abc", None, ""])
def test_invalid_position_count_does_not_overwrite_saved_policy(tmp_path, value):
    store = TradingSettingsStore(tmp_path / "preferences.json")
    store.save(3)
    with pytest.raises(ValueError):
        store.save(value)
    expected = default_policy()
    expected["max_positions"] = expected["risk"]["max_positions"] = 3
    assert all(store.get()[key] == value for key, value in expected.items())


def test_preferences_persist_with_fixed_second_cadence_and_no_automatic_trading(tmp_path):
    store = TradingSettingsStore(tmp_path / "preferences.json")
    assert all(store.get()[key] == value for key, value in default_policy().items())
    assert store.save("10")["max_positions"] == 10
    assert TradingSettingsStore(store.path).get()["max_positions"] == 10
    stored = json.loads(store.path.read_text())
    assert stored["version"] == 3 and stored["profile_id"] == "low"
    assert stored["profiles"]["low"]["max_positions"] == 10
    store.path.write_text('{"max_positions": 11, "analysis_interval_seconds": 0}')
    with pytest.raises(PolicyError):
        store.get()


@pytest.fixture
def api(tmp_path):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    (tmp_path / "data" / "desktop").mkdir(parents=True)
    controller = DesktopController(tmp_path)
    market = SimpleNamespace(snapshot=lambda: {}, stop=lambda: None)
    api = TerminalApi(controller=controller, market=market)
    yield api
    controller._snapshot["running"] = False
    api._shutdown()


def test_setting_updates_all_paper_profiles_and_live_without_enabling_trading(api):
    original = api._live.config.risk
    result = api.save_trading_settings(4)
    assert result["ok"]
    for profile in ("guarded", "isolated", "catalog", "pro"):
        assert api._controller._config(profile).risk.max_positions == 4
    assert api._live.config.risk.max_positions == 4
    assert api._live.config.risk.per_trade_pct == original.per_trade_pct
    assert api._live.config.risk.total_risk_pct == original.total_risk_pct
    assert api._live.config.risk.leverage == original.leverage
    assert not api._live.snapshot()["enabled"]
    assert not api._live.snapshot()["automatic"]
    assert api.bootstrap()["trading_settings"]["max_positions"] == 4
    assert api.get_state()["trading_settings"]["analysis_interval_seconds"] == 1
    restored = DesktopController(api._controller.project_root)
    assert restored._config("pro").risk.max_positions == 4


@pytest.mark.parametrize("active", ["paper", "live", "starting"])
def test_running_or_starting_strategy_cannot_change_limit(api, active):
    if active == "paper":
        api._controller._snapshot["running"] = True
    elif active == "live":
        api._live._armed = True
    else:
        api._autobot_lock.acquire()
    try:
        assert not api.trading_settings()["editable"]
        result = api.save_trading_settings(5)
        assert not result["ok"] and "Стоп" in result["message"]
        assert api._trading_preferences.get()["max_positions"] == 1
        assert api._live.config.risk.max_positions == 1
    finally:
        if active == "starting":
            api._autobot_lock.release()


def rich_policy():
    return {
        "strategy_mode": "adaptive",
        "risk": {
            "per_trade_pct": "0.004",
            "manual_per_trade_pct": "0.006",
            "total_risk_pct": "0.012",
            "daily_loss_pct": "0.018",
            "max_drawdown_pct": "0.06",
            "max_notional_pct": "0.35",
            "reserve_quote": "0.75",
            "capital_limit": "4",
            "min_net_reward_risk": "1.5",
            "max_positions": 3,
            "max_entries_per_day": 7,
            "cooldown_seconds": 900,
            "max_hold_minutes": 45,
            "max_consecutive_losses": 3,
        },
    }


def test_save_full_policy_applies_every_field_without_enabling_or_resetting_ledgers(api):
    profiles = ("guarded", "isolated", "catalog", "pro")
    before = {name: api._controller._config(name) for name in profiles}
    live_identity = api._live.config.state_identity
    ledger_config = before["isolated"]
    initial = Account(dec("5"), dec("5"), dec("5"))
    preserved = Account(dec("4.25"), dec("5"), dec("4.5"), day_entries=2, loss_streak=1)
    store = Store(ledger_config.state_path, ledger_config.state_identity, initial)
    try:
        store.commit(preserved, 123, [{"type": "synthetic_history"}], "synthetic-seen")
    finally:
        store.close()
    original_ledger = ledger_config.state_path.read_bytes()
    values = rich_policy()
    result = api.save_policy(values)
    assert result["ok"], result
    for profile in profiles:
        changed = api._controller._config(profile)
        assert changed.strategy.mode == "adaptive"
        assert changed.state_identity == before[profile].state_identity
        assert changed.state_path == before[profile].state_path
        assert changed.initial_balance == before[profile].initial_balance
        assert changed.external == before[profile].external
        assert changed.risk.leverage == 1
        for key, value in values["risk"].items():
            assert getattr(changed.risk, key) == (dec(value) if isinstance(value, str) else value)
    assert api._live.config.state_identity == live_identity
    assert api._live.config.strategy.mode == "adaptive"
    for key, value in values["risk"].items():
        assert getattr(api._live.config.risk, key) == (
            dec(value) if isinstance(value, str) else value
        )
    assert not api._live.snapshot()["enabled"] and not api._live.snapshot()["automatic"]
    assert ledger_config.state_path.read_bytes() == original_ledger
    restored = Store(
        ledger_config.state_path, api._controller._config("isolated").state_identity, initial
    )
    try:
        assert restored.load() == preserved
        assert restored.seen("synthetic-seen")
        assert restored.connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    finally:
        restored.close()
    active = result["trading_settings"]
    assert active["active_strategy_mode"] == "adaptive"
    assert active["active_risk"]["capital_limit"] == "4"
    assert active["analysis_interval_seconds"] == 1
    assert api.bootstrap()["actual_config"]["risk"]["manual_per_trade_pct"] == "0.006"
    # Recreating the controller restores preferences while keeping the same account identity.
    fresh = DesktopController(api._controller.project_root)
    assert fresh._config("isolated").state_identity == ledger_config.state_identity
    assert fresh._config("pro").strategy.mode == "adaptive"


@pytest.mark.parametrize("mode", ["breakout", "trend_pullback", "range_reversal", "adaptive"])
def test_partial_strategy_change_retains_full_saved_risk_policy(api, mode):
    assert api.save_policy(rich_policy())["ok"]
    previous = api._trading_preferences.get()["risk"]
    assert api.save_policy({"strategy_mode": mode})["ok"]
    assert api._trading_preferences.get()["risk"] == previous
    assert api._live.config.strategy.mode == mode
    assert api._controller._config("guarded").strategy.mode == mode
    assert not api._live.snapshot()["enabled"]


@pytest.mark.parametrize(
    "invalid",
    [
        {"strategy_mode": "unverified_strategy"},
        {"risk": {"capital_limit": "NaN"}},
        {"risk": {"per_trade_pct": "0.02", "total_risk_pct": "0.001"}},
        {"risk": {"manual_per_trade_pct": "0.03", "total_risk_pct": "0.001"}},
        {"risk": {"daily_loss_pct": "0.08", "max_drawdown_pct": "0.01"}},
        {"risk": {"capital_limit": "1", "reserve_quote": "1"}},
        {"risk": {"max_positions": True}},
        {"risk": {"leverage": 2}},
        {"token": "must-not-save"},
    ],
)
def test_invalid_full_policy_is_atomic_for_disk_live_and_paper(api, invalid):
    assert api.save_policy(rich_policy())["ok"]
    stored = api._trading_preferences.path.read_bytes()
    live_config = api._live.config
    paper_config = api._controller._config("isolated")
    assert not api.save_policy(invalid)["ok"]
    assert api._trading_preferences.path.read_bytes() == stored
    assert api._live.config == live_config
    assert api._controller._config("isolated") == paper_config
    assert not api._live.snapshot()["enabled"]


@pytest.mark.parametrize("active", ["paper", "live", "starting"])
def test_running_or_starting_rejects_entire_strategy_and_risk_patch(api, active):
    assert api.save_policy(rich_policy())["ok"]
    original = api._trading_preferences.path.read_bytes()
    live_config = api._live.config
    if active == "paper":
        api._controller._snapshot["running"] = True
    elif active == "live":
        api._live._armed = True
    else:
        api._autobot_lock.acquire()
    try:
        result = api.save_policy(
            {"strategy_mode": "range_reversal", "risk": {"capital_limit": "3"}}
        )
        assert not result["ok"] and "Стоп" in result["message"]
        assert api._trading_preferences.path.read_bytes() == original
        assert api._live.config == live_config
    finally:
        if active == "starting":
            api._autobot_lock.release()
