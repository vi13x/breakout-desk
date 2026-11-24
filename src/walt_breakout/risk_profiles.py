"""Explicit risk presets. Strategy filters and entry frequency are independent."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from .strategy_catalog import STRATEGY_MODES

PROFILE_IDS = ("low", "medium", "high")
PROFILE_NAMES = {"low": "Низкий", "medium": "Средний", "high": "Высокий"}
DECIMAL_LIMITS = {
    "per_trade_pct": ("0.0005", "0.20", "0.005"),
    "manual_per_trade_pct": ("0.0005", "0.30", "0.005"),
    "total_risk_pct": ("0.001", "0.50", "0.01"),
    "daily_loss_pct": ("0.001", "0.10", "0.02"),
    "max_drawdown_pct": ("0.005", "0.25", "0.05"),
    "max_notional_pct": ("0.01", "0.95", "0.25"),
    "min_position_quote": ("0", "1000", "1.2"),
    "reserve_quote": ("0", "1000", "0.5"),
    "capital_limit": ("0.5", "1000", "5"),
    "min_net_reward_risk": ("1", "5", "1.2"),
}
INTEGER_LIMITS = {
    "max_positions": (1, 10, 1),
    "max_entries_per_day": (1, 100, 3),
    "cooldown_seconds": (0, 86400, 1800),
    "max_hold_minutes": (1, 1440, 60),
    "max_consecutive_losses": (1, 10, 2),
}
RISK_LABELS = {
    "per_trade_pct": "Риск автоматического входа",
    "manual_per_trade_pct": "Риск ручного входа",
    "total_risk_pct": "Общий риск позиций",
    "daily_loss_pct": "Дневной лимит убытка",
    "max_drawdown_pct": "Максимальная просадка",
    "max_notional_pct": "Доля капитала в позициях",
    "reserve_quote": "Свободный резерв",
    "min_position_quote": "Минимальная сумма позиции",
    "capital_limit": "Выделенный капитал",
    "min_net_reward_risk": "Минимальное отношение прибыли к риску",
    "max_positions": "Количество одновременных позиций",
    "max_entries_per_day": "Новых входов в сутки",
    "cooldown_seconds": "Пауза между входами в секундах",
    "max_hold_minutes": "Удержание позиции в минутах",
    "max_consecutive_losses": "Последовательных убытков",
}
RISK_FIELDS = frozenset(DECIMAL_LIMITS) | frozenset(INTEGER_LIMITS)


def profile_id(value):
    if not isinstance(value, str) or value not in PROFILE_IDS:
        raise ValueError("Выберите низкий, средний или высокий риск")
    return value


def profile_defaults(identifier="low", capital_limit="5"):
    identifier = profile_id(identifier)
    risk = {
        **{key: values[2] for key, values in DECIMAL_LIMITS.items()},
        **{key: values[2] for key, values in INTEGER_LIMITS.items()},
    }
    per_trade, total, daily, drawdown, slots, gross = {
        "low": ("0.005", "0.01", "0.02", "0.05", 1, "0.25"),
        "medium": ("0.01", "0.02", "0.04", "0.1", 2, "0.4"),
        "high": ("0.02", "0.04", "0.08", "0.2", 4, "0.6"),
    }[identifier]
    risk.update(
        per_trade_pct=per_trade,
        manual_per_trade_pct=per_trade,
        total_risk_pct=total,
        daily_loss_pct=daily,
        max_drawdown_pct=drawdown,
        max_positions=slots,
        max_notional_pct=gross,
    )
    capital = _decimal_setting("capital_limit", capital_limit)
    parts = Decimal(capital).as_tuple()
    tenth = Decimal((parts.sign, parts.digits, parts.exponent - 1))
    risk.update(capital_limit=capital, reserve_quote=_decimal_setting("reserve_quote", tenth))
    return risk


def default_policy():
    return {
        "max_positions": 1,
        "analysis_interval_seconds": 1,
        "strategy_mode": "auto_adaptive",
        "risk": profile_defaults(),
    }


def legacy_default_policy():
    policy = default_policy()
    policy["strategy_mode"] = "breakout"
    policy["risk"]["max_notional_pct"] = "0.4"
    return policy


def _decimal_setting(name, value):
    if isinstance(value, bool) or not isinstance(value, str | int | float | Decimal):
        raise ValueError(f"Некорректное значение: {RISK_LABELS[name]}")
    text = str(value)
    if len(text) > 96:
        raise ValueError(f"Некорректное значение: {RISK_LABELS[name]}")
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        raise ValueError(f"Некорректное значение: {RISK_LABELS[name]}") from None
    lower, upper, _ = DECIMAL_LIMITS[name]
    if not number.is_finite() or not Decimal(lower) <= number <= Decimal(upper):
        raise ValueError(f"{RISK_LABELS[name]}: допустимый диапазон {lower}–{upper}")
    if number and number.adjusted() < -18:
        raise ValueError(f"{RISK_LABELS[name]}: слишком малая точность")
    normalized = format(number, "f") if number else "0"
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")
    if len(normalized) > 64:
        raise ValueError(f"{RISK_LABELS[name]}: слишком большая точность")
    return normalized


def _integer_setting(name, value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,6}", value.strip()):
        value = int(value.strip())
    lower, upper, _ = INTEGER_LIMITS[name]
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{RISK_LABELS[name]}: требуется целое число от {lower} до {upper}")
    return value


def position_limit(value):
    return _integer_setting("max_positions", value)


def validate_policy(values, current=None):
    """Merge only declared risk/strategy fields; no execution flags or URLs."""
    if not isinstance(values, dict) or values.keys() - {
        "max_positions",
        "analysis_interval_seconds",
        "strategy_mode",
        "risk",
    }:
        raise ValueError("Неизвестное поле настройки стратегии или риска")
    base = default_policy() if current is None else current
    policy = {
        key: base[key] for key in ("max_positions", "analysis_interval_seconds", "strategy_mode")
    }
    policy["risk"] = dict(base["risk"])
    if "analysis_interval_seconds" in values and (
        type(values["analysis_interval_seconds"]) is not int
        or values["analysis_interval_seconds"] != 1
    ):
        raise ValueError("Интервал анализа фиксирован: одна секунда")
    if "strategy_mode" in values:
        mode = values["strategy_mode"]
        if not isinstance(mode, str) or mode.strip() not in STRATEGY_MODES:
            raise ValueError("Неизвестная торговая стратегия")
        policy["strategy_mode"] = mode.strip()
    patch = values.get("risk", {})
    if not isinstance(patch, dict) or patch.keys() - RISK_FIELDS:
        raise ValueError("Неизвестное поле риска")
    for name, value in patch.items():
        policy["risk"][name] = (
            _decimal_setting(name, value)
            if name in DECIMAL_LIMITS
            else _integer_setting(name, value)
        )
    if "max_positions" in values:
        maximum = position_limit(values["max_positions"])
        if "max_positions" in patch and maximum != policy["risk"]["max_positions"]:
            raise ValueError("Лимиты позиций в настройках не совпадают")
        policy["risk"]["max_positions"] = maximum
    risk = policy["risk"]
    if max(Decimal(risk["per_trade_pct"]), Decimal(risk["manual_per_trade_pct"])) > Decimal(
        risk["total_risk_pct"]
    ):
        raise ValueError("Риск одного входа не должен превышать общий риск")
    if Decimal(risk["daily_loss_pct"]) > Decimal(risk["max_drawdown_pct"]):
        raise ValueError("Дневной лимит убытка не должен превышать лимит просадки")
    if Decimal(risk["reserve_quote"]) >= Decimal(risk["capital_limit"]):
        raise ValueError("Резерв должен быть меньше выделенного капитала")
    policy["max_positions"] = risk["max_positions"]
    policy["analysis_interval_seconds"] = 1
    return policy
