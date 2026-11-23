from dataclasses import replace

from conftest import AT

from walt_breakout.models import Candle, dec
from walt_breakout.replay import aggregate_5m
from walt_breakout.strategy import BreakoutStrategy


def series(interval="5m", side="long"):
    width = 300_000 if interval == "5m" else 60_000
    rows = []
    last = dec("100")
    sign = dec("1") if side == "long" else dec("-1")
    for n in range(42):
        close = last + sign * (dec("1.6") if n >= 40 else dec(".01"))
        rows.append(
            Candle(
                "SOL",
                interval,
                AT + n * width,
                AT + (n + 1) * width,
                last,
                max(last, close) + dec(".4"),
                min(last, close) - dec(".4"),
                close,
                dec("40") if n >= 40 else dec("10"),
            )
        )
        last = close
    return rows


def test_long_requires_second_closed_candle(cfg):
    strategy = BreakoutStrategy(cfg.strategy)
    rows = series()
    signals = [strategy.add(c) for c in rows]
    assert all(s is None for s in signals[:-1])
    assert signals[-1].side == "long"
    assert signals[-1].stop < signals[-1].reference < signals[-1].target


def test_short_confirmed(cfg):
    strategy = BreakoutStrategy(cfg.strategy)
    signals = [strategy.add(c) for c in series(side="short")]
    assert signals[-1].side == "short"
    assert signals[-1].target < signals[-1].reference < signals[-1].stop


def test_target_below_minimum_distance_is_rejected(cfg):
    strict = replace(cfg.strategy, min_target_distance_pct=dec("0.99"))
    strategy = BreakoutStrategy(strict)
    assert all(strategy.add(c) is None for c in series())


def test_wick_alone_is_not_breakout(cfg):
    strategy = BreakoutStrategy(cfg.strategy)
    rows = series()
    rows[-2] = replace(rows[-2], close=rows[-3].close)
    assert all(strategy.add(c) is None for c in rows)


def test_low_volume_rejected(cfg):
    strategy = BreakoutStrategy(cfg.strategy)
    rows = [replace(c, volume=dec("10")) for c in series()]
    assert all(strategy.add(c) is None for c in rows)


def test_duplicates_and_gap_reset(cfg):
    strategy = BreakoutStrategy(cfg.strategy)
    rows = series()
    for c in rows[:-1]:
        strategy.add(c)
    assert strategy.add(rows[-2]) is None
    gap = replace(rows[-1], start_ms=rows[-1].start_ms + 300_000, end_ms=rows[-1].end_ms + 300_000)
    assert strategy.add(gap) is None
    assert len(strategy.history[("SOL", "5m")]) == 1


def test_one_minute_needs_closed_five_minute_trend(cfg):
    strategy = BreakoutStrategy(cfg.strategy)
    assert all(strategy.add(c) is None for c in series("1m"))


def test_future_5m_candles_never_confirm_1m(cfg):
    strategy = BreakoutStrategy(cfg.strategy)
    for c in series("5m"):
        strategy.add(c, evaluate=False)
    # The 1m sequence is earlier; only <= signal-end 5m bars may be used.
    assert all(strategy.add(c) is None for c in series("1m"))


def test_bootstrap_never_generates_entries(cfg):
    strategy = BreakoutStrategy(cfg.strategy)
    assert all(strategy.add(c, evaluate=False) is None for c in series())


def test_1m_positive_with_current_closed_5m_trend(cfg):
    rows = []
    last = dec("100")
    for n in range(102):
        close = last + (dec("1.6") if n >= 100 else dec(".01"))
        rows.append(
            Candle(
                "SOL",
                "1m",
                AT + n * 60_000,
                AT + (n + 1) * 60_000,
                last,
                close + dec(".4"),
                last - dec(".4"),
                close,
                dec("40") if n >= 100 else dec("10"),
            )
        )
        last = close
    strategy = BreakoutStrategy(cfg.strategy)
    ordered = sorted(rows + aggregate_5m(rows), key=lambda c: (c.end_ms, c.interval != "5m"))
    signals = [strategy.add(c) for c in ordered]
    assert any(s is not None and s.interval == "1m" and s.side == "long" for s in signals)
