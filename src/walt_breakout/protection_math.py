"""Decimal conversion of gross PnL as a percentage of committed quote margin."""

from __future__ import annotations

import re
from decimal import ROUND_FLOOR, Decimal

from .models import dec

PERCENT = re.compile(r"(?:[0-9]{1,8}(?:\.[0-9]{1,18})?|\.[0-9]{1,18})\Z")
BASIS = "gross_pnl_on_committed_quote_margin"


def canonical(value):
    return format(dec(value).normalize(), "f")


def percent(value, label):
    if not isinstance(value, str) or not PERCENT.fullmatch(value.strip()):
        raise ValueError(f"{label}: требуется положительное десятичное число в процентах")
    number = dec(value.strip())
    if not 0 < number <= 10_000:
        raise ValueError(f"{label}: допустимо больше нуля и не более 10000%")
    return canonical(number)


def protection_intent(raw, action="open"):
    mode = raw.get("protection_mode", "price")
    if not isinstance(mode, str) or mode not in {"price", "margin_roi_percent"}:
        raise ValueError("Выберите цены либо проценты от маржи")
    if mode == "price":
        if any(raw.get(key) not in (None, "") for key in ("stop_pct", "target_pct")):
            raise ValueError("Нельзя смешивать цены SL/TP и проценты от маржи")
        return None
    if action == "close":
        raise ValueError("Для закрытия позиции режим SL/TP не задаётся")
    if any(raw.get(key) not in (None, "") for key in ("stop", "target")):
        raise ValueError("Нельзя смешивать цены SL/TP и проценты от маржи")
    result = {"mode": mode, "basis": BASIS}
    for key in ("stop_pct", "target_pct"):
        value = raw.get(key)
        result[key] = None if value in (None, "") else percent(value, key)
    if action == "open" and any(result[key] is None for key in ("stop_pct", "target_pct")):
        raise ValueError("Для открытия нужны положительные SL% и TP% от маржи")
    if not any(result[key] is not None for key in ("stop_pct", "target_pct")):
        raise ValueError("Укажите хотя бы один процент защиты")
    return result


def convert_margin_roi(
    side,
    entry,
    quantity,
    margin,
    intent,
    *,
    quote_currency=None,
    estimated=True,
    fee_rate="0",
    slippage="0",
    funding_hourly="0",
    hold_minutes=60,
    existing_stop=None,
    existing_target=None,
    entry_fee_included_in_margin=False,
):
    """Freeze conversion inputs; returned SL/TP are prices, never percentage promises."""
    if side not in {"long", "short"}:
        raise ValueError("Выберите LONG или SHORT")
    entry, quantity, margin = map(dec, (entry, quantity, margin))
    if min(entry, quantity, margin) <= 0:
        raise ValueError("Для процентов нужны проверенные вход, количество и маржа")
    intent = protection_intent(
        {
            "protection_mode": "margin_roi_percent",
            "stop_pct": intent.get("stop_pct"),
            "target_pct": intent.get("target_pct"),
        },
        "protect",
    )
    fee, slip, funding = map(dec, (fee_rate, slippage, funding_hourly))
    if not 0 <= fee < 1 or not 0 <= slip < 1 or funding < 0 or not 1 <= hold_minutes <= 1440:
        raise ValueError("Некорректная модель издержек защиты")
    sign = Decimal(1) if side == "long" else Decimal(-1)
    result = {
        **intent,
        "entry": canonical(entry),
        "quantity": canonical(quantity),
        "margin": canonical(margin),
        "quote_currency": quote_currency,
        "estimated": bool(estimated),
        "fee_rate": canonical(fee),
        "slippage": canonical(slip),
        "funding_hourly": canonical(funding),
        "hold_minutes": hold_minutes,
        "entry_fee_included_in_margin": entry_fee_included_in_margin
        if type(entry_fee_included_in_margin) is bool
        else None,
        "cost_note": "Gross PnL before fees/funding; net values are conservative cost estimates",
    }
    carry = quantity * entry * funding * Decimal(hold_minutes) / 60
    for leg, direction, existing in (("stop", -1, existing_stop), ("target", 1, existing_target)):
        fraction = intent[leg + "_pct"]
        if fraction is None:
            level = None if existing in (None, "") else dec(existing)
        else:
            distance = margin * dec(fraction) / 100 / quantity
            level = entry + sign * direction * distance
        if level is not None and level <= 0:
            raise ValueError("Процент защиты приводит к неположительной цене")
        if level is None:
            result[leg + "_price"] = None
            result[leg + "_gross_pnl"] = None
            result["estimated_net_pnl_at_" + leg] = None
            result["estimated_costs_at_" + leg] = None
            continue
        gross = quantity * (level - entry) * sign
        result[leg + "_gross_target"] = (
            canonical(margin * dec(fraction) / 100 * direction) if fraction is not None else None
        )
        result[leg + "_price_rounding_pnl_difference"] = (
            canonical(gross - margin * dec(fraction) / 100 * direction)
            if fraction is not None
            else None
        )
        fill = level * (1 - sign * slip)
        net = quantity * (fill - entry) * sign - quantity * (entry + fill) * fee - carry
        result[leg + "_price"] = canonical(level)
        result[leg + "_gross_pnl"] = canonical(gross)
        result["estimated_net_pnl_at_" + leg] = canonical(net)
        result["estimated_costs_at_" + leg] = canonical(gross - net)
    return result


