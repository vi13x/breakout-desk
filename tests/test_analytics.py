"""Research metrics over recorded, costed closes; no venue or account operations."""

import copy
import csv
import io
import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from walt_breakout.analytics import (
    MAX_ROWS,
    TradeAnalytics,
    analyse_execution_history,
    export_trades_csv,
    filter_trades,
    normalize_paper_events,
    safe_csv_cell,
)

START = 1_767_225_600_000


def trade(ident="1", *, pnl="1", gross=None, opened=None, closed=None, **patch):
    pnl = Decimal(pnl)
    gross = pnl + Decimal(".03") if gross is None else Decimal(gross)
    row = {
        "id": ident,
        "symbol": "SOL",
        "side": "long",
        "source": "paper",
        "profile": "pro",
        "strategy": "breakout",
        "reason": "take_profit",
        "opened_ms": START if opened is None else opened,
        "closed_ms": START + 60_000 if closed is None else closed,
        "entry": "100",
        "exit": str(100 + gross),
        "quantity": "1",
        "gross_pnl": str(gross),
        "net_pnl": str(pnl),
        "entry_fee": ".01",
        "exit_fee": ".01",
        "funding": ".01",
    }
    row.update(patch)
    return row


def test_empty_dashboard_has_no_invented_ratio_or_return_series():
    result = TradeAnalytics().analyse([])
    assert result["summary"]["trades"] == 0
    assert result["summary"]["profit_factor"] is None
    assert result["summary"]["win_rate_pct"] is None
    assert result["summary"]["expectancy"] is None
    assert result["summary"]["closing_equity"] == "5"
    assert not result["equity_curve"] and not result["daily"] and not result["monthly"]
    assert not result["unrealized_pnl_included"]
    json.dumps(result, allow_nan=False)


def test_net_metrics_include_fees_carry_and_break_even_without_rounding_source():
    rows = [trade("1", pnl="2"), trade("2", pnl="-1"), trade("3", pnl="0")]
    original = copy.deepcopy(rows)
    result = TradeAnalytics().analyse(rows)
    summary = result["summary"]
    assert (summary["wins"], summary["losses"], summary["breakeven"]) == (1, 1, 1)
    assert summary["net_pnl"] == "1" and summary["gross_pnl"] == "1.09"
    assert summary["known_fees"] == "0.06"
    assert summary["known_funding"] == "0.03" and summary["total_costs"] == "0.09"
    assert summary["profit_factor"] == "2" and summary["payoff_ratio"] == "2"
    assert summary["average_win"] == "2" and summary["average_loss"] == "1"
    assert Decimal(summary["expectancy"]).quantize(Decimal("1e-24")) == (Decimal(1) / 3).quantize(
        Decimal("1e-24")
    )
    assert summary["median_pnl"] == "0"
    assert summary["cost_breakdown_complete"] and summary["cost_mismatch_trades"] == 0
    assert rows == original
    json.dumps(result, allow_nan=False)


def test_closed_equity_drawdown_is_sorted_and_cost_adjusted():
    rows = [
        trade(str(n), pnl=value, closed=START + n * 60_000)
        for n, value in enumerate(("2", "-1", "-2", "1"), 1)
    ]
    result = TradeAnalytics().analyse(list(reversed(rows)))
    assert [point["equity"] for point in result["equity_curve"]] == ["7", "6", "4", "5"]
    assert result["summary"]["max_drawdown"] == "3"
    assert Decimal(result["summary"]["max_drawdown_pct"]).quantize(Decimal("1e-20")) == (
        Decimal(3) / 7 * 100
    ).quantize(Decimal("1e-20"))
    assert result["summary"]["return_pct"] == "0"
    assert result["summary"]["max_loss_streak"] == 2


