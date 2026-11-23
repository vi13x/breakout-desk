"""Closed-bar decisions and the explicit manual lane, using synthetic local candles."""

import copy
from dataclasses import replace

import pytest
from conftest import AT
from test_strategy import series

from walt_breakout.analysis import ClosedBarAnalysis
from walt_breakout.engine import Engine
from walt_breakout.models import Candle, Quote, dec, jsonable
from walt_breakout.store import Store
from walt_breakout.strategy import BreakoutStrategy


def bar(n, opening, high, low, close, volume=10):
    return Candle(
        "SOL",
        "5m",
        AT + n * 300_000,
        AT + (n + 1) * 300_000,
        *map(dec, (opening, high, low, close, volume)),
    )


def mirrored(rows):
    return [
        replace(c, open=200 - c.open, high=200 - c.low, low=200 - c.high, close=200 - c.close)
        for c in rows
    ]


def pullback_rows():
    rows, last = [], dec(100)
    for n in range(40):
        close = last + dec(".2")
        rows.append(bar(n, last, close + dec(".2"), last - dec(".2"), close))
        last = close
    return rows + [
        bar(40, "108", "108.05", "107.3", "107.45", 8),
        bar(41, "107.45", "108.25", "107.4", "108.2", 20),
    ]


def range_rows():
    # Overlapping candles form a broad range. The final selloff has low
    # path efficiency and an extreme rolling RSI before rejection/reclaim.
    closes = [dec(100) + dec(".6") * (n % 2) for n in range(26)] + list(
        map(
            dec,
            [
                "101.5",
                "101",
                "101.4",
                "100.4",
                "100.8",
                "99.8",
                "100.2",
                "99.2",
                "99.6",
                "98.6",
                "99",
                "98",
                "98.4",
                "97.4",
            ],
        )
    )
    rows = [bar(n, c - dec(".1"), c + 1, c - 1, c) for n, c in enumerate(closes)]
    return rows + [
        bar(40, "96.5", "97.4", "96.2", "97.3", 10),
        bar(41, "97.3", "97.9", "97.2", "97.8", 20),
    ]


def seeded(cfg, mode, rows):
    strategy = BreakoutStrategy(replace(cfg.strategy, mode=mode))
    for candle in rows:
        strategy.add(candle, evaluate=False)
    return strategy


@pytest.mark.parametrize(
    "mode,source", [("trend_pullback", pullback_rows), ("range_reversal", range_rows)]
)
@pytest.mark.parametrize("side", ["long", "short"])
def test_new_strategies_confirm_both_directions_with_explainable_protection(
    cfg, mode, source, side
):
    rows = source() if side == "long" else mirrored(source())
    strategy = seeded(cfg, mode, rows)
    signal = strategy.evaluate("SOL", "5m", rows[-1].end_ms)
    assert signal is not None and signal.side == side and signal.strategy == mode
    assert signal.manual_only is False and 70 <= signal.quality <= 100
    assert len(signal.explanation) >= 3
    assert (
        (signal.stop < signal.reference < signal.target)
        if side == "long"
        else (signal.target < signal.reference < signal.stop)
    )
    assert strategy.evaluate("SOL", "5m", rows[-2].end_ms) is None


@pytest.mark.parametrize(
    "source,expected,regime",
    [
        (pullback_rows, "trend_pullback", "trend"),
        (range_rows, "range_reversal", "range"),
        (series, "breakout", "transition"),
    ],
)
def test_adaptive_selects_a_regime_appropriate_rule(cfg, source, expected, regime):
    rows = source()
    strategy = seeded(cfg, "adaptive", rows)
    assert strategy.regime("SOL", "5m", rows[-1].end_ms) == regime
    assert strategy.evaluate("SOL", "5m", rows[-1].end_ms).strategy == expected


def test_adaptive_requires_two_closed_bars_for_a_range_to_trend_breakout(cfg):
    rows = []
    for n in range(40):
        close = dec(100) + dec(".6") * (n % 2)
        rows.append(bar(n, close - dec(".1"), close + dec(".4"), close - dec(".4"), close))
    rows += [
        bar(40, "100.6", "102.9", "100.2", "102.5", 40),
        bar(41, "102.5", "104.5", "102.1", "104.1", 40),
    ]
    strategy = seeded(cfg, "adaptive", rows)
    assert strategy.regime("SOL", "5m", rows[-1].end_ms) == "range"
    assert strategy.evaluate("SOL", "5m", rows[-2].end_ms) is None
    assert strategy.evaluate("SOL", "5m", rows[-1].end_ms).strategy == "breakout"


