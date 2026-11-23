"""Pure Walt entry planning: validation, quote-margin sizing and expiry parsing.

No I/O, no locks and no mutable state: every function is deterministic and can be
tested in isolation. ``live_execution`` re-exports these names for compatibility.
"""

from __future__ import annotations

import time
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal

from .models import dec


class LiveBlocked(ValueError):
    pass


def millis():
    return time.time_ns() // 1_000_000


def expiry_ms(value):
    if isinstance(value, bool):
        raise LiveBlocked("Некорректный срок предпросмотра")
    if isinstance(value, int | float):
        return int(value if value > 10_000_000_000 else value * 1000)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return int(parsed.timestamp() * 1000)
    except (ValueError, TypeError):
        raise LiveBlocked("Walt не сообщил срок действия предпросмотра") from None


def available_balance(payload):
    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    if not isinstance(accounts, list):
        raise LiveBlocked("Не удалось проверить баланс Walt")
    for currency in ("USDT", "USDC"):
        rows = [r for r in accounts if isinstance(r, dict) and r.get("currency") == currency]
        if len(rows) == 1:
            amount = dec(rows[0]["balance_available"])
            if amount < 0:
                raise LiveBlocked("Доступный баланс отрицательный")
            return currency, amount
    raise LiveBlocked("В ответе Walt нет доступного баланса USDT/USDC")


