"""Deterministic regime selection over existing rules; no orders or probability claims."""

from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from decimal import Decimal

from .models import INTERVAL_MS, ZERO, Signal

FAMILIES = {
    "trend": ("trend_pullback", "ema_crossover", "vwap_reclaim", "momentum_continuation"),
    "breakout": ("breakout", "donchian_breakout", "volatility_squeeze"),
    "reversal": ("range_reversal", "failed_breakout"),
}
CANDIDATE_MODES = tuple(mode for modes in FAMILIES.values() for mode in modes)
MIN_QUALITY = 65
DIRECTION_GAP = Decimal(10)
SPIKE_MULTIPLIER = Decimal(3)


@dataclass(frozen=True)
class AdaptiveResult:
    signal: Signal | None
    regime: str
    status: str
    score: Decimal | None = None
    opposing_score: Decimal | None = None
    family_votes: tuple[tuple[str, str, int], ...] = ()
    candidates: tuple[str, ...] = ()


def _median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def _spike(rows, period):
    ranges = [
        max(
            current.high - current.low,
            abs(current.high - previous.close),
            abs(current.low - previous.close),
        )
        for previous, current in zip(rows, rows[1:], strict=False)
    ]
    if len(ranges) < period + 20:
        return None
    averages = [
        sum(ranges[index - period : index], ZERO) / period
        for index in range(len(ranges) - 20, len(ranges) + 1)
    ]
    prior, current = _median(averages[:-1]), averages[-1]
    return prior <= 0 or current > prior * SPIKE_MULTIPLIER


def _rule(owner, mode, symbol, interval, end_ms):
    # Only the immutable config changes. Existing history/revisions stay shared
    # and every existing rule already truncates its inputs at end_ms.
    selected = copy.copy(owner)
    selected.config = replace(owner.config, mode=mode)
    return selected.evaluate(symbol, interval, end_ms)


def _gross_ratio(signal):
    sign = Decimal(1) if signal.side == "long" else Decimal(-1)
    loss = (signal.reference - signal.stop) * sign
    reward = (signal.target - signal.reference) * sign
    return reward / loss if loss > 0 and reward > 0 else ZERO


def evaluate_adaptive(owner, symbol, interval, end_ms):
    """As-of closed-bar arbitration. Final net reward/risk stays in the risk engine."""
    if (
        not isinstance(interval, str)
        or interval not in INTERVAL_MS
        or type(end_ms) is not int
        or end_ms < 0
    ):
        return AdaptiveResult(None, "unknown", "invalid_cutoff")
    rows = owner._rows(symbol, interval, end_ms)
    needed = max(owner.config.lookback + 3, owner.config.atr_period + 21, owner.config.ema_slow + 3)
    if len(rows) < needed:
        return AdaptiveResult(None, "warming", "history_warming")
    if rows[-1].end_ms != end_ms:
        return AdaptiveResult(None, "unknown", "stale_history")
    recent = rows[-needed:]
    if any(left.end_ms != right.start_ms for left, right in zip(recent, recent[1:], strict=False)):
        return AdaptiveResult(None, "unknown", "history_gap")
    trend = owner._rows(symbol, "5m", end_ms)
    if len(trend) < owner.config.ema_slow or end_ms - trend[-1].end_ms >= INTERVAL_MS["5m"]:
        return AdaptiveResult(None, "warming", "closed_5m_not_ready")
    if any(
        left.end_ms != right.start_ms
        for left, right in zip(
            trend[-owner.config.ema_slow :], trend[-owner.config.ema_slow + 1 :], strict=False
        )
    ):
        return AdaptiveResult(None, "unknown", "history_gap")
    if _spike(rows, owner.config.atr_period):
        return AdaptiveResult(None, "unknown", "volatility_spike")
    regime = owner.regime(symbol, interval, end_ms)
    allowed = {
        "trend": ("trend", "breakout"),
        "range": ("reversal", "breakout"),
        "transition": ("breakout",),
    }.get(regime)
    if allowed is None:
        return AdaptiveResult(None, regime, "regime_unavailable")
    candidates, votes = [], {}
    for family in allowed:
        for mode in FAMILIES[family]:
            signal = _rule(owner, mode, symbol, interval, end_ms)
            if (
                signal is None
                or signal.manual_only
                or signal.end_ms != end_ms
                or signal.symbol != symbol
                or signal.interval != interval
                or signal.side not in {"long", "short"}
                or signal.quality < MIN_QUALITY
                or _gross_ratio(signal) <= 0
            ):
                continue
            candidates.append(signal)
            key = (family, signal.side)
            votes[key] = max(votes.get(key, 0), signal.quality)
    family_votes = tuple((family, side, score) for (family, side), score in sorted(votes.items()))
    names = tuple(sorted(signal.strategy for signal in candidates))
    if not candidates:
        return AdaptiveResult(None, regime, "no_qualified_scenario")
    scores = {}
    for side in ("long", "short"):
        contributions = [score for (family, direction), score in votes.items() if direction == side]
        if contributions:
            scores[side] = sum(map(Decimal, contributions), ZERO) / len(contributions)
    winner = max(scores, key=lambda side: (scores[side], side))
    opposite = "short" if winner == "long" else "long"
    opposing = scores.get(opposite)
    if opposing is not None and scores[winner] - opposing < DIRECTION_GAP:
        return AdaptiveResult(
            None, regime, "opposing_directions", scores[winner], opposing, family_votes, names
        )
    selected = min(
        (signal for signal in candidates if signal.side == winner),
        key=lambda signal: (-signal.quality, -_gross_ratio(signal), signal.strategy),
    )
    signal = replace(
        selected,
        explanation=(
            "adaptive:auto_adaptive",
            f"scenario:{selected.strategy}",
            f"regime:{regime}",
            f"quality:{selected.quality}/100; family_score:{scores[winner]}",
            "От каждого семейства учтён максимум; это не вероятность прибыли",
            "Риск, котировка и чистое отношение цели к риску проверяются отдельно",
            *selected.explanation,
        ),
    )
    return AdaptiveResult(signal, regime, "selected", scores[winner], opposing, family_votes, names)
