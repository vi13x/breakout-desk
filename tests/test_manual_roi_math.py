"""Explicit manual ROI amounts keep venue validation without strategy sizing caps."""

import copy
from dataclasses import replace

import pytest
from test_live_execution import contract

from walt_breakout.models import dec
from walt_breakout.protection_math import plan_margin_roi_open, validate_frozen_roi_open


def intent(stop="70", target="10"):
    return {"stop_pct": stop, "target_pct": target}


def manual_plan(cfg, *, market=None, side="short", amount="1", available="5", levels=None, **kw):
    return plan_margin_roi_open(
        market or contract(),
        side,
        "100",
        available,
        cfg.risk,
        levels or intent(),
        requested_amount=amount,
        manual=True,
        quote_currency="USDT",
        **kw,
    )


@pytest.mark.parametrize("side", ["long", "short"])
def test_explicit_manual_roi_ignores_strategy_caps_and_ratio_but_reports_the_estimated_loss(
    cfg, side
):
    cfg = replace(
        cfg,
        risk=replace(
            cfg.risk,
            capital_limit=dec(".5"),
            reserve_quote=dec(".49"),
            per_trade_pct=dec(".0005"),
            manual_per_trade_pct=dec(".0005"),
            total_risk_pct=dec(".001"),
            max_notional_pct=dec(".01"),
            min_net_reward_risk=dec("5"),
        ),
    )
    limits = {"capital": ".1", "risk_left": "0", "notional_left": "0"}
    plan = manual_plan(cfg, side=side, **limits)
    assert plan["amount"] == "1" and plan["requested_amount"] == "1"
    assert plan["manual_limits_override"] and plan["risk_budget"] is None
    assert plan["validation_policy"] == "manual_explicit_amount"
    assert plan["protection"]["stop_gross_target"] == "-0.7"
    assert plan["protection"]["target_gross_target"] == "0.1"
    assert dec(plan["estimated_risk"]) > dec(".7")
    assert dec(plan["estimated_reward"]) < dec(".1")
    assert len(plan["risk_warnings"]) >= 3
    assert dec(plan["estimated_base"]) % dec(contract()["step_size"]) == 0
    assert (
        validate_frozen_roi_open(
            contract(),
            side,
            "100",
            "5",
            cfg.risk,
            plan,
            manual=True,
            quote_currency="USDT",
            **limits,
        )["amount"]
        == "1"
    )
    with pytest.raises(ValueError):
        plan_margin_roi_open(
            contract(), side, "100", "5", cfg.risk, intent(), requested_amount="1", **limits
        )


@pytest.mark.parametrize("blank", [None, ""])
def test_blank_manual_amount_preserves_the_existing_risk_sizing(cfg, blank):
    arguments = (contract(), "short", "100", "5", cfg.risk, intent("2", "6"))
    ordinary = plan_margin_roi_open(*arguments, requested_amount=blank)
    explicit_lane = plan_margin_roi_open(*arguments, requested_amount=blank, manual=True)
    assert explicit_lane == ordinary
    assert not explicit_lane.get("manual_limits_override")


def test_manual_roi_does_not_reserve_future_model_funding_or_strategy_cash_reserve(cfg):
    cfg = replace(cfg, risk=replace(cfg.risk, funding_hourly=dec(".5"), reserve_quote=dec(".9")))
    plan = manual_plan(cfg, available="1")
    assert plan["amount"] == "1" and dec(plan["estimated_reward"]) < 0
    assert any("неположительный" in warning for warning in plan["risk_warnings"])
    assert (
        validate_frozen_roi_open(
            contract(), "short", "100", "1", cfg.risk, plan, manual=True, quote_currency="USDT"
        )["amount"]
        == "1"
    )


@pytest.mark.parametrize(
    "amount,available,changes",
    [
        ("0", "5", {}),
        ("-1", "5", {}),
        ("1.001", "5", {}),
        ("1", ".99", {}),
        (".99", "5", {}),
        ("1", "5", {"max_size_quote": ".5", "min_size_quote": ".1"}),
        ("1", "5", {"step_size": "1", "min_size_base": "1"}),
        ("1", "5", {"min_size_base": ".1"}),
        ("1", "5", {"venue_status": "paused"}),
        ("1", "5", {"taker_fee_pct": "1"}),
        ("1", "5", {"price_slippage": "1"}),
    ],
)
def test_explicit_manual_roi_retains_balance_precision_and_venue_restrictions(
    cfg, amount, available, changes
):
    with pytest.raises(ValueError):
        manual_plan(cfg, amount=amount, available=available, market={**contract(), **changes})


@pytest.mark.parametrize(
    "side,levels", [("long", intent("110", "10")), ("short", intent("10", "110"))]
)
def test_manual_roi_cannot_create_nonpositive_protection_prices(cfg, side, levels):
    with pytest.raises(ValueError, match="неположительной"):
        manual_plan(cfg, side=side, levels=levels)


def test_manual_roi_preview_is_not_an_automatic_permission_and_is_never_rebased(cfg):
    plan = manual_plan(cfg)
    frozen = copy.deepcopy(plan)
    with pytest.raises(ValueError, match="автоматическом"):
        validate_frozen_roi_open(
            contract(), "short", "100", "5", cfg.risk, plan, quote_currency="USDT"
        )
    with pytest.raises(ValueError, match="количество"):
        validate_frozen_roi_open(
            contract(), "short", "120", "5", cfg.risk, plan, manual=True, quote_currency="USDT"
        )
    assert plan == frozen


@pytest.mark.parametrize("change", ["balance", "minimum", "maximum", "currency"])
def test_frozen_manual_roi_rechecks_available_funds_and_provider_limits(cfg, change):
    plan = manual_plan(cfg)
    market, available, currency = contract(), "5", "USDT"
    if change == "balance":
        available = ".99"
    elif change == "minimum":
        market["min_size_quote"] = "2"
    elif change == "maximum":
        market["max_size_quote"] = ".5"
    else:
        currency = "USDC"
    with pytest.raises(ValueError):
        validate_frozen_roi_open(
            market, "short", "100", available, cfg.risk, plan, manual=True, quote_currency=currency
        )