def plan_open(
    contract,
    side,
    reference,
    stop,
    target,
    available,
    risk,
    capital_limit=None,
    *,
    capital=None,
    risk_left=None,
    notional_left=None,
    requested_amount=None,
    manual=False,
):
    """Conservative quote-margin sizing using Walt's documented amount units.

    No bid/ask or fill is invented: `reference` is Walt's latest 1m-close rate.
    Contract slippage is applied adversely to both entry and protective exit.
    """
    if side not in {"long", "short"}:
        raise LiveBlocked("Выберите LONG или SHORT")
    reference, stop, target, available = map(dec, (reference, stop, target, available))
    if min(reference, stop, target) <= 0:
        raise LiveBlocked("Цены должны быть положительными")
    if not (stop < reference < target if side == "long" else target < reference < stop):
        raise LiveBlocked("SL/TP находятся с неверной стороны цены")
    if contract.get("venue_status") != "active" or contract.get("is_active") is not True:
        raise LiveBlocked("Контракт Walt сейчас недоступен")
    fee, slip = dec(contract["taker_fee_pct"]), dec(contract["price_slippage"])
    step, minimum = dec(contract["step_size"]), dec(contract["min_size_base"])
    floor_quote = max(
        dec(contract["min_size_quote"]), dec(getattr(risk, "min_position_quote", "0"))
    )
    if not 0 <= fee < 1 or not 0 <= slip < 1 or step <= 0 or minimum <= 0:
        raise LiveBlocked("Некорректные ограничения контракта")
    sign = Decimal(1) if side == "long" else Decimal(-1)
    entry = reference * (1 + sign * slip)
    stop_fill, target_fill = stop * (1 - sign * slip), target * (1 - sign * slip)
    if not (stop < entry < target if side == "long" else target < entry < stop):

        def display(value):
            return format(value.normalize(), "f")

        order = "SL < вход < TP" if side == "long" else "TP < вход < SL"
        raise LiveBlocked(
            "После проскальзывания защитные уровни не подходят. "
            f"{side.upper()}: референс {display(reference)}; "
            f"неблагоприятное проскальзывание в расчёте {display(slip * 100)}%; "
            f"расчётный вход {display(entry)}, SL {display(stop)}, TP {display(target)}. "
            f"Требуется {order}. Размер заявки не рассчитан; подтверждение недоступно."
        )
    funding_rate = max(abs(dec(contract.get("funding_rate_hourly", "0"))), risk.funding_hourly)
    carry = entry * funding_rate * Decimal(risk.max_hold_minutes) / 60
    loss = (entry - stop_fill) * sign + (entry + stop_fill) * fee + carry
    reward = (target_fill - entry) * sign - (entry + target_fill) * fee - carry
    if manual and requested_amount not in (None, ""):
        amount = dec(requested_amount)
        if amount <= 0 or amount != amount.quantize(Decimal("0.01"), rounding=ROUND_FLOOR):
            raise LiveBlocked("Сумма маржи должна быть положительной с точностью до 0.01")
        if amount > available:
            raise LiveBlocked("Сумма маржи превышает доступный баланс Walt")
        if not dec(contract["min_size_quote"]) <= amount <= dec(contract["max_size_quote"]):
            raise LiveBlocked("Сумма маржи находится вне ограничений контракта Walt")
        quantity = (amount / (1 + fee) / entry / step).to_integral_value(
            rounding=ROUND_FLOOR
        ) * step
        if quantity < minimum:
            raise LiveBlocked("Количество меньше минимума контракта Walt")
        warnings = ["Ручная сумма: ограничения стратегии не применяются."]
        if reward < loss * risk.min_net_reward_risk:
            warnings.append("Отношение прибыли к риску ниже фильтра автобота.")
        if reward <= 0:
            warnings.append("Оценка результата по TP после издержек неположительная.")
        return {
            "amount": str(amount),
            "leverage": 1,
            "estimated_base": str(quantity),
            "estimated_risk": str(quantity * loss),
            "estimated_reward": str(quantity * reward),
            "risk_budget": None,
            "reference": str(reference),
            "stop": str(stop),
            "target": str(target),
            "fee_rate": str(fee),
            "slippage": str(slip),
            "funding_hourly": str(funding_rate),
            "manual_limits_override": True,
            "validation_policy": "manual_explicit_amount",
            "risk_warnings": warnings,
        }
    if loss <= 0 or reward < loss * risk.min_net_reward_risk:
        raise LiveBlocked("Потенциал после комиссий и проскальзывания ниже лимита")
    limit = (
        risk.capital_limit if capital_limit is None else min(dec(capital_limit), risk.capital_limit)
    )
    capital = min(available if capital is None else dec(capital), limit)
    cash = min(available, capital) - risk.reserve_quote
    if cash <= 0:
        raise LiveBlocked("Недостаточно средств с учётом резерва")
    budget = min(
        capital * risk.per_trade_pct,
        capital * risk.total_risk_pct if risk_left is None else dec(risk_left),
    )
    nominal = min(
        capital * risk.max_notional_pct,
        capital * risk.max_notional_pct if notional_left is None else dec(notional_left),
    )
    if min(budget, nominal) <= 0:
        raise LiveBlocked("Общий риск или сумма открытых позиций достигли лимита")
    quantity = min(budget / loss, nominal / entry, cash / (entry * (1 + fee) + carry))
    quantity = (quantity / step).to_integral_value(rounding=ROUND_FLOOR) * step
    # In the API amount is committed quote margin, including the entry fee, not base quantity.
    amount = (quantity * entry * (1 + fee)).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
    if requested_amount not in (None, ""):
        requested = dec(requested_amount)
        if requested <= 0 or requested > amount:
            raise LiveBlocked("Указанная сумма превышает допустимый размер по риску или балансу")
        if requested != requested.quantize(Decimal("0.01"), rounding=ROUND_FLOOR):
            raise LiveBlocked("Сумма маржи должна содержать не более двух знаков после запятой")
        amount = requested
    if requested_amount in (None, ""):
        # Automatic sizing must respect the configured floor; never silently
        # increase risk to reach it. An explicit manual amount stays authoritative.
        if amount < floor_quote:
            raise LiveBlocked(
                f"Минимум позиции {floor_quote} USDT не помещается в лимиты капитала и риска"
            )
    worst_base = (amount / (1 + fee) / entry / step).to_integral_value(rounding=ROUND_FLOOR) * step
    if worst_base < minimum:
        raise LiveBlocked("Минимум Walt не помещается в лимиты доступного капитала и риска")
    if amount > dec(contract["max_size_quote"]) or amount > cash:
        raise LiveBlocked("Превышен лимит суммы")
    estimated_risk = worst_base * loss
    if estimated_risk > budget:
        raise LiveBlocked("Расчётный риск превышает лимит")
    return {
        "amount": str(amount),
        "leverage": 1,
        "estimated_base": str(worst_base),
        "estimated_risk": str(estimated_risk),
        "risk_budget": str(budget),
        "reference": str(reference),
        "stop": str(stop),
        "target": str(target),
        "fee_rate": str(fee),
        "slippage": str(slip),
        "funding_hourly": str(funding_rate),
    }
