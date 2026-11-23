"""Deterministic, local scenario calculations; no accounts or execution clients."""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
from decimal import ROUND_FLOOR

from .models import ONE, ZERO, dec, jsonable


class SimulationCancelled(ValueError):
    pass


def bounded_number(value, name, minimum, maximum):
    if isinstance(value, bool):
        raise ValueError(f"{name}: требуется число")
    try:
        result = dec(value)
    except (ValueError, TypeError):
        raise ValueError(f"{name}: требуется конечное число") from None
    if not dec(minimum) <= result <= dec(maximum):
        raise ValueError(f"{name}: значение вне диапазона {minimum}–{maximum}")
    return result


def bounded_integer(value, name, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name}: требуется целое число {minimum}–{maximum}")
    return value


def quantile(values: Sequence, probability):
    """Linear interpolation over sorted finite values; no distribution assumption."""
    if not values:
        return None
    p = bounded_number(probability, "Квантиль", 0, 1)
    ordered = sorted(dec(value) for value in values)
    location = p * (len(ordered) - 1)
    lower = int(location)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (location - lower)


def equity_statistics(initial_balance, curve):
    initial = bounded_number(initial_balance, "Начальный капитал", ".00000001", "1000000000")
    peak = initial
    max_drawdown = max_drawdown_pct = ZERO
    trough_index = peak_index = worst_peak_index = worst_trough_index = 0
    longest_underwater = current_underwater = 0
    previous = initial
    returns = []
    for index, value in enumerate(curve, start=1):
        equity = dec(value)
        if equity >= peak:
            peak, peak_index, current_underwater = equity, index, 0
        else:
            current_underwater += 1
            longest_underwater = max(longest_underwater, current_underwater)
        amount = max(ZERO, peak - equity)
        percentage = amount / peak if peak > 0 else ZERO
        if amount > max_drawdown:
            max_drawdown, worst_peak_index, worst_trough_index = amount, peak_index, index
        max_drawdown_pct = max(max_drawdown_pct, percentage)
        if previous > 0:
            returns.append((equity - previous) / previous)
        previous = equity
        trough_index = index
    average_return = sum(returns, ZERO) / len(returns) if returns else None
    volatility = None
    if len(returns) > 1:
        variance = sum(((value - average_return) ** 2 for value in returns), ZERO) / (
            len(returns) - 1
        )
        volatility = variance.sqrt()
    return jsonable(
        {
            "initial_balance": initial,
            "ending_equity": previous,
            "net_pnl": previous - initial,
            "return_fraction": previous / initial - ONE,
            "max_drawdown": max_drawdown,
            "max_drawdown_fraction": max_drawdown_pct,
            "max_drawdown_start_index": worst_peak_index,
            "max_drawdown_end_index": worst_trough_index,
            "longest_underwater_bars": longest_underwater,
            "observations": trough_index,
            "mean_bar_return": average_return,
            "bar_return_volatility": volatility,
        }
    )


def summarize_trades(trades):
    if len(trades) > 20_000:
        raise ValueError("Слишком много сделок для локального отчёта")
    pnls = [dec(row["net_pnl"]) for row in trades]
    wins, losses = [value for value in pnls if value > 0], [value for value in pnls if value < 0]
    gross_profit, gross_loss = sum(wins, ZERO), -sum(losses, ZERO)
    fees = sum((dec(row.get("entry_fee", 0)) + dec(row.get("exit_fee", 0)) for row in trades), ZERO)
    funding = sum((dec(row.get("funding", 0)) for row in trades), ZERO)
    streak = longest_win = longest_loss = 0
    previous = 0
    for pnl in pnls:
        direction = 1 if pnl > 0 else -1 if pnl < 0 else 0
        streak = streak + 1 if direction and direction == previous else 1 if direction else 0
        if direction > 0:
            longest_win = max(longest_win, streak)
        elif direction < 0:
            longest_loss = max(longest_loss, streak)
        previous = direction
    return jsonable(
        {
            "trades": len(trades),
            "wins": len(wins),
            "losses": len(losses),
            "flat": len(pnls) - len(wins) - len(losses),
            "net_pnl": sum(pnls, ZERO),
            "gross_profit": gross_profit,
            "gross_loss": gross_loss,
            "profit_factor": gross_profit / gross_loss if gross_loss else None,
            "win_rate": dec(len(wins)) / len(pnls) if pnls else None,
            "expectancy": sum(pnls, ZERO) / len(pnls) if pnls else None,
            "median_pnl": quantile(pnls, ".5"),
            "mean_win": gross_profit / len(wins) if wins else None,
            "mean_loss": -gross_loss / len(losses) if losses else None,
            "fees": fees,
            "funding": funding,
            "total_costs": fees + funding,
            "longest_win_streak": longest_win,
            "longest_loss_streak": longest_loss,
            "long_trades": sum(row.get("side") == "long" for row in trades),
            "short_trades": sum(row.get("side") == "short" for row in trades),
        }
    )


