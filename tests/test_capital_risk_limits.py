"""Allocation and portfolio risk bounds on synthetic balances only."""

from dataclasses import replace

import pytest
from conftest import AT

from walt_breakout.models import Account, MarketRules, Position, dec
from walt_breakout.risk import size_position, update_limits


def controlled_config(cfg, **changes):
    # Zero execution costs make exact portfolio allowances observable in these
    # tests. Fee-inclusive sizing is covered by the ordinary risk test suite.
    risk = replace(
        cfg.risk,
        capital_limit=dec("5"),
        per_trade_pct=dec(".01"),
        manual_per_trade_pct=dec(".02"),
        total_risk_pct=dec(".03"),
        daily_loss_pct=dec(".10"),
        max_drawdown_pct=dec(".25"),
        max_notional_pct=dec(".95"),
        reserve_quote=dec("0"),
        fee_rate=dec("0"),
        slippage_bps=dec("0"),
        funding_hourly=dec("0"),
        min_net_reward_risk=dec("1"),
        max_positions=3,
        max_entries_per_day=100,
        cooldown_seconds=0,
    )
    rules = MarketRules(dec(".00000001"), dec(".00000001"), dec("0"))
    return replace(
        cfg,
        risk=replace(risk, **changes),
        markets={"SOL": rules, "HYPE": rules},
    )


def existing_position(risk):
    risk = dec(risk)
    quantity = risk / 50
    return Position(
        "HYPE",
        "long",
        quantity,
        dec("100"),
        dec("50"),
        dec("200"),
        quantity * 100,
        risk,
        AT,
        AT,
        dec("0"),
        "synthetic-existing",
    )


def sized(account, cfg, signal, quote, *, manual_approved=False):
    signal = replace(signal, stop=dec("50"), target=dec("200"))
    quote = replace(quote, bid=dec("100"), ask=dec("100"))
    return size_position(account, cfg, signal, quote, AT, manual_approved=manual_approved)


@pytest.mark.parametrize(
    ("balance", "capital", "expected_risk"),
    [("100", "5", ".05"), ("5", "2", ".02"), ("3", "5", ".03"), ("5", "5", ".05")],
)
def test_trade_budget_uses_smaller_of_account_equity_and_capital_limit(
    cfg, signal, quote, balance, capital, expected_risk
):
    account = Account(dec(balance), dec(balance), dec(balance))
    cfg = controlled_config(cfg, capital_limit=dec(capital))
    position, reason = sized(account, cfg, signal, quote)
    assert not reason and position is not None
    assert position.risk == dec(expected_risk)
    assert (
        position.margin <= min(account.equity(), cfg.risk.capital_limit) * cfg.risk.max_notional_pct
    )
    assert position.margin + position.entry_fee <= account.cash


def test_manual_budget_requires_explicit_approval_and_does_not_change_auto_budget(
    cfg, signal, quote
):
    account = Account(dec("100"), dec("100"), dec("100"))
    cfg = controlled_config(cfg, per_trade_pct=dec(".002"), manual_per_trade_pct=dec(".008"))
    automatic, reason = sized(account, cfg, signal, quote)
    assert not reason and automatic.risk == dec(".01")
    manual_signal = replace(signal, manual_only=True)
    rejected, reason = sized(account, cfg, manual_signal, quote)
    assert rejected is None and reason == "manual_approval_required"
    approved, reason = sized(account, cfg, manual_signal, quote, manual_approved=True)
    assert not reason and approved.risk == dec(".04")
    again, _ = sized(account, cfg, signal, quote)
    assert again.risk == automatic.risk


@pytest.mark.parametrize("manual_approved", [False, True])
def test_existing_risk_reduces_aggregate_room_for_auto_and_manual(
    cfg, signal, quote, manual_approved
):
    account = Account(dec("100"), dec("100"), dec("100"))
    account.positions["HYPE"] = existing_position(".13")
    cfg = controlled_config(cfg, per_trade_pct=dec(".02"), manual_per_trade_pct=dec(".03"))
    signal = replace(signal, manual_only=manual_approved)
    position, reason = sized(account, cfg, signal, quote, manual_approved=manual_approved)
    assert not reason and position.risk == dec(".02")
    assert (
        position.risk + account.positions["HYPE"].risk
        == cfg.risk.capital_limit * cfg.risk.total_risk_pct
    )