def test_streaks_reset_on_break_even_and_payoff_undefined_without_losers():
    values = ("1", "1", "0", "1", "-1", "-1", "-1", "0", "-1")
    rows = [
        trade(str(n), pnl=value, closed=START + n * 60_000) for n, value in enumerate(values, 1)
    ]
    result = TradeAnalytics().analyse(rows)["summary"]
    assert result["max_win_streak"] == 2 and result["max_loss_streak"] == 3
    winner = TradeAnalytics().analyse([trade()])["summary"]
    assert winner["profit_factor"] is None and winner["payoff_ratio"] is None


def test_negative_equity_and_zero_initial_do_not_invent_percentage_denominators():
    result = TradeAnalytics().analyse([trade(pnl="-10")], initial_equity="0")
    assert result["summary"]["closing_equity"] == "-10"
    assert result["summary"]["return_pct"] is None
    assert result["summary"]["max_drawdown"] == "10"
    assert result["summary"]["max_drawdown_pct"] is None


def test_day_month_groups_use_utc_and_keep_period_opening_equity():
    january = int(datetime(2026, 1, 31, 23, 59, tzinfo=UTC).timestamp() * 1000)
    february = january + 120_000
    rows = [
        trade("1", opened=january - 60_000, closed=january, pnl="1"),
        trade(
            "2",
            opened=february - 60_000,
            closed=february,
            pnl="-2",
            side="short",
            exit="101.97",
            strategy="range_reversal",
            symbol="ETH",
        ),
    ]
    result = TradeAnalytics().analyse(rows)
    assert [period["period"] for period in result["monthly"]] == ["2026-01", "2026-02"]
    assert result["monthly"][1]["opening_equity"] == "6"
    assert result["monthly"][1]["closing_equity"] == "4"
    assert {row["key"] for row in result["by_symbol"]} == {"ETH", "SOL"}
    assert {row["key"] for row in result["by_side"]} == {"long", "short"}
    assert {row["key"] for row in result["by_hour"]} == {"00", "23"}


def test_duration_buckets_are_half_open_and_medians_are_valid():
    minutes = (0, 5, 15, 60, 240)
    rows = [trade(str(n), closed=START + value * 60_000) for n, value in enumerate(minutes)]
    result = TradeAnalytics().analyse(rows)
    assert [row["trades"] for row in result["hold_distribution"]] == [1, 1, 1, 1, 1]
    assert result["summary"]["median_hold_minutes"] == "15"
    assert result["summary"]["exposure_minutes"] == "320"


def test_missing_cost_breakdown_keeps_real_net_pnl_and_reports_unknown_fields():
    row = trade()
    del row["entry_fee"], row["exit_fee"], row["funding"]
    result = TradeAnalytics().analyse([row])
    assert result["summary"]["net_pnl"] == "1"
    assert result["summary"]["unknown_cost_trades"] == 1
    assert not result["summary"]["cost_breakdown_complete"]
    assert result["trades"][0]["fees"] is None
    assert result["summary"]["total_costs"] == "0.03"


def test_reported_cost_discrepancies_remain_visible_without_rewriting_net_pnl():
    result = TradeAnalytics().analyse([trade(entry_fee=".5", exit="103")])
    assert result["summary"]["cost_mismatch_trades"] == 1
    assert result["summary"]["gross_mismatch_trades"] == 1
    assert result["summary"]["net_pnl"] == "1"


@pytest.mark.parametrize(
    "patch",
    [
        {"net_pnl": "NaN"},
        {"quantity": "-1"},
        {"entry": True},
        {"closed_ms": -1},
        {"side": []},
        {"opened_ms": START + 120_000},
        {"id": False},
        {"entry_fee": "-1"},
        {"net_pnl": "1e-1000000000"},
    ],
)
def test_invalid_rows_are_flagged_without_echoing_arbitrary_payloads(patch):
    row = trade(**patch)
    row["confirmationToken"] = "private-test-token"
    result = TradeAnalytics().analyse([row])
    assert result["counts"]["invalid"] == 1 and result["summary"]["trades"] == 0
    assert "private-test-token" not in json.dumps(result)


