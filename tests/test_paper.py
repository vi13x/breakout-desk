from dataclasses import replace

import pytest
from conftest import AT

from walt_breakout.adapters.paper import PaperBroker
from walt_breakout.models import Candle, Quote, dec
from walt_breakout.risk import size_position


@pytest.fixture
def opened(cfg, account, signal, quote):
    broker = PaperBroker(cfg)
    position, _ = size_position(account, cfg, signal, quote, AT)
    broker.open_position(account, position)
    return broker, account, position


@pytest.mark.parametrize(("price", "reason"), [("97", "stop_loss"), ("106", "take_profit")])
def test_sl_tp_and_exact_fee_accounting(opened, price, reason):
    broker, account, p = opened
    event = broker.on_quote(
        account, Quote("SOL", AT + 1000, dec(price), dec(price) + dec(".01")), AT + 1000
    )
    assert event["reason"] == reason
    assert not account.positions
    assert account.cash == dec("5") + event["net_pnl"]
    assert event["exit_fee"] > 0 and event["funding"] > 0
    assert event["exit"] < dec(price)  # Adverse long exit slippage.
    assert account.next_entry_ms >= AT + 1_800_000


def test_short_stop_adverse_fill(cfg, account, signal, quote):
    p, _ = size_position(
        account, cfg, replace(signal, side="short", stop=dec("102"), target=dec("95")), quote, AT
    )
    broker = PaperBroker(cfg)
    broker.open_position(account, p)
    e = broker.on_quote(account, Quote("SOL", AT + 1000, dec("103"), dec("103.01")), AT + 1000)
    assert e["reason"] == "stop_loss"
    assert e["exit"] > dec("103.01")
    assert account.cash == dec("5") + e["net_pnl"]


def test_stop_wins_ambiguous_ohlc(opened):
    broker, account, p = opened
    c = Candle(
        "SOL",
        "1m",
        AT + 60_000,
        AT + 120_000,
        dec("100"),
        dec("106"),
        dec("97"),
        dec("101"),
        dec("100"),
    )
    e = broker.on_bar(account, c)
    assert e["reason"] == "bar_stop_loss" and e["net_pnl"] < 0


def test_gap_stop_does_not_assume_guaranteed_fill(opened):
    broker, account, p = opened
    c = Candle(
        "SOL",
        "1m",
        AT + 60_000,
        AT + 120_000,
        dec("95"),
        dec("96"),
        dec("94"),
        dec("95"),
        dec("100"),
    )
    e = broker.on_bar(account, c)
    assert e["exit"] < dec("95")


def test_entry_bar_extremes_never_used(opened):
    broker, account, p = opened
    p.opened_ms = AT + 2000
    c = Candle(
        "SOL", "1m", AT, AT + 60_000, dec("100"), dec("106"), dec("97"), dec("101"), dec("100")
    )
    assert broker.on_bar(account, c) is None
    assert "SOL" in account.positions


def test_funding_no_double_accrual(opened):
    broker, account, p = opened
    broker.accrue(account, p, AT + 3_600_000)
    cash = account.cash
    assert p.funding == p.entry * p.quantity * broker.config.risk.funding_hourly
    broker.accrue(account, p, AT + 3_600_000)
    broker.accrue(account, p, AT - 1000)
    assert account.cash == cash


def test_max_hold_time_exits_on_fresh_quote(opened):
    broker, account, p = opened
    at = AT + 3_600_000
    e = broker.on_quote(account, Quote("SOL", at, dec("100"), dec("100.01")), at)
    assert e["reason"] == "time_exit"


def test_margin_reserved_without_double_deduction(opened):
    _, account, p = opened
    assert account.cash == dec("5") - p.entry_fee
    assert account.reserved_margin == p.margin


def test_duplicate_open_refused(opened):
    broker, account, p = opened
    with pytest.raises(ValueError, match="Duplicate"):
        broker.open_position(account, p)
