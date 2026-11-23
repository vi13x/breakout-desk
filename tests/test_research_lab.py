import copy
import json
import threading
import time
from dataclasses import replace

import pytest
from conftest import AT

import walt_breakout.research_lab as lab_module
from walt_breakout.models import Candle, Signal, dec
from walt_breakout.research_lab import (
    ResearchLab,
    demo_candles,
    read_csv,
    run_backtest,
    run_research,
    validate_candles,
)
from walt_breakout.simulation import SimulationCancelled
from walt_breakout.strategy import BreakoutStrategy


def bars(count=120):
    return [
        Candle(
            "SOL",
            "1m",
            AT + n * 60_000,
            AT + (n + 1) * 60_000,
            dec(100),
            dec("100.3"),
            dec("99.7"),
            dec(100),
            dec(10),
        )
        for n in range(count)
    ]


def scripted(monkeypatch, signal_index=10, side="long"):
    class OneSignal(BreakoutStrategy):
        def add(self, candle, *, evaluate=True):
            super().add(candle, evaluate=False)
            if (
                evaluate
                and candle.interval == "1m"
                and candle.start_ms == AT + signal_index * 60_000
            ):
                return Signal(
                    "SOL",
                    side,
                    "1m",
                    candle.end_ms,
                    dec(100),
                    dec(99) if side == "long" else dec(101),
                    dec(103) if side == "long" else dec(97),
                    dec(100),
                    dec(1),
                )
            return None

    monkeypatch.setattr(lab_module, "BreakoutStrategy", OneSignal)


def test_accepts_actual_public_history_shape_and_exported_csv_without_reordering():
    rows = [
        {
            "time": row.start_ms // 1000,
            "open": str(row.open),
            "high": str(row.high),
            "low": str(row.low),
            "close": str(row.close),
            "volume": str(row.volume),
        }
        for row in bars(3)
    ]
    assert validate_candles("SOL", rows) == bars(3)
    text = "symbol,start_ms,open,high,low,close,volume\n" + "\n".join(
        f"SOL,{row.start_ms},100,100.3,99.7,100,10" for row in bars(3)
    )
    assert read_csv(text, "SOL") == bars(3)


@pytest.mark.parametrize(
    "change", ["gap", "duplicate", "reverse", "symbol", "negative", "misaligned"]
)
def test_invalid_history_is_rejected_without_fabricating_replacement_bars(change):
    rows = bars(4)
    if change == "gap":
        rows.pop(1)
    elif change == "duplicate":
        rows[1] = rows[0]
    elif change == "reverse":
        rows.reverse()
    elif change == "symbol":
        rows[1] = replace(rows[1], symbol="ETH")
    elif change == "negative":
        rows = [
            {
                "time": AT // 1000,
                "open": "-1",
                "high": "2",
                "low": "-1",
                "close": "1",
                "volume": "1",
            }
        ]
    else:
        rows = [
            {
                "time": AT // 1000 + 1,
                "open": "1",
                "high": "2",
                "low": "1",
                "close": "1",
                "volume": "1",
            }
        ]
    with pytest.raises(ValueError):
        validate_candles("SOL", rows)


def test_demo_is_seeded_labeled_by_caller_and_has_valid_minute_bars():
    first = demo_candles("BTC", 500, 10)
    assert first == demo_candles("BTC", 500, 10)
    assert first != demo_candles("BTC", 500, 11)
    assert validate_candles("BTC", first) == first


def test_signal_at_final_close_cannot_open_without_a_later_price(cfg, monkeypatch):
    scripted(monkeypatch)
    report = run_backtest(cfg, bars(11))
    assert not report["trades"] and report["pending_signals_at_end"] == 1


