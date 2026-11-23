"""Additional explicit closed-bar rules sharing the production risk/execution lane."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .models import ZERO, Candle
from .strategy_catalog import EXTRA_STRATEGY_MODES


@dataclass(frozen=True)
class Context:
    rows: list[Candle]
    trend: list[Candle]
    atr: Decimal
    volume: Decimal
    buffer: Decimal
    fast: Decimal
    slow: Decimal
    trend_fast: Decimal
    trend_slow: Decimal

    @property
    def current(self):
        return self.rows[-1]

    @property
    def previous(self):
        return self.rows[-2]

    def aligned(self, side):
        close = self.trend[-1].close
        return (
            self.trend_fast > self.trend_slow and close > self.trend_fast
            if side == "long"
            else self.trend_fast < self.trend_slow and close < self.trend_fast
        )


def _context(owner, symbol, interval, end_ms):
    from .strategy import ema

    cfg = owner.config
    rows = owner._rows(symbol, interval, end_ms)
    needed = max(cfg.lookback + 3, cfg.atr_period + 3, cfg.ema_slow + 3)
    if len(rows) < needed or rows[-1].end_ms != end_ms:
        return None
    previous, current = rows[:-1], rows[-1]
    atr = owner._atr(previous)
    if atr <= 0 or not cfg.min_atr_pct <= atr / current.close <= cfg.max_atr_pct:
        return None
    volume = sum((row.volume for row in previous[-cfg.lookback :]), ZERO) / cfg.lookback
    body_range = current.high - current.low
    if (
        volume <= 0
        or current.volume < volume * max(Decimal(1), cfg.volume_multiplier)
        or body_range <= 0
        or abs(current.close - current.open) / body_range < cfg.min_body_fraction
    ):
        return None
    trend = owner._trend_rows(symbol, interval, end_ms, rows)
    if not trend:
        return None
    closes = [row.close for row in rows]
    trend_closes = [row.close for row in trend]
    return Context(
        rows,
        trend,
        atr,
        volume,
        atr * cfg.buffer_atr,
        ema(closes, cfg.ema_fast),
        ema(closes, cfg.ema_slow),
        ema(trend_closes, cfg.ema_fast),
        ema(trend_closes, cfg.ema_slow),
    )


def _result(owner, context, symbol, interval, side, mode, level, explanation, stop=None):
    current, cfg = context.current, owner.config
    sign = Decimal(1) if side == "long" else Decimal(-1)
    if not (current.close > current.open if side == "long" else current.close < current.open):
        return None
    stop = current.close - sign * context.atr * cfg.stop_atr if stop is None else stop
    distance = abs(current.close - stop)
    if not context.atr <= distance <= context.atr * 3:
        return None
    target = current.close + sign * distance * cfg.reward_risk
    body_fraction = abs(current.close - current.open) / (current.high - current.low)
    relative_volume = current.volume / context.volume
    quality = (
        70 + min(10, int(max(ZERO, relative_volume - 1) * 5)) + min(10, int(body_fraction * 10))
    )
    quality += 10 if context.aligned(side) else 5
    return owner._make_signal(
        symbol,
        side,
        interval,
        current,
        stop,
        target,
        level,
        context.atr,
        mode,
        quality,
        explanation,
    )


def _donchian(owner, context, symbol, interval):
    base = context.rows[:-1][-owner.config.lookback :]
    high, low = max(row.high for row in base), min(row.low for row in base)
    current = context.current
    if current.close > high + context.buffer and context.aligned("long"):
        return _result(
            owner,
            context,
            symbol,
            interval,
            "long",
            "donchian_breakout",
            high,
            (
                "Закрытие выше канала прошлых максимумов с ATR-буфером",
                "Объём и направленное тело подтверждены",
                "Последний закрытый 5м поддерживает LONG",
            ),
        )
    if current.close < low - context.buffer and context.aligned("short"):
        return _result(
            owner,
            context,
            symbol,
            interval,
            "short",
            "donchian_breakout",
            low,
            (
                "Закрытие ниже канала прошлых минимумов с ATR-буфером",
                "Объём и направленное тело подтверждены",
                "Последний закрытый 5м поддерживает SHORT",
            ),
        )
    return None


def _squeeze(owner, context, symbol, interval):
    base = context.rows[:-1][-owner.config.lookback :]
    mean = sum((row.close for row in base), ZERO) / len(base)
    deviation = (sum(((row.close - mean) ** 2 for row in base), ZERO) / len(base)).sqrt()
    width = 4 * deviation
    if not context.atr * Decimal(".15") <= width <= context.atr * Decimal("2.5"):
        return None
    upper = max(mean + 2 * deviation, max(row.high for row in base))
    lower = min(mean - 2 * deviation, min(row.low for row in base))
    if context.current.close > upper + context.buffer and context.aligned("long"):
        side, level = "long", upper
    elif context.current.close < lower - context.buffer and context.aligned("short"):
        side, level = "short", lower
    else:
        return None
    return _result(
        owner,
        context,
        symbol,
        interval,
        side,
        "volatility_squeeze",
        level,
        (
            "До сигнальной свечи полосы ±2σ находились в узком диапазоне ATR",
            "Закрытие вышло за полосу и диапазон прошлых свечей",
            "Объём, тело и закрытый 5м подтверждены",
        ),
    )


def _cross(owner, context, symbol, interval):
    from .strategy import ema

    cfg = owner.config
    previous = [row.close for row in context.rows[:-1]]
    fast, slow = ema(previous, cfg.ema_fast), ema(previous, cfg.ema_slow)
    current = context.current
    if (
        fast <= slow
        and context.fast > context.slow
        and current.close > context.fast + context.buffer
    ):
        side = "long"
    elif (
        fast >= slow
        and context.fast < context.slow
        and current.close < context.fast - context.buffer
    ):
        side = "short"
    else:
        return None
    if not context.aligned(side) or abs(current.close - context.fast) > context.atr * 2:
        return None
    return _result(
        owner,
        context,
        symbol,
        interval,
        side,
        "ema_crossover",
        context.slow,
        (
            "Быстрая EMA пересекла медленную только на текущем закрытии",
            "Цена закрылась за быстрой EMA с ATR-буфером",
            "Объём, тело и закрытый 5м подтверждены",
        ),
    )


def _vwap(owner, context, symbol, interval):
    base = context.rows[:-2][-owner.config.lookback :]
    volume = sum((row.volume for row in base), ZERO)
    if volume <= 0:
        return None
    vwap = sum((((row.high + row.low + row.close) / 3) * row.volume for row in base), ZERO) / volume
    previous, current = context.previous, context.current
    if (
        previous.close < vwap - context.buffer
        and current.close > vwap + context.buffer
        and previous.close < previous.open
        and context.aligned("long")
    ):
        side = "long"
        stop = min(
            previous.low - context.buffer, current.close - context.atr * owner.config.stop_atr
        )
    elif (
        previous.close > vwap + context.buffer
        and current.close < vwap - context.buffer
        and previous.close > previous.open
        and context.aligned("short")
    ):
        side = "short"
        stop = max(
            previous.high + context.buffer, current.close + context.atr * owner.config.stop_atr
        )
    else:
        return None
    if abs(current.close - vwap) > context.atr * Decimal("1.5"):
        return None
    return _result(
        owner,
        context,
        symbol,
        interval,
        side,
        "vwap_reclaim",
        vwap,
        (
            "Скользящий VWAP рассчитан по объёму окна до отката и возврата",
            "Предыдущая свеча ушла за VWAP, текущая закрылась обратно",
            "Объём и закрытый тренд 5м подтверждены; это не сессионный VWAP",
        ),
        stop=stop,
    )


def _momentum(owner, context, symbol, interval):
    recent = context.rows[-4:]
    closes = [row.close for row in recent]
    current, previous = recent[-1], recent[-2]
    rising = all(a < b for a, b in zip(closes, closes[1:], strict=False))
    falling = all(a > b for a, b in zip(closes, closes[1:], strict=False))
    if rising and current.close > previous.high + context.buffer and context.aligned("long"):
        side = "long"
        stop = min(
            previous.low - context.buffer, current.close - context.atr * owner.config.stop_atr
        )
    elif falling and current.close < previous.low - context.buffer and context.aligned("short"):
        side = "short"
        stop = max(
            previous.high + context.buffer, current.close + context.atr * owner.config.stop_atr
        )
    else:
        return None
    if (
        abs(closes[-1] - closes[0]) < context.atr * Decimal(".75")
        or abs(current.close - context.fast) > context.atr * 2
    ):
        return None
    return _result(
        owner,
        context,
        symbol,
        interval,
        side,
        "momentum_continuation",
        previous.close,
        (
            "Три последовательных изменения закрытия направлены в одну сторону",
            "Последняя свеча вышла за экстремум предыдущей с объёмом",
            "Тренд 5м совпадает; удаление от EMA ограничено в ATR",
        ),
        stop=stop,
    )


def _failed(owner, context, symbol, interval):
    base = context.rows[:-2][-owner.config.lookback :]
    high, low = max(row.high for row in base), min(row.low for row in base)
    failed, current = context.previous, context.current
    if (
        failed.close > high + context.buffer
        and current.close < high - context.buffer
        and current.close > low
        and failed.close > failed.open
    ):
        side, level = "short", high
        stop = max(
            failed.high + context.buffer, current.close + context.atr * owner.config.stop_atr
        )
    elif (
        failed.close < low - context.buffer
        and current.close > low + context.buffer
        and current.close < high
        and failed.close < failed.open
    ):
        side, level = "long", low
        stop = min(failed.low - context.buffer, current.close - context.atr * owner.config.stop_atr)
    else:
        return None
    strong_against = not context.aligned(side) and (
        abs(context.trend_fast - context.trend_slow) > context.atr * Decimal(".75")
    )
    if strong_against:
        return None
    return _result(
        owner,
        context,
        symbol,
        interval,
        side,
        "failed_breakout",
        level,
        (
            "Предыдущая свеча закрылась за границей диапазона",
            "Текущая свеча с разворотным телом вернулась внутрь диапазона",
            "Объём подтверждён; сильного встречного тренда 5м нет",
        ),
        stop=stop,
    )


_RULES = {
    "donchian_breakout": _donchian,
    "volatility_squeeze": _squeeze,
    "ema_crossover": _cross,
    "vwap_reclaim": _vwap,
    "momentum_continuation": _momentum,
    "failed_breakout": _failed,
}


def evaluate_extra(owner, symbol, interval, end_ms):
    mode = owner.config.mode
    if mode not in EXTRA_STRATEGY_MODES or interval not in {"1m", "5m"}:
        return None
    context = _context(owner, symbol, interval, end_ms)
    return None if context is None else _RULES[mode](owner, context, symbol, interval)