@pytest.mark.parametrize("manual_approved", [False, True])
def test_fully_reserved_total_risk_cannot_be_overridden_by_manual_budget(
    cfg, signal, quote, manual_approved
):
    account = Account(dec("100"), dec("100"), dec("100"))
    account.positions["HYPE"] = existing_position(".15")
    cfg = controlled_config(cfg, per_trade_pct=dec(".02"), manual_per_trade_pct=dec(".03"))
    position, reason = sized(
        account,
        cfg,
        replace(signal, manual_only=manual_approved),
        quote,
        manual_approved=manual_approved,
    )
    assert position is None and reason == "no_risk_or_cash_budget"


@pytest.mark.parametrize("allowance", ["daily", "drawdown"])
@pytest.mark.parametrize("manual_approved", [False, True])
def test_near_daily_or_drawdown_limit_reserves_existing_risk_from_absolute_equity_room(
    cfg, signal, quote, allowance, manual_approved
):
    # $95 outside the $5 allocation must not conceal a $0.04 loss. The $0.05
    # allowance has $0.01 remaining, of which an existing stop reserves $0.006.
    account = Account(dec("99.96"), dec("100"), dec("100"))
    account.positions["HYPE"] = existing_position(".006")
    if allowance == "daily":
        cfg = controlled_config(cfg, daily_loss_pct=dec(".01"))
    else:
        account.day_start_equity = account.cash
        cfg = controlled_config(cfg, daily_loss_pct=dec(".01"), max_drawdown_pct=dec(".01"))
    position, reason = sized(
        account,
        cfg,
        replace(signal, manual_only=manual_approved),
        quote,
        manual_approved=manual_approved,
    )
    assert not reason and position.risk == dec(".004")
    assert position.risk + account.positions["HYPE"].risk == dec(".01")


@pytest.mark.parametrize("capital", ["2", "5"])
def test_daily_halt_uses_allocated_absolute_loss_even_with_large_unallocated_balance(cfg, capital):
    cfg = controlled_config(cfg, capital_limit=dec(capital), daily_loss_pct=dec(".02"))
    threshold = dec("100") - dec(capital) * dec(".02")
    above = Account(threshold + dec(".000001"), dec("100"), dec("100"))
    assert update_limits(above, cfg) == ""
    at_limit = Account(threshold, dec("100"), dec("100"))
    assert update_limits(at_limit, cfg) == "daily_loss_limit"
    at_limit.cash = dec("100")
    assert update_limits(at_limit, cfg) == "daily_loss_limit"


@pytest.mark.parametrize("capital", ["2", "5"])
def test_peak_drawdown_halt_uses_allocated_absolute_loss_across_days(cfg, capital):
    cfg = controlled_config(
        cfg, capital_limit=dec(capital), daily_loss_pct=dec(".02"), max_drawdown_pct=dec(".05")
    )
    threshold = dec("100") - dec(capital) * dec(".05")
    # Today's baseline has reset, while the historical peak survives.
    above = Account(threshold + dec(".000001"), dec("100"), threshold)
    assert update_limits(above, cfg) == ""
    at_limit = Account(threshold, dec("100"), threshold)
    assert update_limits(at_limit, cfg) == "max_drawdown"


def test_manual_budget_still_respects_actual_cash_after_reserve(cfg, signal, quote):
    account = Account(dec("5"), dec("5"), dec("5"))
    cfg = controlled_config(
        cfg, manual_per_trade_pct=dec(".03"), total_risk_pct=dec(".05"), reserve_quote=dec("4.99")
    )
    position, reason = sized(
        account, cfg, replace(signal, manual_only=True), quote, manual_approved=True
    )
    assert not reason and position.margin == dec(".01")
    assert position.margin + cfg.risk.reserve_quote == account.cash
    assert position.risk < cfg.risk.capital_limit * cfg.risk.manual_per_trade_pct


def test_manual_budget_cannot_spend_cash_reserve_when_balance_has_shrunk(cfg, signal, quote):
    account = Account(dec(".05"), dec(".05"), dec(".05"))
    cfg = controlled_config(cfg, reserve_quote=dec(".1"))
    position, reason = sized(
        account, cfg, replace(signal, manual_only=True), quote, manual_approved=True
    )
    assert position is None and reason == "no_risk_or_cash_budget"