@pytest.mark.parametrize("side", ["long", "short"])
def test_next_open_execution_uses_no_preentry_extremes_and_stop_wins_both_touched(
    cfg, monkeypatch, side
):
    scripted(monkeypatch, side=side)
    rows = bars(13)
    rows[10] = replace(rows[10], high=dec(150), low=dec(1))
    rows[11] = replace(rows[11], high=dec(104), low=dec(96))
    report = run_backtest(cfg, rows)
    assert len(report["trades"]) == 1
    trade = report["trades"][0]
    assert trade["opened_ms"] == rows[11].start_ms
    assert trade["closed_ms"] == rows[11].end_ms
    assert trade["reason"] == "bar_stop_loss" and dec(trade["net_pnl"]) < 0
    assert dec(trade["entry_fee"]) > 0 and dec(trade["exit_fee"]) > 0
    assert dec(report["metrics"]["net_pnl"]) == dec(report["metrics"]["ending_equity"]) - 5


def test_price_gap_is_checked_against_original_signal_not_future_close(cfg, monkeypatch):
    scripted(monkeypatch)
    rows = bars(13)
    rows[11] = replace(rows[11], open=dec(102), high=dec(103))
    report = run_backtest(cfg, rows)
    assert not report["trades"] and report["skip_reasons"]["price_moved"] == 1


def test_research_ignores_real_stop_external_block_and_never_writes_trading_paths(cfg, monkeypatch):
    scripted(monkeypatch)
    cfg.kill_file.write_text("stop")
    (cfg.kill_file.parent / "ENTRY_PAUSE").write_text("pause")
    cfg = replace(cfg, external=replace(cfg.external, block_new_entries=True))
    before = copy.deepcopy(cfg)
    result = run_backtest(cfg, bars(20), initial_balance=100)
    assert result["metrics"]["trades"] == 1
    assert cfg == before and not cfg.state_path.exists() and not cfg.log_dir.exists()
    assert cfg.kill_file.read_text() == "stop"
    assert dec(result["initial_balance"]) == 100


def test_all_cost_components_are_reported_and_zero_cost_case_changes_net_result(cfg, monkeypatch):
    scripted(monkeypatch)
    charged = run_backtest(cfg, bars(30))
    free = run_backtest(
        cfg,
        bars(30),
        costs={"fee_rate": 0, "slippage_bps": 0, "funding_hourly": 0, "spread_bps": 0},
    )
    assert dec(charged["metrics"]["total_costs"]) > 0
    assert dec(free["metrics"]["total_costs"]) == 0
    assert dec(free["metrics"]["net_pnl"]) > dec(charged["metrics"]["net_pnl"])
    json.dumps(charged, allow_nan=False)


def test_cancellation_is_checked_between_candles(cfg):
    checks = []

    def cancelled():
        checks.append(1)
        return len(checks) > 3

    with pytest.raises(SimulationCancelled):
        run_backtest(cfg, bars(100), cancelled=cancelled)
    assert len(checks) == 4


def test_training_only_selection_never_ranks_by_validation(cfg, monkeypatch):
    calls = []

    def fake(_cfg, rows, **kwargs):
        parameters = kwargs["parameters"]
        lookback = parameters.get("lookback", 20)
        is_validation = kwargs.get("warmup_rows") is not None
        calls.append((lookback, is_validation))
        return {
            "metrics": {
                "trades": 1,
                "net_pnl": str(-lookback if is_validation else lookback),
                "max_drawdown_fraction": ".01",
            },
            "trades": [],
            "equity_curve": [],
        }

    monkeypatch.setattr(lab_module, "run_backtest", fake)
    result = run_research(
        cfg, {"symbol": "SOL", "mode": "breakout", "source": "csv", "optimize": True}, bars(120)
    )
    assert result["runs"][0]["selected_parameters"]["lookback"] == 25
    assert calls[-1] == (25, True)
    assert result["optimization"]["ranking_basis"] == "training_only"


def test_four_way_comparison_and_expanding_windows_never_overlap_training_future(cfg):
    result = run_research(
        cfg,
        {"symbol": "SOL", "source": "demo", "mode": "compare", "walk_forward_folds": 2},
        demo_candles("SOL", 180),
    )
    assert len(result["runs"]) == 4 and result["synthetic_data"]
    assert result["split"]["train_end_ms"] == result["split"]["validation_start_ms"]
    for run in result["runs"]:
        for window in run["walk_forward"]:
            assert window["train_end_ms"] == window["validation_start_ms"]