def test_duplicate_ids_are_deduplicated_and_input_is_bounded():
    rows = [trade("1"), trade("1"), *[trade(str(n)) for n in range(2, MAX_ROWS + 2)]]
    result = TradeAnalytics().analyse(rows)
    assert result["counts"]["input"] == MAX_ROWS and result["counts"]["truncated"]
    assert result["counts"]["duplicates"] == 1
    assert result["summary"]["trades"] == MAX_ROWS - 1


def test_filters_support_inclusive_utc_dates_and_exact_sources_sides_symbols():
    rows = [
        trade("first"),
        trade("second", symbol="ETH", side="short", exit="98.97"),
        trade("third", opened=START + 86_400_000, closed=START + 86_460_000),
    ]
    filters = {
        "date_from": "2026-01-01",
        "date_to": "2026-01-01",
        "symbols": ["ETH"],
        "side": "short",
        "profile": "pro",
        "source": "paper",
        "search": "SECOND",
    }
    selected = filter_trades(rows, filters)
    assert [row["id"] for row in selected] == ["second"]
    result = TradeAnalytics().analyse(rows, filters=filters)
    assert result["counts"]["filtered"] == 2
    assert result["equity_basis"] == "initial_equity_plus_selected_closed_pnl"


@pytest.mark.parametrize(
    "filters",
    [
        {"date_from": "2026-02-01", "date_to": "2026-01-01"},
        {"date_to": "tomorrow"},
        {"sides": ["buy"]},
        {"from_ms": True},
        {"min_net_pnl": 2, "max_net_pnl": 1},
        {"unknown": 1},
        {"symbols": {}},
    ],
)
def test_invalid_filters_do_not_silently_change_scope(filters):
    with pytest.raises(ValueError):
        filter_trades([trade()], filters)


def event(ident, stamp, payload):
    return {"id": ident, "time_ms": stamp, "event": payload}


def test_normalizer_pairs_actual_paper_schema_and_signal_metadata_without_leaking_payload():
    signal = {
        "symbol": "SOL",
        "interval": "1m",
        "end_ms": START,
        "side": "long",
        "strategy": "trend_pullback",
    }
    opened = {
        "type": "paper_open",
        "symbol": "SOL",
        "side": "long",
        "entry": "100",
        "quantity": "1",
        "signal": f"SOL:1m:{START}:long:trend_pullback:auto",
    }
    close = {"type": "paper_close", **trade()}
    rows = [
        event(3, START + 60_000, close),
        event(1, START, {"type": "signal", "signal": signal}),
        event(2, START, opened),
    ]
    rows[0]["event"]["confirmationToken"] = "secret-test-value"
    normalized = normalize_paper_events(rows, profile="pro")
    result = normalized["trades"][0]
    # Explicit strategy on the close wins; remove it to exercise open/signal association below.
    assert result["strategy"] == "breakout"
    del close["strategy"]
    result = normalize_paper_events(rows, profile="pro")["trades"][0]
    assert result["id"] == "paper:pro:3" and result["strategy"] == "trend_pullback"
    assert normalized["counts"]["orphan_closes"] == 0
    assert "secret-test-value" not in json.dumps(normalized)
    assert "signal" not in result


def test_orphan_complete_close_is_measurable_but_not_given_a_fake_strategy():
    close = {"type": "paper_close", **trade()}
    del close["strategy"]
    result = normalize_paper_events([event(1, START + 60_000, close)])
    assert result["trades"][0]["strategy"] == "unknown"
    assert result["counts"]["orphan_closes"] == 1