def _manual_amount_roi_open(
    contract, side, reference, available, risk, intent, requested_amount, quote_currency
):
    """Keep the owner's explicit margin; apply wallet and venue constraints only."""
    amount = dec(requested_amount)
    if amount <= 0 or amount != amount.quantize(Decimal(".01"), rounding=ROUND_FLOOR):
        raise ValueError("Сумма маржи должна быть положительной с точностью до 0.01")
    fee, slip = dec(contract["taker_fee_pct"]), dec(contract["price_slippage"])
    step, minimum = dec(contract["step_size"]), dec(contract["min_size_base"])
    minimum_quote, maximum_quote = dec(contract["min_size_quote"]), dec(contract["max_size_quote"])
    if minimum_quote < 0 or maximum_quote <= 0 or minimum_quote > maximum_quote:
        raise ValueError("Некорректные ограничения суммы контракта")
    if amount > available:
        raise ValueError("Указанная сумма превышает доступный баланс Walt")
    if not minimum_quote <= amount <= maximum_quote:
        raise ValueError("Указанная сумма находится вне минимума или максимума контракта Walt")
    sign = Decimal(1) if side == "long" else Decimal(-1)
    entry = reference * (1 + sign * slip)
    quantity = (amount / (1 + fee) / entry / step).to_integral_value(rounding=ROUND_FLOOR) * step
    if quantity < minimum:
        raise ValueError("После округления количество ниже минимума контракта Walt")
    funding = max(abs(dec(contract.get("funding_rate_hourly", 0))), risk.funding_hourly)
    conversion = convert_margin_roi(
        side,
        entry,
        quantity,
        amount,
        intent,
        quote_currency=quote_currency,
        estimated=True,
        fee_rate=fee,
        slippage=slip,
        funding_hourly=funding,
        hold_minutes=risk.max_hold_minutes,
        entry_fee_included_in_margin=True,
    )
    stop, target = dec(conversion["stop_price"]), dec(conversion["target_price"])
    if not (stop < reference < target if side == "long" else target < reference < stop):
        raise ValueError(
            "SL/TP по процентам с учётом проскальзывания находятся вне нужных сторон цены"
        )
    loss = -dec(conversion["estimated_net_pnl_at_stop"])
    reward = dec(conversion["estimated_net_pnl_at_target"])
    warnings = [
        "Ручная сумма: лимиты стратегии на размер, риск и отношение прибыли к риску отключены"
    ]
    allocation = min(available, risk.capital_limit)
    if loss > allocation * risk.manual_per_trade_pct:
        warnings.append("Расчётный убыток по SL выше настроенного риска ручного входа")
    if reward < loss * risk.min_net_reward_risk:
        warnings.append("Отношение прибыли к риску после издержек ниже настройки стратегии")
    if reward <= 0:
        warnings.append("Расчётный результат при TP после издержек неположительный")
    return {
        "amount": canonical(amount),
        "requested_amount": canonical(amount),
        "leverage": 1,
        "estimated_base": canonical(quantity),
        "estimated_risk": canonical(loss),
        "estimated_reward": canonical(reward),
        "risk_budget": None,
        "manual_limits_override": True,
        "validation_policy": "manual_explicit_amount",
        "risk_warnings": warnings,
        "reference": canonical(reference),
        "stop": canonical(stop),
        "target": canonical(target),
        "fee_rate": canonical(fee),
        "slippage": canonical(slip),
        "funding_hourly": canonical(funding),
        "protection": conversion,
    }


