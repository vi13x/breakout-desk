"""Read-only scenarios remain conservative and never invent missing market prices."""

import copy
import json
from decimal import Decimal

import pytest

from walt_breakout.portfolio_insights import (
    correlation_matrix,
    fresh_price,
    market_quality,
    portfolio_report,
)

AT = 1_800_000_000_000


def market(symbols=("BTC", "ETH"), price=100):
    return {
        "connection_status": "live",
        "stale": False,
        "catalog": [{"symbol": symbol, "available": True} for symbol in symbols],
        "tickers": {
            symbol: {
                "price": price,
                "updated_ms": AT,
                "change24h": 0,
                "funding": 0,
                "spread_bps": 1,
                "book_updated_ms": AT,
            }
            for symbol in symbols
        },
    }


def position(symbol="BTC", side="long", **patch):
    return {
        "symbol": symbol,
        "side": side,
        "quantity": ".02",
        "entry": "100",
        "margin": "2",
        "stop": "98" if side == "long" else "102",
        **patch,
    }


def risk(**patch):
    return {
        "capital_limit": "5",
        "per_trade_pct": ".005",
        "total_risk_pct": ".01",
        "fee_rate": ".0009",
        "slippage_bps": "10",
        "funding_hourly": ".0001",
        "max_hold_minutes": 60,
        **patch,
    }


def test_paper_cash_and_reserved_margin_are_not_added_twice():
    original = [position()]
    prices = market()
    before = copy.deepcopy((original, prices))
    result = portfolio_report(original, {"cash": "100", "equity": "99.9"}, prices, risk(), AT)
    assert result["book_equity"] == "99.9" and result["allocated_capital"] == "5"
    assert result["margin_total"] == "2" and result["risk_budget"] == "0.05"
    assert result["per_trade_budget"] == "0.025" and result["positions"] == 1
    assert (original, prices) == before
    json.dumps(result, allow_nan=False)


def test_long_short_gross_net_exposure_and_hhi_are_not_netting_away_risk():
    result = portfolio_report(
        [position(), position("ETH", "short")], {"cash": "5", "equity": "5"}, market(), risk(), AT
    )
    assert result["gross_notional"] == "4.00" and Decimal(result["net_notional"]) == 0
    assert Decimal(result["hhi"]) == Decimal(".5") and Decimal(result["effective_positions"]) == 2
    assert Decimal(result["estimated_stop_risk"]) > 0
    assert all(Decimal(row["linear_pnl"]) == 0 for row in result["shocks"])


def test_zero_slippage_and_fees_remain_zero_in_explicit_paper_assumptions():
    result = portfolio_report(
        [position()],
        {"cash": "5", "equity": "5"},
        market(),
        risk(fee_rate="0", slippage_bps="0", funding_hourly="0"),
        AT,
    )
    assert Decimal(result["estimated_stop_risk"]) == Decimal(".04")
    assert result["rows"][0]["cost_basis"] == "paper_assumptions"


def test_walt_allocated_budget_deducts_fresh_unrealized_losses_but_not_gains():
    row = position(quantity=".03", margin="3", stop="85")
    metadata = {
        "BTC": {"taker_fee_pct": ".0009", "price_slippage": ".01", "funding_rate_hourly": ".0001"}
    }
    lower = portfolio_report(
        [row],
        {"available": "2"},
        market(price=90),
        risk(capital_limit="100"),
        AT,
        mode="walt",
        contracts=metadata,
    )
    assert Decimal(lower["book_equity"]) == 5
    assert Decimal(lower["unrealized_losses_estimate"]) == Decimal(".3")
    assert Decimal(lower["allocated_capital"]) == Decimal("4.7")
    assert Decimal(lower["risk_budget"]) == Decimal(".047")
    higher = portfolio_report(
        [row],
        {"available": "2"},
        market(price=110),
        risk(capital_limit="100"),
        AT,
        mode="walt",
        contracts=metadata,
    )
    assert Decimal(higher["allocated_capital"]) == 5
    assert Decimal(higher["rows"][0]["pnl_estimate"]) == Decimal(".3")
    assert higher["rows"][0]["cost_basis"] == "venue_metadata"


