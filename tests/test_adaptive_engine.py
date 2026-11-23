"""Adaptive selection reuses closed-candle rules and abstains under conflict."""

import copy
from dataclasses import replace
from decimal import Decimal

import pytest
from test_decision_strategies import mirrored, pullback_rows, range_rows

from walt_breakout import adaptive_engine
from walt_breakout.adaptive_engine import CANDIDATE_MODES, FAMILIES, evaluate_adaptive
from walt_breakout.analysis import ClosedBarAnalysis
from walt_breakout.strategy import BreakoutStrategy


def seed(cfg, source=pullback_rows, short=False):
    rows = source()
    if short:
        rows = mirrored(rows)
    owner = BreakoutStrategy(replace(cfg.strategy, mode="auto_adaptive"))
    for candle in rows:
        owner.add(candle, evaluate=False)
    return owner, rows


def candidate(owner, rows, mode, side="long", quality=90, ratio="2.5", manual=False):
    reference = rows[-1].close
    sign = Decimal(1) if side == "long" else Decimal(-1)
    return owner._make_signal(
        "SOL",
        side,
        "5m",
        rows[-1],
        reference - sign,
        reference + sign * Decimal(ratio),
        reference,
        Decimal(1),
        mode,
        quality,
        ("Original rule explanation",),
        manual_only=manual,
    )


@pytest.mark.parametrize(
    "source,expected", [(pullback_rows, "trend_pullback"), (range_rows, "range_reversal")]
)
@pytest.mark.parametrize("short", [False, True])
def test_actual_rules_keep_decimal_levels_and_explanations(cfg, source, expected, short):
    owner, rows = seed(cfg, source, short)
    before = copy.deepcopy(dict(owner.history))
    original = BreakoutStrategy(replace(cfg.strategy, mode=expected))
    original.history, original.revision = owner.history, owner.revision
    baseline = original.evaluate("SOL", "5m", rows[-1].end_ms)
    result = evaluate_adaptive(owner, "SOL", "5m", rows[-1].end_ms)
    assert result.status == "selected" and result.signal.strategy == expected
    assert result.signal.side == ("short" if short else "long")
    assert result.signal.quality >= 65 and not result.signal.manual_only
    for name in ("reference", "stop", "target", "atr", "level", "quality"):
        assert getattr(result.signal, name) == getattr(baseline, name)
    assert result.signal.explanation[:2] == ("adaptive:auto_adaptive", f"scenario:{expected}")
    assert all(reason in result.signal.explanation for reason in baseline.explanation)
    assert dict(owner.history) == before and owner.config.mode == "auto_adaptive"


@pytest.mark.parametrize(
    "regime,families",
    [
        ("trend", {"trend", "breakout"}),
        ("range", {"reversal", "breakout"}),
        ("transition", {"breakout"}),
    ],
)
def test_regime_restricts_candidates_without_softening_existing_rules(
    cfg, monkeypatch, regime, families
):
    owner, rows = seed(cfg)
    owner.regime = lambda *args: regime
    called = []
    monkeypatch.setattr(adaptive_engine, "_rule", lambda owner, mode, *args: called.append(mode))
    result = evaluate_adaptive(owner, "SOL", "5m", rows[-1].end_ms)
    assert result.status == "no_qualified_scenario"
    assert set(called) == {mode for family in families for mode in FAMILIES[family]}
    assert len(CANDIDATE_MODES) == len(set(CANDIDATE_MODES)) == 9


def test_four_correlated_trend_candidates_have_one_family_vote_not_four(cfg, monkeypatch):
    owner, rows = seed(cfg)
    owner.regime = lambda *args: "trend"
    candidates = {mode: candidate(owner, rows, mode, quality=90) for mode in FAMILIES["trend"]}
    candidates["breakout"] = candidate(owner, rows, "breakout", "short", 92)
    monkeypatch.setattr(adaptive_engine, "_rule", lambda owner, mode, *args: candidates.get(mode))
    result = evaluate_adaptive(owner, "SOL", "5m", rows[-1].end_ms)
    assert result.status == "opposing_directions" and result.signal is None
    assert result.family_votes == (("breakout", "short", 92), ("trend", "long", 90))
    assert result.score == 92 and result.opposing_score == 90


@pytest.mark.parametrize("long_score,expected", [(74, "opposing_directions"), (75, "selected")])
def test_opposite_direction_gap_has_exact_ten_point_boundary(
    cfg, monkeypatch, long_score, expected
):
    owner, rows = seed(cfg)
    owner.regime = lambda *args: "trend"
    candidates = {
        "trend_pullback": candidate(owner, rows, "trend_pullback", quality=long_score),
        "breakout": candidate(owner, rows, "breakout", "short", 65),
    }
    monkeypatch.setattr(adaptive_engine, "_rule", lambda owner, mode, *args: candidates.get(mode))
    result = evaluate_adaptive(owner, "SOL", "5m", rows[-1].end_ms)
    assert result.status == expected
    if result.signal is not None:
        assert result.signal.side == "long"


