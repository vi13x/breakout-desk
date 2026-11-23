import sqlite3
from dataclasses import replace

import pytest
from conftest import AT

from walt_breakout.engine import Engine
from walt_breakout.models import Account, Candle, Quote, dec
from walt_breakout.store import Store, read_events, read_status


def test_atomic_signal_and_state_restart_deduplication(cfg, account, signal, quote):
    store = Store(cfg.state_path, cfg.state_identity, account)
    engine = Engine(cfg, store)
    engine.ready = True
    engine.on_quote(quote, AT)
    engine.on_signal(signal, AT)
    quantity = engine.account.positions["SOL"].quantity
    store.close()
    store = Store(cfg.state_path, cfg.state_identity, Account(dec("99"), dec("99"), dec("99")))
    try:
        engine = Engine(cfg, store)
        engine.ready = True
        engine.on_quote(quote, AT)
        engine.on_signal(signal, AT)
        assert engine.account.positions["SOL"].quantity == quantity
        assert len(read_events(cfg.state_path)) == 2
        assert engine.account.day_entries == 1
        assert engine.account.cash < dec("5")
    finally:
        store.close()


def test_failed_sql_transaction_rolls_back_everything(cfg, account):
    store = Store(cfg.state_path, cfg.state_identity, account)
    try:
        store.commit(account, AT, [{"type": "initial"}], "unique")
        account.cash = dec("1")
        with pytest.raises(sqlite3.IntegrityError):
            store.commit(account, AT, [{"type": "should_not_exist"}], "unique")
        assert store.load().cash == dec("5")
        assert len(read_events(cfg.state_path)) == 1
    finally:
        store.close()


def test_second_process_lock_rejected(cfg, account):
    store = Store(cfg.state_path, cfg.state_identity, account)
    try:
        with pytest.raises(RuntimeError, match="Another bot"):
            Store(cfg.state_path, cfg.state_identity, account)
    finally:
        store.close()


def test_config_change_cannot_silently_reset_ledger(cfg, account):
    Store(cfg.state_path, cfg.state_identity, account).close()
    with pytest.raises(ValueError, match="mismatch"):
        Store(cfg.state_path, "different-risk-settings", account)
    assert read_status(cfg.state_path)["cash"] == dec("5")


def test_position_ceiling_changes_preserve_paper_ledger_and_other_risk_binding(cfg, account):
    original_identity = cfg.state_identity
    account.cash = dec("4.75")
    with_marker = [{"type": "existing_history"}]
    store = Store(cfg.state_path, original_identity, account)
    store.commit(account, AT, with_marker)
    store.close()
    changed = replace(cfg, risk=replace(cfg.risk, max_positions=3))
    assert changed.state_identity == original_identity
    store = Store(
        changed.state_path, changed.state_identity, Account(dec("99"), dec("99"), dec("99"))
    )
    assert store.load().cash == dec("4.75")
    assert len(read_events(changed.state_path)) == 1
    store.close()
    different_risk = replace(changed, risk=replace(changed.risk, per_trade_pct=dec("0.004")))
    assert different_risk.state_identity != original_identity
    with pytest.raises(ValueError, match="mismatch"):
        Store(changed.state_path, different_risk.state_identity, account)


def test_status_does_not_create_nonexistent_ledger(tmp_path):
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(FileNotFoundError):
        read_status(path)
    assert not path.exists()


def test_stale_quote_cannot_trigger_protective_fill(cfg, account, signal, quote):
    store = Store(cfg.state_path, cfg.state_identity, account)
    try:
        engine = Engine(cfg, store)
        engine.ready = True
        engine.on_quote(quote, AT)
        engine.on_signal(signal, AT)
        stale = Quote("SOL", AT, dec("90"), dec("90.01"))
        engine.on_quote(stale, AT + 6000)
        assert "SOL" in engine.account.positions
        fresh = replace(stale, timestamp_ms=AT + 6000)
        engine.on_quote(fresh, AT + 6000)
        assert "SOL" not in engine.account.positions
    finally:
        store.close()


def test_kill_switch_closes_only_paper_position_at_fresh_quote(cfg, account, signal, quote):
    store = Store(cfg.state_path, cfg.state_identity, account)
    try:
        engine = Engine(cfg, store)
        engine.ready = True
        engine.on_quote(quote, AT)
        engine.on_signal(signal, AT)
        cfg.kill_file.write_text("STOP")
        engine.on_quote(replace(quote, timestamp_ms=AT + 1000), AT + 1000)
        assert not engine.account.positions
        assert read_events(cfg.state_path)[-1][1]["reason"] == "kill_switch"
    finally:
        store.close()


def test_unclosed_candle_ignored(cfg, account):
    store = Store(cfg.state_path, cfg.state_identity, account)
    try:
        engine = Engine(cfg, store)
        c = Candle(
            "SOL", "1m", AT, AT + 60000, dec("100"), dec("101"), dec("99"), dec("100"), dec("10")
        )
        engine.on_candle(c, AT + 60001)
        assert not engine.strategy.history
    finally:
        store.close()


def test_day_counters_survive_historical_warmup(cfg, account):
    from walt_breakout.risk import roll_day

    roll_day(account, AT + 86_400_000)
    account.day_entries = 3
    store = Store(cfg.state_path, cfg.state_identity, account)
    try:
        engine = Engine(cfg, store)
        c = Candle(
            "SOL", "1m", AT, AT + 60000, dec("100"), dec("101"), dec("99"), dec("100"), dec("10")
        )
        engine.on_candle(c, AT + 86_400_000, historical=True)
        engine.heartbeat(AT + 86_400_000)
        assert store.load().day_entries == 3
    finally:
        store.close()


def test_recovery_gap_persists_halt(cfg, account):
    store = Store(cfg.state_path, cfg.state_identity, account)
    try:
        engine = Engine(cfg, store)
        engine.recovery_gap(AT)
        assert store.load().halted == "unrecoverable_data_gap"
    finally:
        store.close()