def wait(lab, ident):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        result = lab.snapshot(ident)
        if result["status"] in {"completed", "cancelled", "failed"}:
            return result
        time.sleep(0.005)
    raise AssertionError("Research worker did not stop")


def test_background_service_is_single_flight_cancellable_and_snapshot_is_a_copy(cfg, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def blocked(_cfg, _spec, _rows, **kwargs):
        entered.set()
        assert release.wait(3)
        if kwargs["cancelled"]():
            raise SimulationCancelled()
        return {"safe": True}

    monkeypatch.setattr(lab_module, "run_research", blocked)
    service = ResearchLab(cfg)
    ident = service.submit({"symbol": "SOL", "source": "demo"}, bars(120))
    try:
        assert entered.wait(2)
        with pytest.raises(ValueError, match="выполняется"):
            service.submit({"symbol": "SOL"}, bars(120))
        snapshot = service.snapshot(ident)
        snapshot["status"] = "changed"
        assert service.snapshot(ident)["status"] == "running"
        assert service.cancel(ident)["status"] == "cancelling"
        release.set()
        assert wait(service, ident)["status"] == "cancelled"
    finally:
        release.set()
        service.shutdown()


def test_real_background_result_persists_only_study_json_in_own_directory(cfg, tmp_path):
    directory = tmp_path / "studies"
    service = ResearchLab(cfg, directory)
    ident = service.submit(
        {"symbol": "SOL", "mode": "adaptive", "source": "demo"}, demo_candles("SOL", 120)
    )
    try:
        result = wait(service, ident)
        assert result["status"] == "completed", result["error"]
        assert (directory / f"{ident}.json").is_file()
        assert service.reports()[0]["id"] == ident
        assert "result" not in service.reports()[0]
        assert not cfg.state_path.exists()
        service.shutdown()
        with pytest.raises(ValueError, match="остановлена"):
            service.submit({"symbol": "SOL"}, bars(120))
    finally:
        service.shutdown()


def test_compare_selected_catalog_modes_is_bounded_and_uses_actual_plugins(cfg):
    selected = ["donchian_breakout", "ema_crossover"]
    result = run_research(
        cfg,
        {"symbol": "SOL", "mode": "compare", "source": "demo", "compare_modes": selected},
        demo_candles("SOL", 150),
    )
    assert [run["mode"] for run in result["runs"]] == selected
    for run in result["runs"]:
        assert run["training"]["mode"] == run["validation"]["mode"] == run["mode"]
    for invalid in ([], ["breakout"] * 2, ["not-a-strategy"], list(lab_module.MODES)[:5]):
        with pytest.raises(ValueError):
            run_research(
                cfg, {"symbol": "SOL", "mode": "compare", "compare_modes": invalid}, bars(120)
            )


def test_status_omits_large_results_and_reports_restore_after_restart(cfg, tmp_path):
    directory = tmp_path / "reports"
    service = ResearchLab(cfg, directory)
    try:
        ident = service.submit(
            {"symbol": "SOL", "mode": "ema_crossover", "source": "demo"}, demo_candles("SOL", 120)
        )
        finished = wait(service, ident)
        assert finished["status"] == "completed"
        compact = service.status()
        assert compact["id"] == ident and "result" not in compact and "cancel" not in compact
        (directory / ("a" * 32 + ".json")).write_text('{"runs":NaN}', encoding="utf-8")
        (directory / "other.json").write_text('{"secret":"not a study"}', encoding="utf-8")
        restored = ResearchLab(cfg, directory)
        try:
            assert len(restored.reports()) == 1
            assert restored.snapshot(ident)["result"] == finished["result"]
        finally:
            restored.shutdown()
    finally:
        service.shutdown()


def test_validation_split_inside_five_minute_bucket_keeps_past_context_without_a_gap(cfg):
    history = bars(181)
    result = run_backtest(cfg, history[126:], warmup_rows=history[:126])
    assert history[126].start_ms % 300_000 != 0
    assert result["warmup_bars"] == 0
    assert result["bars"] == 55
