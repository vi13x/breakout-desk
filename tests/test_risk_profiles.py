"""Risk changes are explicit, isolated, durable and never reset an account."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from walt_breakout.risk_profiles import PROFILE_IDS, legacy_default_policy, profile_defaults
from walt_breakout.trading_settings import PolicyConflict, PolicyError, TradingSettingsStore


@pytest.fixture
def settings(tmp_path):
    return TradingSettingsStore(tmp_path / "preferences.json")


def test_new_install_defaults_are_low_adaptive_and_reads_create_nothing(settings):
    snapshot = settings.get()
    assert snapshot["profile_id"] == "low" and snapshot["strategy_mode"] == "auto_adaptive"
    assert snapshot["revision"] == 0 and snapshot["profile_customized"] is False
    assert snapshot["analysis_interval_seconds"] == 1
    assert snapshot["risk"]["max_notional_pct"] == "0.25"
    assert [item["id"] for item in snapshot["profiles"]] == list(PROFILE_IDS)
    assert not list(settings.path.parent.iterdir())


@pytest.mark.parametrize(
    "identifier,expected",
    [
        ("low", (".005", ".01", ".02", ".05", 1, ".25")),
        ("medium", (".01", ".02", ".04", ".10", 2, ".40")),
        ("high", (".02", ".04", ".08", ".20", 4, ".60")),
    ],
)
def test_profile_defaults_change_only_declared_risk_budgets(identifier, expected):
    risk = profile_defaults(identifier)
    for key, value in zip(
        (
            "per_trade_pct",
            "total_risk_pct",
            "daily_loss_pct",
            "max_drawdown_pct",
            "max_positions",
            "max_notional_pct",
        ),
        expected,
        strict=True,
    ):
        assert Decimal(str(risk[key])) == Decimal(str(value))
    assert risk["manual_per_trade_pct"] == risk["per_trade_pct"]
    assert Decimal(risk["reserve_quote"]) == Decimal(risk["capital_limit"]) / 10
    low = profile_defaults()
    for key in (
        "max_entries_per_day",
        "cooldown_seconds",
        "min_net_reward_risk",
        "max_consecutive_losses",
        "max_hold_minutes",
    ):
        assert risk[key] == low[key]
    assert "leverage" not in risk


def test_edit_nonselected_profile_reset_and_select_are_separate_cas_actions(settings):
    saved = settings.save_profile("high", {"risk": {"max_positions": 3}}, 0)
    assert saved["revision"] == 1 and saved["profile_id"] == "low"
    assert saved["max_positions"] == 1 and saved["profile_customized"] is False
    high = next(item for item in saved["profiles"] if item["id"] == "high")
    assert high["customized"] and high["risk"]["max_positions"] == 3
    selected = settings.select_profile("high", 1)
    assert selected["profile_customized"] and selected["max_positions"] == 3
    reset = settings.reset_profile("high", 2)
    assert reset["profile_id"] == "high" and reset["max_positions"] == 4
    assert reset["profile_customized"] is False and reset["revision"] == 3
    assert TradingSettingsStore(settings.path).get() == reset


def test_legacy_editor_updates_only_selected_profile_and_global_strategy(settings):
    settings.select_profile("medium", 0)
    saved = settings.save_policy({"strategy_mode": "breakout", "risk": {"max_positions": 3}}, 1)
    assert saved["profile_id"] == "medium" and saved["strategy_mode"] == "breakout"
    assert saved["max_positions"] == 3 and saved["profile_customized"]
    assert (
        next(row for row in saved["profiles"] if row["id"] == "low")["risk"] == profile_defaults()
    )
    assert settings.save(4)["max_positions"] == 4


def test_reset_all_is_explicit_and_old_revision_cannot_restore_a_profile(settings):
    settings.select_profile("high", 0)
    settings.save_policy({"risk": {"capital_limit": "7"}}, 1)
    reset = settings.reset_all(2)
    assert reset["revision"] == 3 and reset["profile_id"] == "low"
    assert reset["strategy_mode"] == "auto_adaptive" and not reset["profile_customized"]
    with pytest.raises(PolicyConflict):
        settings.select_profile("high", 0)


def test_v2_migration_preserves_every_previous_risk_and_mode_without_writing(settings):
    original = legacy_default_policy()
    original["risk"].update(
        per_trade_pct="0.00125",
        manual_per_trade_pct="0.0025",
        max_positions=3,
        capital_limit="2",
        reserve_quote="0.1",
        max_notional_pct="0.15",
    )
    original["max_positions"] = 3
    original["strategy_mode"] = "range_reversal"
    settings.path.write_text(json.dumps({"version": 2, **original}))
    before = settings.path.read_bytes()
    migrated = settings.get()
    assert migrated["migration_required"] and migrated["legacy_migrated"]
    assert migrated["profile_id"] == "low" and migrated["profile_customized"]
    assert migrated["risk"] == original["risk"] and migrated["strategy_mode"] == "range_reversal"
    assert settings.path.read_bytes() == before
    committed = settings.save_policy({"max_positions": 2}, 0)
    stored = json.loads(settings.path.read_text())
    assert stored["version"] == 3 and committed["risk"]["per_trade_pct"] == "0.00125"
    assert committed["risk"]["capital_limit"] == "2" and not committed["migration_required"]


def test_v1_migration_retains_original_breakout_and_forty_percent_gross(settings):
    settings.path.write_text('{"version":1,"max_positions":7}')
    snapshot = settings.get()
    assert snapshot["strategy_mode"] == "breakout" and snapshot["max_positions"] == 7
    assert snapshot["risk"]["max_notional_pct"] == "0.4"
    assert snapshot["risk"]["per_trade_pct"] == "0.005"
    assert snapshot["migration_required"] and snapshot["profile_customized"]


@pytest.mark.parametrize(
    "payload",
    [
        "{bad",
        "[]",
        '{"version":99}',
        '{"version":1,"max_positions":2,"token":"private-value"}',
        '{"version":1,"max_positions":2,"max_positions":9}',
        '{"version":true}',
    ],
)
def test_corrupt_preferences_fail_closed_without_silent_defaults_or_secret_echo(
    settings, payload, cfg
):
    settings.path.write_text(payload)
    before = settings.path.read_bytes()
    for operation in (settings.get, lambda: settings.apply(cfg), lambda: settings.save(2)):
        with pytest.raises(PolicyError) as caught:
            operation()
        assert caught.value.fingerprint and "private-value" not in str(caught.value)
    assert settings.path.read_bytes() == before


def test_explicit_corruption_recovery_requires_unchanged_fingerprint_and_preserves_backup(settings):
    settings.path.write_text('{"broken":"private-value"}')
    with pytest.raises(PolicyError) as caught:
        settings.get()
    fingerprint = caught.value.fingerprint
    settings.path.write_text('{"changed":"private-value"}')
    with pytest.raises(PolicyConflict):
        settings.recover_defaults(fingerprint)
    with pytest.raises(PolicyError) as latest:
        settings.get()
    before = settings.path.read_bytes()
    recovered = settings.recover_defaults(latest.value.fingerprint)
    assert recovered["profile_id"] == "low" and recovered["revision"] > 1
    backups = list(settings.path.parent.glob("*.rejected-*.bak"))
    assert len(backups) == 1 and backups[0].read_bytes() == before
    assert "private-value" not in json.dumps(recovered)
    with pytest.raises(PolicyConflict):
        settings.select_profile("high", 1)


def test_profile_apply_keeps_base_ledger_and_filter_thresholds_for_every_risk(settings, cfg):
    for identifier in PROFILE_IDS:
        settings.select_profile(identifier, settings.get()["revision"])
        changed = settings.apply(cfg)
        assert changed.state_identity == cfg.state_identity
        assert changed.risk.leverage == 1 and changed.advanced == cfg.advanced
        assert changed.feed == cfg.feed and changed.external == cfg.external
        assert changed.strategy == settings.apply(cfg).strategy
        assert changed.strategy.mode == "auto_adaptive"
        assert changed.strategy.lookback == cfg.strategy.lookback
        assert changed.strategy.volume_multiplier == cfg.strategy.volume_multiplier
        assert changed.risk.max_entries_per_day == cfg.risk.max_entries_per_day
        assert changed.risk.cooldown_seconds == cfg.risk.cooldown_seconds


def test_stale_edit_across_instances_cannot_overwrite_selected_profile(settings):
    other = TradingSettingsStore(settings.path)
    observed = other.get()
    settings.select_profile("medium", 0)
    before = settings.path.read_bytes()
    with pytest.raises(PolicyConflict):
        other.save_profile("low", {"risk": {"max_positions": 4}}, observed["revision"])
    assert settings.path.read_bytes() == before


def test_legacy_concurrent_partial_updates_merge_under_the_process_lock(settings):
    other = TradingSettingsStore(settings.path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(settings.save_policy, {"max_positions": 4}),
            pool.submit(other.save_policy, {"risk": {"cooldown_seconds": 123}}),
        ]
        for future in futures:
            future.result(timeout=5)
    assert settings.get()["max_positions"] == 4
    assert settings.get()["risk"]["cooldown_seconds"] == 123
    assert settings.get()["revision"] == 2


def test_two_processes_with_same_revision_have_only_one_winner(settings):
    script = (
        "import sys\n"
        "from walt_breakout.trading_settings import TradingSettingsStore,PolicyConflict\n"
        "store=TradingSettingsStore(sys.argv[1])\n"
        "try:\n store.select_profile(sys.argv[2],0); print('saved')\n"
        "except PolicyConflict:\n print('conflict')\n"
    )
    options = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    processes = [
        subprocess.Popen([sys.executable, "-c", script, str(settings.path), identifier], **options)
        for identifier in ("medium", "high")
    ]
    results = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 0, stderr
        results.append(stdout.strip())
    assert sorted(results) == ["conflict", "saved"]
    assert settings.get()["revision"] == 1


def test_risk_numeric_values_keep_decimal_precision_and_metadata_copies_are_detached(settings):
    value = "0.005000000000000000000000000001"
    saved = settings.save_policy({"risk": {"per_trade_pct": value}})
    assert saved["risk"]["per_trade_pct"] == value
    saved["profiles"][0]["risk"]["capital_limit"] = "999"
    assert settings.get()["risk"]["capital_limit"] == "5"
    assert not list(settings.path.parent.glob("*.tmp"))
    if os.name != "nt":
        assert settings.path.stat().st_mode & 0o077 == 0


def test_profile_switch_and_reset_never_raise_global_allocated_capital(settings):
    budget = settings.save_profile("low", {"risk": {"capital_limit": "2"}}, 0)
    assert budget["risk"]["capital_limit"] == "2" and budget["risk"]["reserve_quote"] == "0.2"
    high = settings.select_profile("high", 1)
    assert high["max_positions"] == 4 and high["capital_limit"] == "2"
    assert high["risk"]["reserve_quote"] == "0.2"
    reset = settings.reset_profile("high", 2)
    assert reset["risk"]["capital_limit"] == "2" and reset["risk"]["reserve_quote"] == "0.2"
    all_reset = settings.reset_all(3)
    assert all_reset["capital_limit"] == "2"
    assert all(
        row["risk"]["capital_limit"] == row["defaults"]["capital_limit"] == "2"
        for row in all_reset["profiles"]
    )


def test_custom_reserve_is_preserved_when_global_capital_changes(settings):
    settings.save_profile("low", {"risk": {"reserve_quote": "0.75"}}, 0)
    changed = settings.save_profile("high", {"risk": {"capital_limit": "3"}}, 1)
    assert changed["profile_id"] == "low" and changed["risk"]["capital_limit"] == "3"
    assert changed["risk"]["reserve_quote"] == "0.75"
    assert (
        next(row for row in changed["profiles"] if row["id"] == "high")["risk"]["reserve_quote"]
        == "0.3"
    )
    before = settings.path.read_bytes()
    with pytest.raises(ValueError, match="Резерв"):
        settings.save_profile("high", {"risk": {"capital_limit": "0.5"}}, 2)
    assert settings.path.read_bytes() == before
