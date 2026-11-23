import json

import pytest

from walt_breakout.models import dec
from walt_breakout.simulation import (
    SimulationCancelled,
    equity_statistics,
    finite_json,
    monte_carlo,
    quantile,
    risk_scenario,
    summarize_trades,
)


def test_equity_statistics_tracks_absolute_drawdown_and_underwater_periods():
    report = equity_statistics(100, [110, 105, 90, 95, 115])
    assert dec(report["max_drawdown"]) == 20
    assert dec(report["max_drawdown_fraction"]) == dec(20) / 110
    assert report["max_drawdown_start_index"] == 1
    assert report["max_drawdown_end_index"] == 3
    assert report["longest_underwater_bars"] == 3
    assert dec(report["return_fraction"]) == dec(".15")
    assert report["observations"] == 5
    assert dec(report["bar_return_volatility"]) > 0


def test_empty_and_constant_equity_have_no_invented_volatility_or_return():
    empty = equity_statistics(5, [])
    assert empty["bar_return_volatility"] is empty["mean_bar_return"] is None
    assert dec(empty["ending_equity"]) == 5 and empty["observations"] == 0
    flat = equity_statistics(5, [5, 5, 5])
    assert dec(flat["bar_return_volatility"]) == dec(flat["max_drawdown"]) == 0


def test_trade_summary_counts_costs_and_does_not_invent_profit_factor():
    trades = [
        {"net_pnl": pnl, "side": side, "entry_fee": ".01", "exit_fee": ".02", "funding": ".005"}
        for pnl, side in ((1, "long"), (2, "short"), (-1, "short"), (-2, "long"), (0, "long"))
    ]
    report = summarize_trades(trades)
    assert report["trades"] == 5 and report["wins"] == report["losses"] == 2
    assert report["flat"] == 1 and dec(report["profit_factor"]) == 1
    assert dec(report["net_pnl"]) == dec(report["expectancy"]) == 0
    assert dec(report["fees"]) == dec(".15")
    assert dec(report["total_costs"]) == dec(".175")
    assert report["longest_win_streak"] == report["longest_loss_streak"] == 2
    assert summarize_trades([])["win_rate"] is None
    assert summarize_trades([{"net_pnl": 1}])["profit_factor"] is None


def test_interpolated_quantiles_do_not_depend_on_input_order():
    assert quantile([4, 1, 3, 2], ".5") == dec("2.5")
    assert quantile([4, 1, 3, 2], 0) == 1
    assert quantile([4, 1, 3, 2], 1) == 4
    assert quantile([], ".5") is None


def test_seeded_bootstrap_is_reproducible_bounded_and_names_its_scope():
    spec = {"runs": 100, "seed": 100, "horizon": 30, "initial_balance": 5}
    first = monte_carlo([".1", "-.08", ".04"], spec)
    assert first == monte_carlo([".1", "-.08", ".04"], spec)
    assert first["kind"] == "fixed_pnl_bootstrap" and len(first["sample_paths"]) == 8
    assert dec(first["ending_equity"]["p05"]) <= dec(first["ending_equity"]["median"])
    assert dec(first["ending_equity"]["median"]) <= dec(first["ending_equity"]["p95"])
    assert 0 <= dec(first["loss_frequency"]) <= 1
    assert first["warnings"]
    json.dumps(first, allow_nan=False)


def test_resampling_stops_on_ruin_and_honors_cancellation():
    report = monte_carlo([-10], {"runs": 100, "horizon": 20, "initial_balance": 5})
    assert dec(report["ruin_frequency"]) == dec(report["loss_frequency"]) == 1
    assert dec(report["ending_equity"]["median"]) == 0
    with pytest.raises(SimulationCancelled):
        monte_carlo([1, -1], {"runs": 100}, cancelled=lambda: True)


@pytest.mark.parametrize(
    "spec",
    [
        {"runs": True},
        {"runs": 1001},
        {"horizon": 5001},
        {"seed": -1},
        {"runs": 1000, "horizon": 2000},
        {"initial_balance": "NaN"},
        {"surprise": 1},
    ],
)
def test_bootstrap_rejects_nonfinite_unknown_and_unbounded_work(spec):
    with pytest.raises(ValueError):
        monte_carlo([1, -1], spec)


def test_risk_scenario_respects_total_daily_reserve_and_rounds_down():
    report = risk_scenario(
        {
            "capital": 100,
            "reserve": 10,
            "risk_pct": ".01",
            "total_risk_pct": ".02",
            "daily_loss_pct": ".015",
            "positions": 3,
            "min_margin": 1,
        }
    )
    assert report["allowed"]
    assert dec(report["risk_budget_per_position"]) == dec(".5")
    assert dec(report["aggregate_stop_loss"]) <= dec("1.5")
    assert dec(report["aggregate_margin"]) <= 90
    assert dec(report["margin_per_position"]) % dec(".01") == 0
    assert dec(report["equity_after_all_stops"]) >= dec("98.5")
    assert report["leverage"] == 1


def test_risk_minimum_and_costs_are_explanatory_failures_not_upward_rounding():
    tiny = risk_scenario({"capital": 1, "reserve": ".5", "min_margin": 1})
    assert not tiny["allowed"] and dec(tiny["margin_per_position"]) < 1
    expensive = risk_scenario({"slippage_bps": 500, "stop_distance_pct": ".001"})
    assert not expensive["allowed"] and dec(expensive["estimated_reward_per_position"]) < 0


@pytest.mark.parametrize(
    "patch",
    [
        {"capital": False},
        {"capital": "Infinity"},
        {"positions": 11},
        {"reserve": 5},
        {"risk_pct": ".02", "total_risk_pct": ".01"},
        {"margin_step": 0},
        {"leverage": 20},
    ],
)
def test_scenario_bad_inputs_cannot_change_to_leverage_or_invalid_budget(patch):
    with pytest.raises(ValueError):
        risk_scenario(patch)


def test_json_output_rejects_nonfinite_nested_floats():
    with pytest.raises(ValueError):
        finite_json({"rows": [{"bad": float("nan")}]})


def test_short_scenario_includes_price_cross_terms_instead_of_linear_cost_approximation():
    report = risk_scenario(
        {
            "capital": 100,
            "side": "short",
            "slippage_bps": 100,
            "stop_distance_pct": ".1",
            "fee_rate": ".001",
            "funding_hourly": 0,
        }
    )
    entry, stop_fill = dec(".99"), dec("1.111")
    expected = ((stop_fill - entry) + (entry + stop_fill) * dec(".001")) / entry
    actual = dec(report["estimated_loss_per_position"]) / dec(report["margin_per_position"])
    assert abs(actual - expected) < dec("1e-25")
    assert expected > dec(".1") + dec(".02") + dec(".002")
    assert dec(report["normalized_stop_fill"]) == stop_fill


def test_negative_short_target_is_an_explicit_scenario_blocker():
    report = risk_scenario({"side": "short", "stop_distance_pct": ".9", "reward_risk": 2})
    assert not report["allowed"] and "Цена целевого выхода неположительна" in report["blockers"]