def plan_margin_roi_open(
    contract,
    side,
    reference,
    available,
    risk,
    intent,
    *,
    capital=None,
    risk_left=None,
    notional_left=None,
    requested_amount=None,
    quote_currency=None,
    manual=False,
):
    """Analytical upper bound on committed quote A followed by exact floor validation.

    q*entry <= A/(1+fee). This gives a quantity-independent upper bound on net
    stop loss per A even when qty-step rounding makes margin/q circular.
    """
    if type(manual) is not bool:
        raise ValueError("Некорректный режим ручной заявки")
    if side not in {"long", "short"}:
        raise ValueError("Выберите LONG или SHORT")
    intent = protection_intent(
        {
            "protection_mode": "margin_roi_percent",
            "stop_pct": intent.get("stop_pct"),
            "target_pct": intent.get("target_pct"),
        }
    )
    reference, available = map(dec, (reference, available))
    if reference <= 0 or available < 0:
        raise ValueError("Не проверены цена и доступный баланс")
    if contract.get("venue_status") != "active" or contract.get("is_active") is not True:
        raise ValueError("Контракт Walt сейчас недоступен")
    fee, slip = dec(contract["taker_fee_pct"]), dec(contract["price_slippage"])
    step, minimum = dec(contract["step_size"]), dec(contract["min_size_base"])
    if not 0 <= fee < 1 or not 0 <= slip < 1 or min(step, minimum) <= 0:
        raise ValueError("Некорректные ограничения контракта")
    if manual and requested_amount not in (None, ""):
        return _manual_amount_roi_open(
            contract, side, reference, available, risk, intent, requested_amount, quote_currency
        )
    sign = Decimal(1) if side == "long" else Decimal(-1)
    entry = reference * (1 + sign * slip)
    funding = max(abs(dec(contract.get("funding_rate_hourly", 0))), risk.funding_hourly)
    carry_rate = funding * Decimal(risk.max_hold_minutes) / 60
    base_cost = slip + (2 - sign * slip) * fee + carry_rate
    loss_per_margin = base_cost / (1 + fee) + dec(intent["stop_pct"]) / 100 * (1 - sign * slip) * (
        1 - sign * fee
    )
    allocation = min(available if capital is None else dec(capital), risk.capital_limit)
    cash = min(available, allocation) - risk.reserve_quote
    budget = min(
        allocation * risk.per_trade_pct,
        allocation * risk.total_risk_pct if risk_left is None else dec(risk_left),
    )
    nominal = min(
        allocation * risk.max_notional_pct,
        allocation * risk.max_notional_pct if notional_left is None else dec(notional_left),
    )
    if min(cash, budget, nominal, loss_per_margin) <= 0:
        raise ValueError("Нет доступного капитала или бюджета риска")
    ceiling = min(
        budget / loss_per_margin,
        nominal * (1 + fee),
        cash / (1 + carry_rate / (1 + fee)),
        dec(contract["max_size_quote"]),
    ).quantize(Decimal(".01"), rounding=ROUND_FLOOR)
    if requested_amount not in (None, ""):
        amount = dec(requested_amount)
        if amount <= 0 or amount != amount.quantize(Decimal(".01"), rounding=ROUND_FLOOR):
            raise ValueError("Сумма маржи должна быть положительной с точностью до 0.01")
        if amount > ceiling:
            raise ValueError("Указанная сумма превышает допустимый размер по риску или балансу")
    else:
        amount = ceiling
    quantity = (amount / (1 + fee) / entry / step).to_integral_value(rounding=ROUND_FLOOR) * step
    if quantity < minimum or amount < dec(contract["min_size_quote"]):
        raise ValueError("Минимум Walt не помещается в лимиты доступного капитала и риска")
    conversion = convert_margin_roi(
        side,
        entry,
        quantity,
        amount,
        intent,
        quote_currency=quote_currency,
        estimated=True,
        fee_rate=fee,
        slippage=slip,
        funding_hourly=funding,
        hold_minutes=risk.max_hold_minutes,
        entry_fee_included_in_margin=True,
    )
    stop, target = dec(conversion["stop_price"]), dec(conversion["target_price"])
    if not (stop < reference < target if side == "long" else target < reference < stop):
        raise ValueError(
            "SL/TP по процентам с учётом проскальзывания находятся вне нужных сторон цены"
        )
    loss = -dec(conversion["estimated_net_pnl_at_stop"])
    reward = dec(conversion["estimated_net_pnl_at_target"])
    if loss <= 0 or reward < loss * risk.min_net_reward_risk:
        raise ValueError("Потенциал после комиссий и проскальзывания ниже лимита")
    carry = quantity * entry * carry_rate
    if loss > budget or quantity * entry > nominal or amount + carry > cash:
        raise ValueError("Расчётный риск или сумма превышает лимит")
    return {
        "amount": canonical(amount),
        "leverage": 1,
        "estimated_base": canonical(quantity),
        "estimated_risk": canonical(loss),
        "risk_budget": canonical(budget),
        "reference": canonical(reference),
        "stop": canonical(stop),
        "target": canonical(target),
        "fee_rate": canonical(fee),
        "slippage": canonical(slip),
        "funding_hourly": canonical(funding),
        "protection": conversion,
    }