def monte_carlo(trade_pnls, spec=None, *, cancelled: Callable[[], bool] | None = None):
    """Bootstrap fixed quote PnL. Quantiles describe resamples, not future odds."""
    spec = {} if spec is None else spec
    if not isinstance(spec, dict) or spec.keys() - {
        "runs",
        "seed",
        "initial_balance",
        "horizon",
        "loss_budget_pct",
    }:
        raise ValueError("Проверьте параметры стресс-теста")
    if not isinstance(trade_pnls, list | tuple) or not 1 <= len(trade_pnls) <= 5000:
        raise ValueError("Для стресс-теста нужны 1–5000 закрытых результатов")
    pnls = [
        bounded_number(value, "Результат сделки", "-1000000000", "1000000000")
        for value in trade_pnls
    ]
    runs = bounded_integer(spec.get("runs", 300), "Число прогонов", 100, 1000)
    horizon = bounded_integer(spec.get("horizon", len(pnls)), "Длина траектории", 1, 5000)
    seed = bounded_integer(spec.get("seed", 42), "Seed", 0, 2**32 - 1)
    capital = bounded_number(spec.get("initial_balance", "5"), "Капитал", ".01", "1000000")
    loss_budget = bounded_number(spec.get("loss_budget_pct", ".05"), "Лимит просадки", ".001", 1)
    # Bound CPU/memory even if both independent public limits are at their maxima.
    if runs * horizon > 1_000_000:
        raise ValueError("Сократите число прогонов или длину: предел 1 000 000 шагов")
    randomizer = random.Random(seed)
    endings, drawdowns = [], []
    loss_count = ruin_count = breached_count = 0
    sampled_paths = []
    for run in range(runs):
        if cancelled and cancelled():
            raise SimulationCancelled("Стресс-тест отменён")
        cash = peak = capital
        max_dd = ZERO
        path = [capital]
        ruined = False
        for index in range(horizon):
            if index % 128 == 0 and cancelled and cancelled():
                raise SimulationCancelled("Стресс-тест отменён")
            cash += randomizer.choice(pnls)
            peak = max(peak, cash)
            max_dd = max(max_dd, (peak - cash) / peak if peak > 0 else ONE)
            if cash <= 0:
                ruined = True
                cash = ZERO
                if run < 8:
                    path.append(cash)
                break
            if run < 8 and (index % max(1, horizon // 100) == 0 or index == horizon - 1):
                path.append(cash)
        endings.append(cash)
        drawdowns.append(max_dd)
        loss_count += cash < capital
        ruin_count += ruined
        breached_count += max_dd >= loss_budget
        if run < 8:
            sampled_paths.append(path)
    return jsonable(
        {
            "kind": "fixed_pnl_bootstrap",
            "runs": runs,
            "horizon": horizon,
            "seed": seed,
            "observations": len(pnls),
            "initial_balance": capital,
            "ending_equity": {
                "p05": quantile(endings, ".05"),
                "median": quantile(endings, ".5"),
                "p95": quantile(endings, ".95"),
            },
            "max_drawdown_fraction": {
                "p05": quantile(drawdowns, ".05"),
                "median": quantile(drawdowns, ".5"),
                "p95": quantile(drawdowns, ".95"),
            },
            "loss_frequency": dec(loss_count) / runs,
            "ruin_frequency": dec(ruin_count) / runs,
            "drawdown_breach_frequency": dec(breached_count) / runs,
            "loss_budget_pct": loss_budget,
            "sample_paths": sampled_paths,
            "warnings": [
                "Частоты относятся к повторным выборкам прошлых сделок, а не к будущему рынку.",
                "Фиксированный PnL не моделирует смену размера и зависимость сделок.",
                "Остановка капитала на нуле условна; реальный гэп может дать больший убыток.",
            ],
        }
    )


def risk_scenario(spec):
    """Cost-aware planning arithmetic, completely detached from saved account risk."""
    allowed = {
        "capital",
        "risk_pct",
        "total_risk_pct",
        "daily_loss_pct",
        "reserve",
        "stop_distance_pct",
        "reward_risk",
        "fee_rate",
        "slippage_bps",
        "funding_hourly",
        "hold_hours",
        "positions",
        "min_margin",
        "margin_step",
        "side",
    }
    if not isinstance(spec, dict) or spec.keys() - allowed:
        raise ValueError("Неизвестный параметр сценария риска")
    capital = bounded_number(spec.get("capital", 5), "Капитал", ".01", "1000000")
    risk_pct = bounded_number(spec.get("risk_pct", ".005"), "Риск входа", ".00001", ".1")
    total_pct = bounded_number(spec.get("total_risk_pct", ".01"), "Общий риск", ".00001", ".5")
    daily_pct = bounded_number(spec.get("daily_loss_pct", ".02"), "Дневной риск", ".00001", ".5")
    reserve = bounded_number(spec.get("reserve", ".5"), "Резерв", 0, "1000000")
    stop = bounded_number(spec.get("stop_distance_pct", ".01"), "Расстояние до SL", ".00001", ".9")
    rr = bounded_number(spec.get("reward_risk", "2.5"), "Прибыль/риск", ".1", 20)
    fee = bounded_number(spec.get("fee_rate", ".0009"), "Комиссия", 0, ".05")
    slip = bounded_number(spec.get("slippage_bps", 10), "Проскальзывание, bps", 0, 1000) / 10000
    funding = bounded_number(spec.get("funding_hourly", ".0001"), "Funding в час", 0, ".01")
    hold = bounded_number(spec.get("hold_hours", 1), "Удержание, ч", ".01", 720)
    slots = bounded_integer(spec.get("positions", 1), "Позиции", 1, 10)
    minimum = bounded_number(spec.get("min_margin", 1), "Минимальная маржа", 0, "1000000")
    step = bounded_number(spec.get("margin_step", ".01"), "Шаг маржи", ".00000001", 1000)
    if reserve >= capital or risk_pct > total_pct:
        raise ValueError("Резерв должен быть меньше капитала; риск входа не выше общего")
    side = spec.get("side", "long")
    if not isinstance(side, str) or side not in {"long", "short"}:
        raise ValueError("Выберите LONG или SHORT для сценария")
    sign = ONE if side == "long" else -ONE
    entry = ONE + sign * slip
    stop_reference, target_reference = ONE - sign * stop, ONE + sign * stop * rr
    stop_fill, target_fill = (
        stop_reference * (ONE - sign * slip),
        target_reference * (ONE - sign * slip),
    )
    loss_rate = ((entry - stop_fill) * sign + (entry + stop_fill) * fee) / entry + funding * hold
    reward_rate = (
        (target_fill - entry) * sign - (entry + target_fill) * fee
    ) / entry - funding * hold
    break_even = (
        entry * (ONE + fee + funding * hold) / ((ONE - slip) * (ONE - fee)) - ONE
        if side == "long"
        else ONE - entry * (ONE - fee - funding * hold) / ((ONE + slip) * (ONE + fee))
    )
    per_position_budget = min(
        capital * risk_pct, capital * total_pct / slots, capital * daily_pct / slots
    )
    usable = capital - reserve
    margin = min(per_position_budget / loss_rate, usable / (slots * (1 + fee + funding * hold)))
    margin = (margin / step).to_integral_value(rounding=ROUND_FLOOR) * step
    estimated_loss = margin * loss_rate
    reasons = []
    if margin < minimum:
        reasons.append("Минимальный размер не помещается в заданный бюджет")
    if reward_rate <= 0:
        reasons.append("Целевое движение не покрывает издержки")
    if target_reference <= 0:
        reasons.append("Цена целевого выхода неположительна")
    if margin <= 0:
        reasons.append("После округления не осталось допустимого размера")
    aggregate_loss = estimated_loss * slots
    return jsonable(
        {
            "mode": "risk_scenario",
            "leverage": 1,
            "side": side,
            "capital": capital,
            "reserve": reserve,
            "positions": slots,
            "risk_budget_per_position": per_position_budget,
            "margin_per_position": margin,
            "aggregate_margin": margin * slots,
            "estimated_loss_per_position": estimated_loss,
            "aggregate_stop_loss": aggregate_loss,
            "equity_after_all_stops": capital - aggregate_loss,
            "estimated_reward_per_position": margin * reward_rate,
            "net_reward_risk": reward_rate / loss_rate,
            "cost_rate": break_even,
            "break_even_move": break_even,
            "normalized_entry": entry,
            "normalized_stop_fill": stop_fill,
            "normalized_target_fill": target_fill,
            "allowed": not reasons,
            "blockers": reasons,
            "remaining_cash_after_margin": usable - margin * slots,
            "warnings": [
                "Сценарий не меняет сохранённые лимиты и не отправляет заявку.",
                "Модель при плече 1×; минимумы конкретного контракта могут отличаться.",
            ],
        }
    )


def finite_json(value):
    """Reject invalid numeric output before a background job publishes it."""
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Неконечное значение в отчёте")
    if isinstance(value, dict):
        for nested in value.values():
            finite_json(nested)
    elif isinstance(value, list | tuple):
        for nested in value:
            finite_json(nested)
    return value