def test_event_duplicates_and_anonymous_tuple_ids_are_stable_across_read_order():
    close = {"type": "paper_close", **trade()}
    row = event(0, START + 60_000, close)
    result = normalize_paper_events([row, copy.deepcopy(row)])
    assert len(result["trades"]) == 1 and result["counts"]["duplicates"] == 1
    assert result["trades"][0]["id"] == "paper:paper:0"
    anonymous = [(START + 60_000, close)]
    assert (
        normalize_paper_events(anonymous)["trades"] == normalize_paper_events(anonymous)["trades"]
    )


def test_event_wrapper_seconds_supported_invalid_event_counts_not_silently_reset():
    close = {"type": "paper_close", **trade()}
    valid = {"time": (START + 60_000) / 1000, "event": close}
    result = normalize_paper_events([valid, {"time": "secret"}, None])
    assert result["counts"]["closed"] == 1 and result["counts"]["invalid"] == 2
    assert "secret" not in json.dumps(result)


def test_walt_execution_records_never_become_fake_realized_pnl():
    history = [
        {
            "id": "1",
            "state": "confirmed",
            "kind": "open",
            "created_ms": START,
            "confirmed_ms": START + 500,
            "net_pnl": "10000",
            "confirmationToken": "secret",
        },
        {"id": "2", "state": "uncertain", "kind": "close", "created_ms": START},
        {"id": "1", "state": "confirmed"},
    ]
    result = analyse_execution_history(history)
    assert result["operations"] == 2 and result["realized_pnl"] is None
    assert result["unmeasurable_realized_pnl"] == 2
    assert result["statuses"] == {"confirmed": 1, "uncertain": 1}
    assert result["mean_confirmation_ms"] == "500" and result["latency_samples"] == 1
    assert "secret" not in json.dumps(result)


def test_csv_has_excel_bom_costed_values_and_escaped_personal_notes():
    journal = {"1": {"notes": '=HYPERLINK("https://example.test")', "tags": ["разбор", "trend"]}}
    text = export_trades_csv([trade(pnl="-1")], journal)
    assert text.startswith("\ufeff")
    rows = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))
    assert rows[0]["net_pnl"] == "-1" and rows[0]["total_costs"] == "0.03"
    assert rows[0]["notes"].startswith("'=") and rows[0]["tags"] == "разбор | trend"


@pytest.mark.parametrize("value", ["=SUM(1,2)", " +cmd", "@A1", "\t=cmd", "-HYPERLINK()"])
def test_csv_dangerous_text_is_plain_text(value):
    assert safe_csv_cell(value).startswith("'")


def test_csv_numeric_negatives_remain_numbers_and_secret_keys_are_absent():
    row = trade()
    row["access_token"] = "secret-access"
    text = export_trades_csv([row], include_bom=False)
    assert "secret-access" not in text and safe_csv_cell("-12.50") == "-12.50"
    assert text.startswith("id,profile,")


def test_manual_ticket_open_metadata_and_known_entry_fee_survive_pairing():
    opened = {
        "type": "paper_open",
        "symbol": "SOL",
        "side": "long",
        "strategy": "manual_ticket",
        "signal": "ticket-approved:opaque-local-id",
        "entry_fee": ".01",
    }
    close = {"type": "paper_close", **trade()}
    del close["strategy"], close["entry_fee"]
    result = normalize_paper_events([event(1, START, opened), event(2, START + 60_000, close)])
    assert result["trades"][0]["strategy"] == "manual_ticket"
    assert result["trades"][0]["entry_fee"] == "0.01"
    assert result["trades"][0]["costs_known"]
    assert "opaque-local-id" not in json.dumps(result)


def test_local_precision_preserves_tiny_trade_beside_large_pnl_without_global_mutation():
    from decimal import getcontext

    previous = getcontext().prec
    rows = [trade("large", pnl="100000000000000000000"), trade("tiny", pnl=".00000000000000000001")]
    result = TradeAnalytics().analyse(rows)
    assert result["summary"]["net_pnl"] == "100000000000000000000.00000000000000000001"
    assert getcontext().prec == previous