def validate_frozen_roi_open(
    contract,
    side,
    reference,
    available,
    risk,
    preview,
    *,
    capital=None,
    risk_left=None,
    notional_left=None,
    quote_currency=None,
    manual=False,
):
    """Validate fixed prices/amount again; never rebase the owner's ROI conversion."""
    if type(manual) is not bool:
        raise ValueError("Некорректный режим ручной заявки")
    manual_override = preview.get("manual_limits_override") is True
    if manual_override and not manual:
        raise ValueError("Ручной размер нельзя подтвердить в автоматическом режиме")
    protection = preview.get("protection")
    if not isinstance(protection, dict) or protection.get("basis") != BASIS:
        raise ValueError("Нет зафиксированного расчёта защиты")
    if protection.get("quote_currency") != quote_currency:
        raise ValueError("Валюта счёта изменилась; нужен новый предпросмотр")
    reference, available = map(dec, (reference, available))
    amount, stop, target = map(dec, (preview["amount"], preview["stop"], preview["target"]))
    if manual_override and (
        preview.get("validation_policy") != "manual_explicit_amount"
        or preview.get("requested_amount") in (None, "")
        or dec(preview["requested_amount"]) != amount
        or amount != amount.quantize(Decimal(".01"), rounding=ROUND_FLOOR)
    ):
        raise ValueError("Не зафиксирована явная ручная сумма; нужен новый предпросмотр")
    sign = Decimal(1) if side == "long" else Decimal(-1)
    fee, slip = dec(contract["taker_fee_pct"]), dec(contract["price_slippage"])
    step = dec(contract["step_size"])
    if side not in {"long", "short"} or not 0 <= fee < 1 or not 0 <= slip < 1 or step <= 0:
        raise ValueError("Ограничения контракта изменились")
    if contract.get("venue_status") != "active" or contract.get("is_active") is not True:
        raise ValueError("Контракт Walt сейчас недоступен")
    entry = reference * (1 + sign * slip)
    quantity = (amount / (1 + fee) / entry / step).to_integral_value(rounding=ROUND_FLOOR) * step
    if quantity != dec(protection["quantity"]):
        raise ValueError("Расчётное количество изменилось; нужен новый предпросмотр ROI")
    if min(entry, amount, stop, target, quantity) <= 0 or not (
        stop < reference < target and stop < entry < target
        if side == "long"
        else target < reference < stop and target < entry < stop
    ):
        raise ValueError("Зафиксированные уровни не подходят к текущей цене")
    if manual_override:
        if (
            amount > available
            or quantity < dec(contract["min_size_base"])
            or amount < dec(contract["min_size_quote"])
            or amount > dec(contract["max_size_quote"])
        ):
            raise ValueError("Доступный баланс или ограничения контракта изменились")
        return {"amount": preview["amount"]}
    funding = max(abs(dec(contract.get("funding_rate_hourly", 0))), risk.funding_hourly)
    carry = quantity * entry * funding * Decimal(risk.max_hold_minutes) / 60
    stop_fill, target_fill = stop * (1 - sign * slip), target * (1 - sign * slip)
    loss = quantity * ((entry - stop_fill) * sign + (entry + stop_fill) * fee) + carry
    reward = quantity * ((target_fill - entry) * sign - (entry + target_fill) * fee) - carry
    allocation = min(available if capital is None else dec(capital), risk.capital_limit)
    budget = min(
        allocation * risk.per_trade_pct,
        allocation * risk.total_risk_pct if risk_left is None else dec(risk_left),
    )
    nominal = min(
        allocation * risk.max_notional_pct,
        allocation * risk.max_notional_pct if notional_left is None else dec(notional_left),
    )
    cash = min(available, allocation) - risk.reserve_quote
    if (
        loss <= 0
        or loss > budget
        or reward < loss * risk.min_net_reward_risk
        or quantity * entry > nominal
        or amount + carry > cash
        or quantity < dec(contract["min_size_base"])
        or amount < dec(contract["min_size_quote"])
        or amount > dec(contract["max_size_quote"])
    ):
        raise ValueError("Допустимый риск или ограничения ROI изменились; нужен новый предпросмотр")
    return {"amount": preview["amount"]}
