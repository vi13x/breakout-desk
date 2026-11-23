from __future__ import annotations

from collections import defaultdict, deque
from decimal import Decimal

from .config import StrategyConfig
from .models import INTERVAL_MS, ZERO, Candle, Signal
from .strategies_extra import evaluate_extra
from .strategy_catalog import EXTRA_STRATEGY_MODES


def ema(values: list[Decimal], period: int) -> Decimal:
    result = values[0]
    alpha = Decimal(2) / (period + 1)
    for value in values[1:]:
        result += alpha * (value - result)
    return result


class BreakoutStrategy:
    """Closed-bar strategy selection with a separate manual-only research lane.

    Every automatic branch uses only candles at or before the decision cutoff.
    Scores are a transparent rule rubric, never a calibrated win probability.
    """

    def __init__(self, config: StrategyConfig, history_bars: int = 180):
        self.config = config
        self.history: dict[tuple[str, str], deque[Candle]] = defaultdict(
            lambda: deque(maxlen=history_bars)
        )
        self.revision: dict[tuple[str, str], int] = defaultdict(int)
        self._adaptive_cache = {}

    def adaptive_decision(self, symbol, interval, end_ms):
        from .adaptive_engine import evaluate_adaptive

        key = (symbol, interval)
        signature = (
            self.config,
            end_ms,
            tuple(
                (
                    self.revision.get((symbol, frame), 0),
                    len(rows),
                    rows[0].start_ms if rows else None,
                    rows[-1].end_ms if rows else None,
                )
                for frame in (interval, "5m")
                for rows in (self.history.get((symbol, frame), ()),)
            ),
        )
        cached = self._adaptive_cache.get(key)
        if cached is None or cached[0] != signature:
            self._adaptive_cache[key] = (
                signature,
                evaluate_adaptive(self, symbol, interval, end_ms),
            )
        return self._adaptive_cache[key][1]

    def add(self, candle: Candle, *, evaluate: bool = True) -> Signal | None:
        key = (candle.symbol, candle.interval)
        history = self.history[key]
        if history and candle.start_ms <= history[-1].start_ms:
            return None
        if history and candle.start_ms != history[-1].end_ms:
            history.clear()  # A gap requires a fresh warmup; never fabricate missing bars.
        history.append(candle)
        self.revision[key] += 1
        if not evaluate:
            return None
        return self.evaluate(candle.symbol, candle.interval, candle.end_ms)

    def evaluate(self, symbol: str, interval: str, end_ms: int) -> Signal | None:
        """Public entry point: enforce the minimum target distance on every lane."""
        signal = self._evaluate(symbol, interval, end_ms)
        if signal is None:
            return None
        cfg = self.config
        distance = (
            signal.target - signal.reference
            if signal.side == "long"
            else signal.reference - signal.target
        )
        if distance < signal.reference * cfg.min_target_distance_pct:
            return None
        return signal

    def _evaluate(self, symbol: str, interval: str, end_ms: int) -> Signal | None:
        """Read-only evaluation as of a CLOSED bar; shared with UI diagnostics."""
        mode = getattr(self.config, "mode", "breakout")
        if mode == "auto_adaptive":
            return self.adaptive_decision(symbol, interval, end_ms).signal
        if mode in EXTRA_STRATEGY_MODES:
            return evaluate_extra(self, symbol, interval, end_ms)
        if mode == "breakout":
            return self._breakout(symbol, interval, end_ms)
        if mode == "trend_pullback":
            return self._pullback(symbol, interval, end_ms)
        if mode == "range_reversal":
            return self._range_reversal(symbol, interval, end_ms)
        if mode == "adaptive":
            regime = self.regime(symbol, interval, end_ms)
            if regime == "range":
                reversal = self._range_reversal(symbol, interval, end_ms)
                if reversal is not None:
                    return reversal
                # A range can become a trend. The original strict two-close
                # breakout is required; an early one-bar idea never qualifies.
                return self._breakout(symbol, interval, end_ms)
            if regime in {"trend", "transition"}:
                breakout = self._breakout(symbol, interval, end_ms)
                if breakout is not None:
                    return breakout
            if regime == "trend":
                return self._pullback(symbol, interval, end_ms)
        return None

    def _rows(self, symbol: str, interval: str, end_ms: int) -> list[Candle]:
        return [c for c in self.history.get((symbol, interval), ()) if c.end_ms <= end_ms]

    def _atr(self, rows: list[Candle]) -> Decimal:
        period = self.config.atr_period
        if len(rows) < period + 1:
            return ZERO
        ranges = [
            max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close))
            for p, c in zip(rows, rows[1:], strict=False)
        ]
        return sum(ranges[-period:], ZERO) / period

    def _trend_rows(
        self, symbol: str, interval: str, end_ms: int, rows: list[Candle]
    ) -> list[Candle]:
        trend = self._rows(symbol, "5m", end_ms) if interval == "1m" else rows
        if len(trend) < self.config.ema_slow:
            return []
        if end_ms - trend[-1].end_ms >= INTERVAL_MS["5m"]:
            return []
        return trend

    def regime(self, symbol: str, interval: str, end_ms: int) -> str:
        """Classify the prior range before the two decision bars, without lookahead."""
        rows = self._rows(symbol, interval, end_ms)
        return self._regime_rows(rows[:-2])

    def _regime_rows(self, rows: list[Candle]) -> str:
        cfg = self.config
        if len(rows) < max(cfg.lookback, cfg.atr_period + 1, cfg.ema_slow):
            return "warming"
        atr = self._atr(rows)
        if atr <= 0:
            return "warming"
        closes = [c.close for c in rows]
        recent = closes[-cfg.lookback :]
        path = sum((abs(b - a) for a, b in zip(recent, recent[1:], strict=False)), ZERO)
        efficiency = abs(recent[-1] - recent[0]) / path if path else ZERO
        separation = abs(ema(closes, cfg.ema_fast) - ema(closes, cfg.ema_slow)) / atr
        if efficiency <= Decimal("0.25") and separation <= Decimal("0.5"):
            return "range"
        if efficiency >= Decimal("0.25") and separation >= Decimal("0.1"):
            return "trend"
        return "transition"

    def _make_signal(
        self,
        symbol,
        side,
        interval,
        confirm,
        stop,
        target,
        level,
        atr,
        strategy,
        quality,
        explanation,
        *,
        manual_only=False,
    ):
        if min(stop, target, atr) <= 0:
            return None
        if not (stop < confirm.close < target if side == "long" else target < confirm.close < stop):
            return None
        return Signal(
            symbol,
            side,
            interval,
            confirm.end_ms,
            confirm.close,
            stop,
            target,
            level,
            atr,
            strategy=strategy,
            quality=max(0, min(100, int(quality))),
            manual_only=manual_only,
            explanation=tuple(explanation),
        )

    def _breakout(self, symbol: str, interval: str, end_ms: int) -> Signal | None:
        cfg = self.config
        rows = [c for c in self.history.get((symbol, interval), ()) if c.end_ms <= end_ms]
        needed = max(cfg.lookback + 2, cfg.atr_period + 3, cfg.ema_slow + 2)
        if len(rows) < needed:
            return None
        prior = rows[:-2]
        breakout, confirm = rows[-2:]
        base = prior[-cfg.lookback :]
        ranges = [
            max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close))
            for p, c in zip(prior, prior[1:], strict=False)
        ]
        atr = sum(ranges[-cfg.atr_period :], ZERO) / cfg.atr_period
        if not cfg.min_atr_pct <= atr / confirm.close <= cfg.max_atr_pct:
            return None
        mean_volume = sum((c.volume for c in base), ZERO) / len(base)
        if mean_volume <= 0 or breakout.volume < mean_volume * cfg.volume_multiplier:
            return None
        if confirm.volume < mean_volume:
            return None
        body_range = breakout.high - breakout.low
        if (
            body_range == 0
            or abs(breakout.close - breakout.open) / body_range < cfg.min_body_fraction
        ):
            return None
        resistance = max(c.high for c in base)
        support = min(c.low for c in base)
        buffer = atr * cfg.buffer_atr
        long = (
            breakout.close > resistance + buffer
            and confirm.close > resistance + buffer
            and breakout.close > breakout.open
            and confirm.close > confirm.open
        )
        short = (
            breakout.close < support - buffer
            and confirm.close < support - buffer
            and breakout.close < breakout.open
            and confirm.close < confirm.open
        )
        if not long and not short:
            return None
        # 1m signals require direction confirmation from the latest CLOSED 5m bars.
        trend = rows
        if interval == "1m":
            trend = [c for c in self.history.get((symbol, "5m"), ()) if c.end_ms <= end_ms]
            if len(trend) < cfg.ema_slow or end_ms - trend[-1].end_ms >= INTERVAL_MS["5m"]:
                return None
        closes = [c.close for c in trend]
        fast, slow = ema(closes, cfg.ema_fast), ema(closes, cfg.ema_slow)
        if long and not (fast > slow and closes[-1] > fast):
            return None
        if short and not (fast < slow and closes[-1] < fast):
            return None
        side = "long" if long else "short"
        sign = Decimal(1) if long else Decimal(-1)
        distance = atr * cfg.stop_atr
        stop = confirm.close - sign * distance
        target = confirm.close + sign * distance * cfg.reward_risk
        if min(stop, target) <= 0:
            return None
        body_fraction = abs(breakout.close - breakout.open) / body_range
        quality = 70 + min(
            10, int(max(ZERO, breakout.volume / mean_volume - cfg.volume_multiplier) * 10)
        )
        quality += min(10, int(body_fraction * 10))
        quality += min(10, int(abs(fast - slow) / atr * 10))
        return Signal(
            symbol,
            side,
            interval,
            confirm.end_ms,
            confirm.close,
            stop,
            target,
            resistance if long else support,
            atr,
            strategy="breakout",
            quality=quality,
            explanation=(
                "Два закрытия за границей предыдущего диапазона",
                "Объём и направление закрытого старшего интервала подтверждены",
            ),
        )

    def _pullback(self, symbol: str, interval: str, end_ms: int) -> Signal | None:
        cfg = self.config
        rows = self._rows(symbol, interval, end_ms)
        needed = max(cfg.lookback + 2, cfg.atr_period + 3, cfg.ema_slow + 2)
        if len(rows) < needed:
            return None
        prior, pullback, reclaim = rows[:-2], rows[-2], rows[-1]
        atr = self._atr(prior)
        if atr <= 0 or not cfg.min_atr_pct <= atr / reclaim.close <= cfg.max_atr_pct:
            return None
        trend = self._trend_rows(symbol, interval, end_ms, rows)
        if not trend or self._regime_rows(prior) != "trend":
            return None
        trend_closes = [c.close for c in trend]
        fast5, slow5 = ema(trend_closes, cfg.ema_fast), ema(trend_closes, cfg.ema_slow)
        local = [c.close for c in prior]
        fast, slow = ema(local, cfg.ema_fast), ema(local, cfg.ema_slow)
        average = sum((c.volume for c in prior[-cfg.lookback :]), ZERO) / cfg.lookback
        body = reclaim.high - reclaim.low
        if (
            average <= 0
            or reclaim.volume < average
            or pullback.volume > average * cfg.volume_multiplier
            or body <= 0
            or abs(reclaim.close - reclaim.open) / body < cfg.min_body_fraction
        ):
            return None
        buffer = atr * cfg.buffer_atr
        long = (
            fast5 > slow5
            and trend_closes[-1] > fast5
            and fast > slow
            and prior[-1].close > fast
            and pullback.close < pullback.open
            and pullback.low <= fast + buffer
            and slow - atr / 2 <= pullback.close <= fast + atr / 2
            and reclaim.close > reclaim.open
            and reclaim.close > pullback.high + buffer
            and reclaim.close > fast + buffer
        )
        short = (
            fast5 < slow5
            and trend_closes[-1] < fast5
            and fast < slow
            and prior[-1].close < fast
            and pullback.close > pullback.open
            and pullback.high >= fast - buffer
            and fast - atr / 2 <= pullback.close <= slow + atr / 2
            and reclaim.close < reclaim.open
            and reclaim.close < pullback.low - buffer
            and reclaim.close < fast - buffer
        )
        if not long and not short:
            return None
        if abs(reclaim.close - fast) > atr * Decimal("1.5"):
            return None
        side, sign = ("long", Decimal(1)) if long else ("short", Decimal(-1))
        stop = (
            min(pullback.low - buffer, reclaim.close - atr * cfg.stop_atr)
            if long
            else max(pullback.high + buffer, reclaim.close + atr * cfg.stop_atr)
        )
        distance = abs(reclaim.close - stop)
        if distance > atr * 3:
            return None
        target = reclaim.close + sign * distance * cfg.reward_risk
        quality = (
            70
            + (10 if reclaim.volume >= average * cfg.volume_multiplier else 0)
            + (10 if abs(fast5 - slow5) >= atr / 2 else 0)
            + (10 if abs(reclaim.close - fast) <= atr else 0)
        )
        return self._make_signal(
            symbol,
            side,
            interval,
            reclaim,
            stop,
            target,
            fast,
            atr,
            "trend_pullback",
            quality,
            (
                "Откат к EMA внутри направленного рынка",
                "Закрытая свеча вернула цену за экстремум отката",
                "Старший тренд и объём подтверждены",
            ),
        )

    def _range_reversal(
        self, symbol: str, interval: str, end_ms: int, *, require_range=True
    ) -> Signal | None:
        cfg = self.config
        rows = self._rows(symbol, interval, end_ms)
        needed = max(cfg.lookback + 2, cfg.atr_period + 3, cfg.ema_slow + 2)
        if len(rows) < needed:
            return None
        prior, rejection, confirm = rows[:-2], rows[-2], rows[-1]
        atr = self._atr(prior)
        if atr <= 0 or not cfg.min_atr_pct <= atr / confirm.close <= cfg.max_atr_pct:
            return None
        trend = self._trend_rows(symbol, interval, end_ms, rows)
        if not trend or (
            require_range
            and (self._regime_rows(prior) != "range" or self._regime_rows(trend[:-2]) != "range")
        ):
            return None
        base = prior[-cfg.lookback :]
        support, resistance = min(c.low for c in base), max(c.high for c in base)
        if not 2 <= (resistance - support) / atr <= 12:
            return None
        average = sum((c.volume for c in base), ZERO) / len(base)
        if average <= 0 or confirm.volume < average or rejection.volume < average * Decimal("0.8"):
            return None
        closes = [c.close for c in prior]
        changes = [b - a for a, b in zip(closes[-15:-1], closes[-14:], strict=False)]
        gains = sum((max(v, ZERO) for v in changes), ZERO)
        losses = sum((max(-v, ZERO) for v in changes), ZERO)
        rsi = 100 * gains / (gains + losses) if gains + losses else Decimal(50)
        buffer = atr * cfg.buffer_atr
        long = (
            rsi <= 35
            and rejection.low <= support + atr / 5
            and rejection.close > support + buffer
            and rejection.close > rejection.open
            and confirm.close > confirm.open
            and confirm.close > rejection.high + buffer
        )
        short = (
            rsi >= 65
            and rejection.high >= resistance - atr / 5
            and rejection.close < resistance - buffer
            and rejection.close < rejection.open
            and confirm.close < confirm.open
            and confirm.close < rejection.low - buffer
        )
        if not long and not short:
            return None
        side, sign = ("long", Decimal(1)) if long else ("short", Decimal(-1))
        stop = (
            min(rejection.low, support) - buffer
            if long
            else max(rejection.high, resistance) + buffer
        )
        distance = abs(confirm.close - stop)
        if not atr / 2 <= distance <= atr * 3:
            return None
        target = (
            min(confirm.close + distance * cfg.reward_risk, resistance - buffer)
            if long
            else max(confirm.close - distance * cfg.reward_risk, support + buffer)
        )
        if (target - confirm.close) * sign < distance * Decimal("1.5"):
            return None
        quality = (
            70
            + (5 if (rsi <= 25 if long else rsi >= 75) else 0)
            + (10 if confirm.volume >= average * cfg.volume_multiplier else 0)
            + (10 if (target - confirm.close) * sign >= distance * 2 else 0)
            + (
                5
                if (
                    min(rejection.open, rejection.close) - rejection.low
                    if long
                    else rejection.high - max(rejection.open, rejection.close)
                )
                >= abs(rejection.close - rejection.open)
                else 0
            )
        )
        return self._make_signal(
            symbol,
            side,
            interval,
            confirm,
            stop,
            target,
            support if long else resistance,
            atr,
            "range_reversal",
            quality,
            (
                "Боковой диапазон с низкой направленностью",
                "Возврат от границы после экстремального импульса",
                "Разворот подтверждён второй закрытой свечой",
            ),
        )

    def manual_candidates(self, symbol: str, interval: str, end_ms: int) -> list[Signal]:
        """Speculative ideas only. Caller must never route them into automatic entry."""
        if self.evaluate(symbol, interval, end_ms) is not None:
            return []
        cfg = self.config
        rows = self._rows(symbol, interval, end_ms)
        needed = max(cfg.lookback + 1, cfg.atr_period + 2, cfg.ema_slow + 1)
        if len(rows) < needed or rows[-1].end_ms != end_ms:
            return []
        prior, latest = rows[:-1], rows[-1]
        atr = self._atr(prior)
        if atr <= 0 or not cfg.min_atr_pct <= atr / latest.close <= cfg.max_atr_pct:
            return []
        base = prior[-cfg.lookback :]
        average = sum((c.volume for c in base), ZERO) / len(base)
        body = latest.high - latest.low
        if average <= 0 or latest.volume < average * cfg.volume_multiplier or body <= 0:
            return []
        if abs(latest.close - latest.open) / body < cfg.min_body_fraction:
            return []
        resistance, support = max(c.high for c in base), min(c.low for c in base)
        buffer = atr * cfg.buffer_atr
        long = latest.close > resistance + buffer and latest.close > latest.open
        short = latest.close < support - buffer and latest.close < latest.open
        if not long and not short:
            return []
        side, sign = ("long", Decimal(1)) if long else ("short", Decimal(-1))
        distance = atr * cfg.stop_atr
        candidate = self._make_signal(
            symbol,
            side,
            interval,
            latest,
            latest.close - sign * distance,
            latest.close + sign * distance * cfg.reward_risk,
            resistance if long else support,
            atr,
            "breakout",
            58,
            (
                "Ранний пробой: есть только одно закрытие за уровнем",
                "Второе подтверждение отсутствует; возможен ложный пробой",
                "Требуются ручной выбор и новая проверка цены/риска",
            ),
            manual_only=True,
        )
        return [candidate] if candidate is not None else []