@pytest.mark.parametrize(
    "mode,source", [("trend_pullback", pullback_rows), ("range_reversal", range_rows)]
)
def test_confirmation_volume_and_no_lookahead_are_required(cfg, mode, source):
    rows = source()
    strategy = seeded(cfg, mode, rows)
    expected = strategy.evaluate("SOL", "5m", rows[-1].end_ms)
    future = replace(
        rows[-1],
        start_ms=rows[-1].end_ms,
        end_ms=rows[-1].end_ms + 300_000,
        close=dec(1),
        low=dec(".5"),
    )
    strategy.add(future, evaluate=False)
    assert strategy.evaluate("SOL", "5m", rows[-1].end_ms) == expected
    weak = rows[:-1] + [replace(rows[-1], volume=dec(1))]
    assert seeded(cfg, mode, weak).evaluate("SOL", "5m", weak[-1].end_ms) is None


def test_range_reversal_is_rejected_in_trending_regime(cfg):
    rows = pullback_rows()
    strategy = seeded(cfg, "range_reversal", rows)
    assert strategy.regime("SOL", "5m", rows[-1].end_ms) == "trend"
    assert strategy.evaluate("SOL", "5m", rows[-1].end_ms) is None


def test_pullback_needs_a_closed_aligned_higher_timeframe(cfg):
    rows = [
        replace(c, interval="1m", start_ms=AT + n * 60_000, end_ms=AT + (n + 1) * 60_000)
        for n, c in enumerate(pullback_rows())
    ]
    strategy = seeded(cfg, "trend_pullback", rows)
    end = rows[-1].end_ms
    assert strategy.evaluate("SOL", "1m", end) is None
    higher = pullback_rows()
    shift = end - end % 300_000 - higher[-1].end_ms
    for c in higher:
        strategy.add(
            replace(c, start_ms=c.start_ms + shift, end_ms=c.end_ms + shift), evaluate=False
        )
    assert strategy.evaluate("SOL", "1m", end).strategy == "trend_pullback"
    # Build a fresh strategy with an opposite higher direction.
    opposite = seeded(cfg, "trend_pullback", rows)
    for c in mirrored(higher):
        opposite.add(
            replace(c, start_ms=c.start_ms + shift, end_ms=c.end_ms + shift), evaluate=False
        )
    assert opposite.evaluate("SOL", "1m", end) is None


@pytest.mark.parametrize(
    "mode,source", [("trend_pullback", pullback_rows), ("range_reversal", range_rows)]
)
def test_diagnostics_use_selected_confirmation_and_cache_the_decision(
    cfg, account, monkeypatch, mode, source
):
    cfg = replace(cfg, strategy=replace(cfg.strategy, mode=mode))
    rows = source()
    strategy = seeded(cfg, mode, rows)
    calls = {"decisions": 0, "regimes": 0}
    evaluate, regime = strategy.evaluate, strategy.regime

    def counted_evaluate(*args):
        calls["decisions"] += 1
        return evaluate(*args)

    def counted_regime(*args):
        calls["regimes"] += 1
        return regime(*args)

    monkeypatch.setattr(strategy, "evaluate", counted_evaluate)
    monkeypatch.setattr(strategy, "regime", counted_regime)
    analysis = ClosedBarAnalysis(cfg, strategy)
    at = rows[-1].end_ms + cfg.feed.candle_grace_ms
    first = analysis.snapshot(at, {}, health={"connected": True}, account=account)
    frame = first["symbols"]["SOL"]["timeframes"]["5m"]
    assert frame["signal_confirmed"] and frame["entry_setup_ready"]
    assert frame["strategy"] == mode and not frame["baseline_blockers"]
    assert frame["decision_quality"] >= 70 and frame["decision_explanation"]
    counts, computations = dict(calls), analysis.compute_count
    analysis.snapshot(at + 1_000, {}, health={"connected": True}, account=account)
    assert calls == counts and analysis.compute_count == computations


def test_range_filters_do_not_apply_contradictory_momentum_trend_rules(cfg):
    cfg = replace(
        cfg,
        strategy=replace(cfg.strategy, mode="range_reversal"),
        advanced=replace(cfg.advanced, enabled=True, min_score=65),
    )
    rows = range_rows()
    strategy = seeded(cfg, "range_reversal", rows)
    signal = strategy.evaluate("SOL", "5m", rows[-1].end_ms)
    assert ClosedBarAnalysis(cfg, strategy).entry_blockers(signal) == []
    cfg = replace(cfg, advanced=replace(cfg.advanced, min_score=95))
    assert ClosedBarAnalysis(cfg, strategy).entry_blockers(signal) == ["advanced_quality"]