def test_tie_selection_uses_quality_then_declared_gross_ratio_then_stable_id(cfg, monkeypatch):
    owner, rows = seed(cfg)
    owner.regime = lambda *args: "trend"
    candidates = {
        "trend_pullback": candidate(owner, rows, "trend_pullback", ratio="2"),
        "ema_crossover": candidate(owner, rows, "ema_crossover", ratio="3"),
        "vwap_reclaim": candidate(owner, rows, "vwap_reclaim", ratio="3"),
    }
    monkeypatch.setattr(adaptive_engine, "_rule", lambda owner, mode, *args: candidates.get(mode))
    result = evaluate_adaptive(owner, "SOL", "5m", rows[-1].end_ms)
    assert result.signal.strategy == "ema_crossover"
    assert (
        "Риск, котировка и чистое отношение цели к риску проверяются отдельно"
        in result.signal.explanation
    )


@pytest.mark.parametrize(
    "problem", ["low_quality", "manual", "future", "wrong_symbol", "wrong_levels"]
)
def test_unqualified_candidates_never_become_automatic_signals(cfg, monkeypatch, problem):
    owner, rows = seed(cfg)
    owner.regime = lambda *args: "trend"
    signal = candidate(owner, rows, "trend_pullback")
    signal = {
        "low_quality": replace(signal, quality=64),
        "manual": replace(signal, manual_only=True),
        "future": replace(signal, end_ms=signal.end_ms + 300_000),
        "wrong_symbol": replace(signal, symbol="BTC"),
        "wrong_levels": replace(signal, stop=signal.target),
    }[problem]
    monkeypatch.setattr(
        adaptive_engine,
        "_rule",
        lambda owner, mode, *args: signal if mode == "trend_pullback" else None,
    )
    assert evaluate_adaptive(owner, "SOL", "5m", rows[-1].end_ms).signal is None


def test_future_closed_candles_do_not_rewrite_an_earlier_adaptive_decision(cfg):
    owner, rows = seed(cfg)
    cutoff = rows[-1].end_ms
    before = owner.evaluate("SOL", "5m", cutoff)
    future = replace(rows[-1], start_ms=cutoff, end_ms=cutoff + 300_000, high=Decimal(999))
    owner.add(future, evaluate=False)
    after = owner.evaluate("SOL", "5m", cutoff)
    assert after == before and after.end_ms == cutoff
    assert owner.evaluate("SOL", "5m", cutoff + 1) is None


def test_closed_rolling_atr_spike_abstains_before_evaluating_any_rule(cfg, monkeypatch):
    owner, rows = seed(cfg)
    owner.history[("SOL", "5m")][-1] = replace(rows[-1], high=Decimal(200))

    def forbidden(*args):
        raise AssertionError("No candidates should be evaluated during an ATR spike")

    monkeypatch.setattr(adaptive_engine, "_rule", forbidden)
    result = evaluate_adaptive(owner, "SOL", "5m", rows[-1].end_ms)
    assert result.signal is None and result.status == "volatility_spike"


def test_one_minute_requires_fresh_closed_five_minute_and_does_not_use_future_trend(cfg):
    owner, five = seed(cfg)
    cutoff = five[-1].end_ms
    one_start = cutoff - len(five) * 60_000
    for index, row in enumerate(five):
        owner.add(
            replace(
                row,
                interval="1m",
                start_ms=one_start + index * 60_000,
                end_ms=one_start + (index + 1) * 60_000,
            ),
            evaluate=False,
        )
    assert owner.evaluate("SOL", "1m", cutoff) is not None
    owner.history[("SOL", "5m")].pop()
    future = replace(five[-1], start_ms=cutoff, end_ms=cutoff + 300_000)
    owner.add(future, evaluate=False)
    result = evaluate_adaptive(owner, "SOL", "1m", cutoff)
    assert result.status == "closed_5m_not_ready" and result.signal is None


def test_repeated_one_second_analysis_uses_cached_adaptive_result(cfg, monkeypatch):
    owner, rows = seed(cfg)
    calls = []
    original = adaptive_engine._rule

    def count(*args):
        calls.append(args[1])
        return original(*args)

    monkeypatch.setattr(adaptive_engine, "_rule", count)
    first = owner.evaluate("SOL", "5m", rows[-1].end_ms)
    count_after_first = len(calls)
    for _ in range(10):
        assert owner.evaluate("SOL", "5m", rows[-1].end_ms) == first
    assert count_after_first == 7 and len(calls) == count_after_first
    assert owner.add(rows[-1]) is None  # Duplicate close never generates another decision.


def test_analysis_filters_receive_actual_scenario_not_unknown_adaptive_strategy(cfg):
    owner, rows = seed(cfg)
    signal = owner.evaluate("SOL", "5m", rows[-1].end_ms)
    analysis = ClosedBarAnalysis(replace(cfg, strategy=owner.config), owner)
    blockers = analysis.entry_blockers(signal)
    assert "unknown_strategy" not in blockers
    original = replace(signal, explanation=())
    assert blockers == analysis.entry_blockers(original)


def test_warming_gap_and_invalid_cutoff_abstain_without_mutating_history(cfg):
    owner, rows = seed(cfg)
    assert evaluate_adaptive(owner, "5m", "bad", rows[-1].end_ms).status == "invalid_cutoff"
    assert evaluate_adaptive(owner, "SOL", "5m", True).status == "invalid_cutoff"
    owner.history[("SOL", "5m")].popleft()
    del owner.history[("SOL", "5m")][10]
    assert evaluate_adaptive(owner, "SOL", "5m", rows[-1].end_ms).status == "history_gap"
    owner.history[("SOL", "5m")].clear()
    assert evaluate_adaptive(owner, "SOL", "5m", rows[-1].end_ms).status == "history_warming"