def test_unknown_price_leaves_walt_allocation_and_pnl_unknown_instead_of_using_entry_as_mark():
    prices = market()
    prices["tickers"]["BTC"]["updated_ms"] = AT - 5001
    result = portfolio_report([position()], {"available": "3"}, prices, risk(), AT, mode="walt")
    assert result["rows"][0]["pnl_estimate"] is None
    assert result["rows"][0]["price"] is None
    assert result["rows"][0]["notional_basis"] == "entry_price"
    assert result["allocated_capital"] is None and result["risk_budget"] is None
    assert "assumed_costs:BTC" in result["issues"]


def test_missing_stop_exposes_unknown_risk_and_empty_portfolio_has_no_fake_concentration():
    result = portfolio_report(
        [position(stop=None)], {"cash": "5", "equity": "5"}, market(), risk(), AT
    )
    assert result["estimated_stop_risk"] is None and result["risk_utilization"] is None
    assert "unknown_stop_risk:BTC" in result["issues"]
    empty = portfolio_report([], {"cash": "5", "equity": "5"}, market(), risk(), AT)
    assert empty["hhi"] is None and empty["effective_positions"] is None
    assert empty["estimated_stop_risk"] == "0" and empty["gross_notional"] == "0"


def test_invalid_position_keeps_aggregate_risk_unknown_instead_of_disappearing():
    result = portfolio_report(
        [position(), position("ETH", quantity="invalid")],
        {"available": "3"},
        market(),
        risk(),
        AT,
        mode="walt",
    )
    assert result["input_positions"] == 2 and result["positions"] == 1
    assert result["exposure_complete"] is False
    assert result["estimated_stop_risk"] is None and result["risk_utilization"] is None
    assert result["book_equity"] is None and result["allocated_capital"] is None
    assert result["risk_budget"] is None and "invalid_position" in result["issues"]


def test_duplicate_symbol_positions_do_not_appear_as_diversified_assets():
    result = portfolio_report(
        [position(), position(side="short")], {"cash": "5", "equity": "5"}, market(), risk(), AT
    )
    assert result["exposure_complete"] is True
    assert Decimal(result["hhi"]) == 1 and Decimal(result["effective_positions"]) == 1
    assert Decimal(result["net_notional"]) == 0


@pytest.mark.parametrize(
    "change",
    [
        {"updated_ms": AT + 1},
        {"updated_ms": AT - 5001},
        {"price": "NaN"},
        {"price": 0},
        {"updated_ms": True},
    ],
)
def test_fresh_price_rejects_future_stale_and_non_numeric_quotes(change):
    prices = market()
    prices["tickers"]["BTC"].update(change)
    assert fresh_price(prices, "BTC", AT) is None


def test_fresh_price_ignores_invalid_catalog_rows_and_requires_supported_source():
    prices = market()
    prices["catalog"].insert(0, None)
    assert fresh_price(prices, "BTC", AT) == 100
    prices["catalog"][1]["available"] = False
    assert fresh_price(prices, "BTC", AT) is None


def test_quality_counts_source_states_per_market_and_deduplicates_catalog():
    symbols = ["fresh", "aging", "stale", "future", "missing", "unsupported"]
    prices = market(symbols)
    prices["catalog"].append(copy.deepcopy(prices["catalog"][0]))
    prices["tickers"]["aging"]["updated_ms"] = AT - 6000
    prices["tickers"]["stale"]["updated_ms"] = AT - 20000
    prices["tickers"]["future"]["updated_ms"] = AT + 1
    prices["tickers"]["missing"]["price"] = None
    prices["catalog"][-2]["available"] = False
    result = market_quality(prices, AT)
    assert result["total"] == 6
    assert result["counts"] == {name: 1 for name in symbols}
    assert len(result["gainers"]) == 1 and result["gainers"][0]["symbol"] == "fresh"
    assert all(row["price"] is None for row in result["rows"] if row["state"] != "fresh")


