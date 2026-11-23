from dataclasses import replace

import pytest
from conftest import AT
from test_strategy import series

from walt_breakout.analysis import ClosedBarAnalysis
from walt_breakout.config import validate
from walt_breakout.models import Candle, dec
from walt_breakout.strategy import BreakoutStrategy
from walt_breakout.strategy_catalog import (
    EXTRA_STRATEGY_MODES,
    STRATEGY_MODES,
    get_strategy_catalog,
)
from walt_breakout.trading_settings import TradingSettingsStore


def bar(index, opening, close, *, high=None, low=None, volume=10):
    opening, close = dec(opening), dec(close)
    return Candle(
        "SOL",
        "5m",
        AT + index * 300_000,
        AT + (index + 1) * 300_000,
        opening,
        dec(high) if high is not None else max(opening, close) + dec(".2"),
        dec(low) if low is not None else min(opening, close) - dec(".2"),
        close,
        dec(volume),
    )


def mirror(rows):
    return [
        replace(
            row, open=200 - row.open, high=200 - row.low, low=200 - row.high, close=200 - row.close
        )
        for row in rows
    ]


def fixture_rows(mode):
    if mode == "donchian_breakout":
        return series()
    if mode == "volatility_squeeze":
        rows = [
            bar(n, 100, dec(100) + dec(".08") * (n % 2), high="100.48", low="99.6")
            for n in range(34)
        ]
        return rows + [bar(34, "100.08", "100.9", high="101.05", low="100.03", volume=30)]
    if mode == "ema_crossover":
        return [bar(n, 100, 100, high="100.4", low="99.6") for n in range(34)] + [
            bar(34, 100, "100.9", high=101, low="99.95", volume=30)
        ]
    if mode == "vwap_reclaim":
        rows = [
            bar(n, 100 + dec(n) * dec(".1") - dec(".05"), 100 + dec(n) * dec(".1"))
            for n in range(35)
        ]
        return rows + [
            bar(35, "103.4", "102.1", high="103.5", low=102, volume=8),
            bar(36, "102.1", "103.1", high="103.3", low=102, volume=30),
        ]
    if mode == "momentum_continuation":
        rows = [
            bar(n, 100 + dec(n) * dec(".03") - dec(".03"), 100 + dec(n) * dec(".03"))
            for n in range(32)
        ]
        return rows + [
            bar(32, "100.93", "101.13"),
            bar(33, "101.13", "101.43"),
            bar(34, "101.43", "101.93", volume=30),
        ]
    rows = [
        bar(n, 100, dec(100) + dec(".05") * (n % 2), high="100.45", low="99.6") for n in range(32)
    ]
    return rows + [
        bar(32, "100.05", 101, high="101.2", low="99.9", volume=20),
        bar(33, 101, "100.1", high="101.1", low="99.9", volume=30),
    ]


def seed(cfg, mode, side="long", interval="5m"):
    rows = fixture_rows(mode)
    natural = "short" if mode == "failed_breakout" else "long"
    if side != natural:
        rows = mirror(rows)
    if interval == "1m":
        rows = [
            replace(row, interval="1m", start_ms=AT + n * 60_000, end_ms=AT + (n + 1) * 60_000)
            for n, row in enumerate(rows)
        ]
    strategy = BreakoutStrategy(replace(cfg.strategy, mode=mode))
    if interval == "1m":
        end = rows[-1].end_ms // 300_000 * 300_000
        sign = dec(1) if side == "long" else dec(-1)
        for n in range(30):
            close = rows[-1].close - sign * dec(".1") * (30 - n)
            strategy.add(
                Candle(
                    "SOL",
                    "5m",
                    end - (30 - n) * 300_000,
                    end - (29 - n) * 300_000,
                    close - sign * dec(".03"),
                    close + dec(".2"),
                    close - dec(".2"),
                    close,
                    dec(10),
                ),
                evaluate=False,
            )
    for row in rows:
        strategy.add(row, evaluate=False)
    return strategy, rows


