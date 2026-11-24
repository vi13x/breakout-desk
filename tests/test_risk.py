from dataclasses import replace

import pytest
from conftest import AT

from walt_breakout.models import MarketRules, dec
from walt_breakout.risk import entry_gate, roll_day, size_position, update_limits


def test_five_dollar_sizing_never_exceeds_fee_inclusive_risk(cfg, account, signal, quote):
    position, reason = size_position(account, cfg, signal, quote, AT)
    assert reason == ""
    assert position is not None
    assert position.risk <= dec("0.025")
    assert position.margin <= dec("2")
    assert position.quantity % cfg.markets["SOL"].qty_step == 0
    assert position.margin + position.entry_fee + cfg.risk.reserve_quote <= account.cash


def test_short_sizing(cfg, account, signal, quote):
    signal = replace(signal, side="short", stop=dec("102"), target=dec("95"))
    p, reason = size_position(account, cfg, signal, quote, AT)
    assert p is not None and not reason
    assert p.target < p.entry < p.stop
    assert p.entry < quote.bid
    assert p.risk <= dec("0.025")


def test_never_round_up_to_meet_minimum(cfg, account, signal, quote):
    markets = {**cfg.markets, "SOL": MarketRules(dec("0.001"), dec("0.055"), dec("1"))}
    p, reason = size_position(account, replace(cfg, markets=markets), signal, quote, AT)
    assert p is None
    assert reason == "below_minimum_under_risk_limit"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"timestamp_ms": AT - 6000}, "stale_or_future_quote"),
        ({"timestamp_ms": AT + 4000}, "stale_or_future_quote"),
        ({"bid": dec("99"), "ask": dec("101")}, "wide_spread"),
        ({"bid": dec("101"), "ask": dec("101.01")}, "price_moved"),
        ({"symbol": "ETH"}, "quote_symbol_mismatch"),
    ],
)
def test_quote_filters(cfg, account, signal, quote, change, reason):
    assert entry_gate(account, cfg, signal, replace(quote, **change), AT) == reason


def test_stale_signal(cfg, account, signal, quote):
    assert entry_gate(account, cfg, replace(signal, end_ms=AT - 16000), quote, AT) == "stale_signal"


def test_external_state_fails_closed(cfg, account, signal, quote):
    cfg = replace(cfg, external=replace(cfg.external, block_new_entries=True))
    assert entry_gate(account, cfg, signal, quote, AT) == "external_account_not_reconciled"


def test_external_symbol_lock(cfg, account, signal, quote):
    cfg = replace(cfg, external=replace(cfg.external, known_open_symbols=("SOL",)))
    assert entry_gate(account, cfg, signal, quote, AT) == "external_position_on_symbol"


def test_kill_switch(cfg, account, signal, quote):
    cfg.kill_file.write_text("stop")
    assert entry_gate(account, cfg, signal, quote, AT) == "kill_switch"


def test_daily_loss_latches_and_utc_rollover_resets(cfg, account):
    roll_day(account, AT)
    account.cash = dec("4.89")
    assert update_limits(account, cfg) == "daily_loss_limit"
    account.cash = dec("5")
    assert update_limits(account, cfg) == "daily_loss_limit"
    roll_day(account, AT + 86_400_000)
    assert update_limits(account, cfg) == ""


def test_backfill_cannot_reset_daily_limits(account):
    roll_day(account, AT)
    account.day_entries = 3
    account.day_halted = "daily_loss_limit"
    roll_day(account, AT - 86_400_000)
    assert account.day_entries == 3 and account.day_halted == "daily_loss_limit"


def test_drawdown_latch_survives_new_day(cfg, account):
    roll_day(account, AT)
    account.cash = dec("4.74")
    assert update_limits(account, cfg) == "max_drawdown"
    roll_day(account, AT + 86_400_000)
    assert update_limits(account, cfg) == "max_drawdown"


def test_loss_streak_and_daily_entry_count(cfg, account, signal, quote):
    account.loss_streak = 2
    assert entry_gate(account, cfg, signal, quote, AT) == "consecutive_losses"
    account.loss_streak = 0
    account.day_halted = ""
    account.day_entries = 3
    assert entry_gate(account, cfg, signal, quote, AT) == "daily_entry_limit"


def test_disabled_consecutive_loss_limit_does_not_halt(cfg, account):
    cfg = replace(cfg, risk=replace(cfg.risk, max_consecutive_losses=0))
    account.loss_streak = 10
    assert update_limits(account, cfg) == ""


def test_disabled_daily_limits_remove_entry_and_loss_gates(cfg, account, signal, quote):
    cfg = replace(cfg, risk=replace(cfg.risk, daily_loss_pct=dec("0"), max_entries_per_day=0))
    account.day_entries = 99
    account.day_start_equity = account.equity() + dec("10")
    assert update_limits(account, cfg) == ""
    assert entry_gate(account, cfg, signal, quote, AT) != "daily_entry_limit"
    assert entry_gate(account, cfg, signal, quote, AT) != "daily_loss_limit"


def test_cooldown(cfg, account, signal, quote):
    account.next_entry_ms = AT + 1000
    assert entry_gate(account, cfg, signal, quote, AT) == "cooldown"


def test_one_position_no_averaging(cfg, account, signal, quote):
    p, _ = size_position(account, cfg, signal, quote, AT)
    account.positions["SOL"] = p
    assert entry_gate(account, cfg, signal, quote, AT) == "already_open"
    sig = replace(signal, symbol="HYPE")
    assert entry_gate(account, cfg, sig, replace(quote, symbol="HYPE"), AT) == "position_limit"


def test_fee_dominated_scalp_is_rejected(cfg, account, signal, quote):
    sig = replace(signal, stop=dec("99.95"), target=dec("100.125"))
    p, reason = size_position(account, cfg, sig, quote, AT)
    assert p is None and reason == "insufficient_net_reward_risk"


def test_total_risk_budget_and_cash_reserve(cfg, account, signal, quote):
    cfg = replace(cfg, risk=replace(cfg.risk, reserve_quote=dec("4.99")))
    p, reason = size_position(account, cfg, signal, quote, AT)
    assert p is None and reason == "below_minimum_under_risk_limit"


def test_negative_equity_halts(cfg, account):
    account.cash = dec("-1")
    assert update_limits(account, cfg) == "nonpositive_equity"