def test_quality_age_median_is_average_for_even_counts_and_books_need_their_own_timestamp():
    prices = market(["BTC", "ETH"])
    prices["tickers"]["BTC"].update(updated_ms=AT - 100, spread_bps=20, book_updated_ms=AT - 6000)
    prices["tickers"]["ETH"].update(updated_ms=AT - 500, spread_bps=5, book_updated_ms=AT)
    result = market_quality(prices, AT)
    assert result["median_age_ms"] == 300
    assert result["spread_watch"] == [{"symbol": "ETH", "spread_bps": "5"}]


def test_quality_p95_uses_nearest_rank_without_inventing_interpolated_quotes():
    names = [f"S{i}" for i in range(20)]
    prices = market(names)
    for i, symbol in enumerate(names):
        prices["tickers"][symbol]["updated_ms"] = AT - (i + 1) * 100
    result = market_quality(prices, AT)
    assert result["p95_age_ms"] == 1900 and result["median_age_ms"] == 1050


def history(returns, start=1_767_225_600, initial=100):
    close = Decimal(initial)
    rows = [{"time": start, "close": str(close)}]
    for i, value in enumerate(returns):
        close *= 1 + Decimal(str(value))
        rows.append({"time": start + (i + 1) * 60, "close": str(close)})
    return rows


def cell(result, left, right):
    return next(row for row in result["cells"] if row["left"] == left and row["right"] == right)


def test_correlations_use_aligned_returns_and_have_signed_symmetric_bounds():
    returns = [".01", "-.02", ".03", "-.01", ".04", "-.03"]
    same, opposite = history(returns), history([-Decimal(value) for value in returns])
    result = correlation_matrix(
        {"BTC": same, "ETH": copy.deepcopy(same), "SOL": opposite}, min_samples=3
    )
    assert abs(Decimal(cell(result, "BTC", "ETH")["correlation"]) - 1) < Decimal("1e-20")
    assert abs(Decimal(cell(result, "BTC", "SOL")["correlation"]) + 1) < Decimal("1e-20")
    assert cell(result, "SOL", "BTC")["correlation"] == cell(result, "BTC", "SOL")["correlation"]
    assert all(-1 <= Decimal(row["correlation"]) <= 1 for row in result["cells"])
    json.dumps(result, allow_nan=False)


def test_missing_minutes_do_not_create_returns_across_a_gap():
    values = [".01", ".02", "-.01", ".03", "-.02", ".01"]
    full, gapped = history(values), history(values)
    gapped.pop(3)
    result = correlation_matrix({"BTC": full, "ETH": gapped}, min_samples=3)
    assert cell(result, "BTC", "ETH")["samples"] == 4


def test_flat_returns_and_small_overlap_remain_unknown_not_zero_correlation():
    flat = history([0] * 5)
    moving = history([".01", ".02", "-.02", ".01", ".03"])
    result = correlation_matrix({"BTC": flat, "ETH": moving}, min_samples=3)
    assert cell(result, "BTC", "ETH")["correlation"] is None
    assert "zero_variance:BTC:ETH" in result["issues"]
    short = correlation_matrix({"BTC": moving[:3], "ETH": moving[:3]}, min_samples=3)
    assert cell(short, "BTC", "ETH")["correlation"] is None


def test_duplicate_minute_is_rejected_instead_of_changing_return_weights():
    rows = history([".01", ".02", "-.02"])
    with pytest.raises(ValueError, match="Повтор"):
        correlation_matrix({"BTC": rows + [rows[-1]], "ETH": rows}, min_samples=3)