@pytest.mark.parametrize("mode", EXTRA_STRATEGY_MODES)
@pytest.mark.parametrize("side", ["long", "short"])
def test_every_selectable_extra_rule_has_a_real_long_and_short_decision(cfg, mode, side):
    strategy, rows = seed(cfg, mode, side)
    signal = strategy.evaluate("SOL", "5m", rows[-1].end_ms)
    assert signal is not None, mode
    assert signal.strategy == mode and signal.side == side and not signal.manual_only
    assert signal.quality >= 70 and len(signal.explanation) >= 3
    assert (
        signal.stop < signal.reference < signal.target
        if side == "long"
        else signal.target < signal.reference < signal.stop
    )


@pytest.mark.parametrize("mode", EXTRA_STRATEGY_MODES)
def test_volume_and_flat_body_are_required_for_every_extra_rule(cfg, mode):
    for change in ({"volume": dec(1)}, {"open": fixture_rows(mode)[-1].close}):
        strategy, rows = seed(cfg, mode, "short" if mode == "failed_breakout" else "long")
        key = ("SOL", "5m")
        strategy.history[key][-1] = replace(rows[-1], **change)
        assert strategy.evaluate("SOL", "5m", rows[-1].end_ms) is None


@pytest.mark.parametrize("mode", EXTRA_STRATEGY_MODES)
@pytest.mark.parametrize("side", ["long", "short"])
def test_one_minute_signals_need_a_fresh_closed_five_minute_context(cfg, mode, side):
    strategy, rows = seed(cfg, mode, side, "1m")
    current = strategy.evaluate("SOL", "1m", rows[-1].end_ms)
    assert current is not None, mode
    history = strategy.history[("SOL", "5m")]
    for index, row in enumerate(list(history)):
        history[index] = replace(row, start_ms=row.start_ms - 300_000, end_ms=row.end_ms - 300_000)
    assert strategy.evaluate("SOL", "1m", rows[-1].end_ms) is None


@pytest.mark.parametrize("mode", EXTRA_STRATEGY_MODES)
def test_future_bars_never_change_a_decision_at_an_earlier_cutoff(cfg, mode):
    side = "short" if mode == "failed_breakout" else "long"
    strategy, rows = seed(cfg, mode, side, "1m")
    cutoff = rows[-1].end_ms
    expected = strategy.evaluate("SOL", "1m", cutoff)
    last = rows[-1]
    strategy.add(
        replace(last, start_ms=cutoff, end_ms=cutoff + 60_000, volume=dec(10000)), evaluate=False
    )
    trend = strategy.history[("SOL", "5m")][-1]
    strategy.add(
        replace(trend, start_ms=trend.end_ms, end_ms=trend.end_ms + 300_000, volume=dec(10000)),
        evaluate=False,
    )
    assert strategy.evaluate("SOL", "1m", cutoff) == expected


@pytest.mark.parametrize("mode", EXTRA_STRATEGY_MODES)
def test_advanced_analysis_recognizes_plugin_rules_and_own_quality(cfg, mode):
    cfg = replace(
        cfg, strategy=replace(cfg.strategy, mode=mode), advanced=replace(cfg.advanced, enabled=True)
    )
    side = "short" if mode == "failed_breakout" else "long"
    strategy, rows = seed(cfg, mode, side)
    signal = strategy.evaluate("SOL", "5m", rows[-1].end_ms)
    assert signal is not None
    analysis = ClosedBarAnalysis(cfg, strategy)
    assert analysis.entry_blockers(signal) == []
    assert "advanced_quality" in analysis.entry_blockers(replace(signal, quality=0))


def test_catalog_and_server_validation_share_ids_without_changing_original_defaults(cfg, tmp_path):
    catalog = get_strategy_catalog()
    assert len(catalog) == len(STRATEGY_MODES) == 11
    assert [row["id"] for row in catalog] == list(STRATEGY_MODES)
    catalog[0]["parameters"]["lookback"] = 999
    assert get_strategy_catalog()[0]["parameters"]["lookback"] == 20
    store = TradingSettingsStore(tmp_path / "preferences.json")
    for mode in STRATEGY_MODES:
        validate(replace(cfg, strategy=replace(cfg.strategy, mode=mode)))
        assert store.save_policy({"strategy_mode": mode})["strategy_mode"] == mode
    assert cfg.strategy.mode == "breakout"