@pytest.fixture
def manual_desk(cfg, account):
    events = []
    store = Store(cfg.state_path, cfg.state_identity, account)
    engine = Engine(cfg, store, events.append)
    engine.ready = True
    rows = series()[:-1]  # First breakout close, without the second close.
    for c in rows[:-1]:
        engine.on_candle(c, c.end_ms + cfg.feed.candle_grace_ms, historical=True)
    at = rows[-1].end_ms + cfg.feed.candle_grace_ms
    engine.on_candle(rows[-1], at)
    signal = next(event["signal"] for event in events if event["type"] == "manual_candidate")
    quote = Quote("SOL", at, signal.reference - dec(".005"), signal.reference + dec(".005"))
    try:
        yield engine, store, events, signal, quote, at
    finally:
        store.close()


def test_speculative_ideas_never_reach_automatic_execution(manual_desk):
    engine, store, events, signal, _, at = manual_desk
    assert signal.manual_only and signal.quality < 70
    assert not engine.account.positions and not store.seen(signal.key)
    engine.on_signal(signal, at)
    assert not engine.account.positions and not store.seen(signal.key)
    assert [e["type"] for e in events] == ["manual_candidate"]


def test_manual_preview_is_readonly_and_owner_click_is_atomic_once(manual_desk):
    engine, store, events, signal, quote, at = manual_desk
    before = jsonable(engine.account)
    preview = engine.preview_manual(signal, quote, at, health={"connected": True})
    assert jsonable(engine.account) == before and jsonable(store.load()) == before
    assert not engine.quotes and [e["type"] for e in events] == ["manual_candidate"]
    with pytest.raises(ValueError, match="Размер вырос"):
        engine.open_manual(signal, quote, at, "too-large", preview.quantity / 2)
    assert jsonable(engine.account) == before and not store.seen("manual-approved:too-large")
    result = engine.open_manual(signal, quote, at, "click-1", preview.quantity)
    assert result["ok"] and engine.account.positions["SOL"].quantity == preview.quantity
    assert store.seen("manual-approved:click-1") and events[-1]["manual_approved"]
    persisted = copy.deepcopy(jsonable(store.load()))
    with pytest.raises(ValueError, match="уже использовано"):
        engine.open_manual(signal, quote, at, "click-1", preview.quantity)
    assert jsonable(store.load()) == persisted


@pytest.mark.parametrize(
    "case",
    [
        "disconnected",
        "unavailable",
        "paused",
        "stale_quote",
        "expired",
        "new_bar",
        "wrong_symbol",
        "drift",
    ],
)
def test_manual_preview_rechecks_readiness_freshness_and_original_bar(manual_desk, case):
    engine, _, _, signal, quote, at = manual_desk
    health = {"connected": True}
    if case == "disconnected":
        health["connected"] = False
    elif case == "unavailable":
        health["unavailable_symbols"] = {"SOL": "history_gap"}
    elif case == "paused":
        health["entries_paused"] = True
    elif case == "stale_quote":
        quote = replace(quote, timestamp_ms=at - engine.config.feed.max_quote_age_ms - 1)
    elif case == "expired":
        at = signal.end_ms + engine.config.feed.max_signal_age_ms + 1
    elif case == "new_bar":
        old = engine.strategy.history[("SOL", "5m")][-1]
        engine.strategy.add(
            replace(old, start_ms=old.end_ms, end_ms=old.end_ms + 300_000), evaluate=False
        )
    elif case == "wrong_symbol":
        quote = replace(quote, symbol="ETH")
    elif case == "drift":
        quote = replace(quote, bid=quote.bid * dec("1.01"), ask=quote.ask * dec("1.01"))
    before = jsonable(engine.account)
    with pytest.raises(ValueError):
        engine.preview_manual(signal, quote, at, health)
    assert jsonable(engine.account) == before


def test_manual_preview_honors_stop_and_pause_files(manual_desk):
    engine, _, _, signal, quote, at = manual_desk
    pause = engine.config.kill_file.parent / "ENTRY_PAUSE"
    pause.write_text("paused", encoding="utf-8")
    with pytest.raises(ValueError, match="паузе"):
        engine.preview_manual(signal, quote, at)
