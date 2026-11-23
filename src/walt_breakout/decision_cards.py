"""Read-only decision histories. Venue acknowledgements are never invented fills."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from .adaptive_engine import CANDIDATE_MODES
from .strategy_catalog import STRATEGY_MODES

PROFILES = ("guarded", "isolated", "catalog", "pro")
MAX_EVENTS = 10_000
MAX_PAYLOAD = 131_072
MAX_TIMESTAMP = 253_402_300_799_999
SYMBOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
CARD_ID = re.compile(r"dc-(?:paper-(?:guarded|isolated|catalog|pro)|walt)-[a-f0-9]{24}")
STATES = {
    "signal",
    "skipped",
    "open",
    "closed",
    "prepared",
    "submitted",
    "executing",
    "confirmed",
    "uncertain",
    "cancelled",
    "expired",
    "rejected",
    "unknown",
}
KINDS = {"signal", "entry_skipped", "paper_open", "paper_close", "paper_protection"}
PARAMETERS = {
    "lookback",
    "atr_period",
    "volume_multiplier",
    "buffer_atr",
    "stop_atr",
    "reward_risk",
    "min_atr_pct",
    "max_atr_pct",
    "min_body_fraction",
    "ema_fast",
    "ema_slow",
}
RISK_FIELDS = {
    "capital_limit",
    "per_trade_pct",
    "manual_per_trade_pct",
    "total_risk_pct",
    "daily_loss_pct",
    "max_drawdown_pct",
    "max_notional_pct",
    "reserve_quote",
    "max_positions",
    "max_entries_per_day",
    "max_hold_minutes",
    "max_consecutive_losses",
    "cooldown_seconds",
    "max_spread_bps",
    "max_entry_deviation_bps",
    "fee_rate",
    "slippage_bps",
    "funding_hourly",
    "min_net_reward_risk",
}
ADVANCED = {
    "enabled",
    "rsi_period",
    "rsi_long_min",
    "rsi_long_max",
    "rsi_short_min",
    "rsi_short_max",
    "min_efficiency",
    "min_trend_atr",
    "min_score",
}
FEED = {"candle_grace_ms", "max_quote_age_ms", "max_signal_age_ms", "max_clock_skew_ms"}
METRICS = {
    "ready",
    "bars",
    "bars_required",
    "last_closed_ms",
    "score",
    "close",
    "support",
    "resistance",
    "atr_pct",
    "relative_volume",
    "breakout_relative_volume",
    "ema_fast",
    "ema_slow",
    "ema_separation_atr",
    "rsi",
    "efficiency",
    "range_width_atr",
    "breakout_body_fraction",
    "directional_closes",
    "distance_pct",
    "confirmation_closes",
}
REASONS = {
    "below_minimum_under_risk_limit": "Размер ниже минимума при выбранном риске",
    "no_risk_or_cash_budget": "Недостаточно бюджета риска или свободных средств",
    "insufficient_net_reward_risk": "Недостаточное отношение цели к риску после издержек",
    "position_limit": "Достигнут лимит открытых позиций",
    "already_open": "По инструменту уже есть позиция",
    "cooldown": "Действует пауза после сделки",
    "daily_entry_limit": "Достигнут дневной лимит входов",
    "consecutive_losses": "Достигнут лимит последовательных убытков",
    "daily_loss_limit": "Достигнут дневной лимит потерь",
    "max_drawdown": "Достигнут лимит просадки",
    "nonpositive_equity": "Капитал неположительный",
    "feed_not_ready": "Поток рынка ещё не готов",
    "missing_quote": "Нет котировки",
    "stale_signal": "Сигнал устарел",
    "stale_or_future_quote": "Котировка устарела или имеет будущее время",
    "quote_symbol_mismatch": "Инструмент котировки не совпал",
    "wide_spread": "Спред превышает лимит",
    "price_moved": "Цена ушла от сигнала",
    "entries_paused": "Новые входы на паузе",
    "automatic_entries_paused": "Автоматические входы на паузе",
    "external_account_not_reconciled": "Внешняя экспозиция не сверена",
    "external_position_on_symbol": "Известна внешняя позиция по инструменту",
    "invalid_long_protection": "Уровни защиты LONG не прошли проверку",
    "invalid_short_protection": "Уровни защиты SHORT не прошли проверку",
    "kill_switch": "Аварийная остановка",
    "advanced_history_not_ready": "История фильтров не прогрета",
    "advanced_momentum": "Не пройден фильтр импульса",
    "advanced_trend": "Не пройден фильтр тренда",
    "advanced_chop": "Не пройден фильтр эффективности движения",
    "advanced_quality": "Не пройден порог качества",
    "stop_loss": "Сработал stop-loss",
    "bar_stop_loss": "Stop-loss по закрытой свече",
    "take_profit": "Сработал take-profit",
    "bar_take_profit": "Take-profit по закрытой свече",
    "time_exit": "Закрытие по времени",
    "bar_time_exit": "Закрытие по времени свечи",
    "manual_close": "Ручное закрытие",
}


def _number(value, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, str | int | float | Decimal):
        return None
    if len(str(value)) > 96:
        return None
    try:
        number = Decimal(str(value))
        if not number.is_finite() or abs(number) > Decimal("1e30"):
            return None
        if number and number.adjusted() < -30:
            return None
        if positive and number <= 0:
            return None
        return str(number)
    except (ValueError, InvalidOperation):
        return None


def _stamp(value):
    return value if type(value) is int and 0 <= value <= MAX_TIMESTAMP else None


def _numeric_fields(raw, allowed):
    if not isinstance(raw, dict):
        return {}
    result = {}
    for key in sorted(allowed):
        value = raw.get(key)
        if type(value) is bool:
            if key in {"enabled", "ready", "directional_closes"}:
                result[key] = value
        elif type(value) is int and _number(value) is not None:
            result[key] = value
        elif (value := _number(value)) is not None:
            result[key] = value
    return result


def _symbol(value):
    return value if isinstance(value, str) and SYMBOL.fullmatch(value) else None


def _strategy(value):
    return value if isinstance(value, str) and value in (*STRATEGY_MODES, "manual_ticket") else None


def _adaptive_evidence(raw, strategy, quality):
    if strategy not in CANDIDATE_MODES or type(quality) is not int or not 0 <= quality <= 100:
        return None
    allowed_regimes = {"trend", "range", "transition"}
    existing = raw.get("adaptive")
    if isinstance(existing, dict):
        if (
            existing.get("engine") != "auto_adaptive"
            or existing.get("scenario") != strategy
            or type(existing.get("quality")) is not int
            or existing.get("quality") != quality
        ):
            return None
        regime = existing.get("regime")
        if not isinstance(regime, str) or regime not in allowed_regimes:
            return None
        result = {
            "engine": "auto_adaptive",
            "scenario": strategy,
            "regime": regime,
            "quality": quality,
        }
        score = _number(existing.get("family_score"))
        if score is not None and 0 <= Decimal(score) <= 100:
            result["family_score"] = score
        return result
    lines = raw.get("explanation")
    if (
        not isinstance(lines, list | tuple)
        or len(lines) > 32
        or any(not isinstance(line, str) or len(line) > 300 for line in lines)
    ):
        return None
    if "adaptive:auto_adaptive" not in lines:
        return None
    scenarios = [line.removeprefix("scenario:") for line in lines if line.startswith("scenario:")]
    regimes = [line.removeprefix("regime:") for line in lines if line.startswith("regime:")]
    if scenarios != [strategy] or len(regimes) != 1 or regimes[0] not in allowed_regimes:
        return None
    result = {
        "engine": "auto_adaptive",
        "scenario": strategy,
        "regime": regimes[0],
        "quality": quality,
    }
    scores = [line for line in lines if line.startswith("quality:")]
    if scores:
        if len(scores) != 1:
            return None
        match = re.fullmatch(
            r"quality:([0-9]{1,3})/100; family_score:([0-9]{1,3}(?:\.[0-9]{1,28})?)", scores[0]
        )
        if match is None or int(match[1]) != quality or not 0 <= Decimal(match[2]) <= 100:
            return None
        result["family_score"] = str(Decimal(match[2]))
    return result


def _signal(raw):
    if not isinstance(raw, dict):
        return None
    symbol, side, interval = _symbol(raw.get("symbol")), raw.get("side"), raw.get("interval")
    end = _stamp(raw.get("end_ms"))
    if (
        symbol is None
        or not isinstance(side, str)
        or side not in {"long", "short"}
        or not isinstance(interval, str)
        or interval not in {"1m", "5m"}
        or end is None
    ):
        return None
    result = {"symbol": symbol, "side": side, "interval": interval, "end_ms": end}
    result.update(_numeric_fields(raw, {"reference", "stop", "target", "level", "atr", "quality"}))
    result["strategy"] = _strategy(raw.get("strategy"))
    result["manual_only"] = raw.get("manual_only") is True
    if not result["manual_only"]:
        adaptive = _adaptive_evidence(raw, result["strategy"], raw.get("quality"))
        if adaptive is not None:
            result["adaptive"] = adaptive
    return result


def _signal_key(raw):
    signal = _signal(raw)
    if signal is None or signal["strategy"] is None:
        return None
    base = f"{signal['symbol']}:{signal['interval']}:{signal['end_ms']}:{signal['side']}"
    if signal["strategy"] == "breakout" and not signal["manual_only"]:
        return base
    return f"{base}:{signal['strategy']}:{'manual' if signal['manual_only'] else 'auto'}"


def _link(event):
    for key in ("signal_key", "request_id"):
        value = event.get(key)
        if (
            isinstance(value, str)
            and 1 <= len(value) <= 256
            and not any(ord(c) < 32 for c in value)
        ):
            return value
    signal = event.get("signal")
    if isinstance(signal, str) and 1 <= len(signal) <= 256 and not any(ord(c) < 32 for c in signal):
        return signal
    return _signal_key(signal)


def _card_id(source, profile, link):
    digest = hashlib.sha256(link.encode("utf-8")).hexdigest()[:24]
    return f"dc-paper-{profile}-{digest}" if source == "paper" else f"dc-walt-{digest}"


def paper_card_id(profile, signal_key):
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ValueError("Неизвестный Paper-счёт")
    if (
        not isinstance(signal_key, str)
        or not 1 <= len(signal_key) <= 256
        or any(ord(c) < 32 for c in signal_key)
    ):
        raise ValueError("Некорректный идентификатор решения")
    return _card_id("paper", profile, signal_key)


def walt_card_id(request_id):
    if (
        not isinstance(request_id, str | int)
        or isinstance(request_id, bool)
        or not 1 <= len(str(request_id)) <= 128
        or any(ord(c) < 32 for c in str(request_id))
    ):
        raise ValueError("Некорректный идентификатор операции")
    return _card_id("walt", "agent", str(request_id))


def signal_key_from_fields(signal):
    """Only reconstruct the exact documented local Signal.key grammar."""
    return _signal_key(signal)


def _captured_candles(raw, interval, limit):
    if not isinstance(raw, list | tuple) or len(raw) > limit:
        return []
    width = 60_000 if interval == "1m" else 300_000
    output, seen = [], set()
    for row in raw:
        if not isinstance(row, dict):
            continue
        stamp = _stamp(row.get("start_ms"))
        values = {
            key: _number(row.get(key), positive=True) for key in ("open", "high", "low", "close")
        }
        volume = _number(row.get("volume"))
        if (
            stamp is None
            or stamp % width
            or stamp in seen
            or any(value is None for value in values.values())
            or volume is None
            or Decimal(volume) < 0
        ):
            continue
        if Decimal(values["low"]) > min(
            Decimal(values["open"]), Decimal(values["close"])
        ) or Decimal(values["high"]) < max(Decimal(values["open"]), Decimal(values["close"])):
            continue
        seen.add(stamp)
        output.append(
            {
                "time": stamp // 1000,
                "start_ms": stamp,
                "end_ms": stamp + width,
                **values,
                "volume": volume,
            }
        )
    return sorted(output, key=lambda row: row["start_ms"])


def _context(raw, *, include_candles=False):
    if (
        not isinstance(raw, dict)
        or type(raw.get("schema_version")) is not int
        or raw.get("schema_version") != 1
    ):
        return None
    result = {"schema_version": 1, "captured_ms": _stamp(raw.get("captured_ms"))}
    if raw.get("capture_failed") is True:
        result["capture_failed"] = True
        return result
    for name, allowed in (
        ("parameters", PARAMETERS),
        ("risk", RISK_FIELDS),
        ("advanced", ADVANCED),
        ("feed", FEED),
    ):
        result[name] = _numeric_fields(raw.get(name), allowed)
    metrics = raw.get("metrics")
    result["metrics"] = {
        interval: _numeric_fields(metrics.get(interval), METRICS)
        for interval in ("1m", "5m")
        if isinstance(metrics, dict) and isinstance(metrics.get(interval), dict)
    }
    result["quote"] = _numeric_fields(
        raw.get("quote"), {"timestamp_ms", "bid", "ask", "mid", "spread_bps"}
    )
    result["account"] = _numeric_fields(
        raw.get("account"),
        {
            "cash",
            "equity",
            "reserved_margin",
            "open_positions",
            "day_entries",
            "loss_streak",
            "next_entry_ms",
        },
    )
    if type(raw.get("source_ready")) is bool:
        result["source_ready"] = raw["source_ready"]
    if type(raw.get("filters_enabled")) is bool:
        result["filters_enabled"] = raw["filters_enabled"]
    if isinstance(raw.get("working_interval"), str) and raw["working_interval"] in {"1m", "5m"}:
        result["working_interval"] = raw["working_interval"]
    fingerprint = raw.get("config_fingerprint")
    if isinstance(fingerprint, str) and re.fullmatch(r"[a-f0-9]{64}", fingerprint):
        result["config_fingerprint"] = fingerprint
    if include_candles and isinstance(raw.get("candles"), dict):
        result["candles"] = {
            interval: [
                row
                for row in _captured_candles(raw["candles"].get(interval), interval, limit)
                if result["captured_ms"] is not None and row["end_ms"] <= result["captured_ms"]
            ]
            for interval, limit in (
                ("1m", 80),
                ("5m", 80 if raw.get("working_interval") == "5m" else 40),
            )
        }
    return result


def decision_metadata(signal, context=None):
    """Small passive bridge payload; unrelated JSON and credentials are omitted."""
    clean, key = _signal(signal), _signal_key(signal)
    if clean is None or key is None:
        return {}
    result = {"signal_key": key, "strategy": clean["strategy"], "signal": clean}
    if (captured := _context(context, include_candles=True)) is not None:
        result["decision_context"] = captured
    return result


def capture_decision_context(
    config, signal, quote, account, metrics, now_ms, *, source_ready, candles=None
):
    """Passive bounded snapshot. Callers must never let capture failures alter trading."""
    payload = {
        "schema_version": 1,
        "captured_ms": now_ms,
        "parameters": asdict(config.strategy),
        "advanced": asdict(config.advanced),
        "risk": asdict(config.risk),
        "feed": asdict(config.feed),
        "metrics": metrics,
        "source_ready": bool(source_ready),
        "working_interval": signal.interval,
        "candles": candles or {},
        "filters_enabled": config.advanced.enabled,
        "quote": {}
        if quote is None
        else {
            "timestamp_ms": quote.timestamp_ms,
            "bid": quote.bid,
            "ask": quote.ask,
            "mid": quote.mid,
            "spread_bps": quote.spread_bps,
        },
        "account": {
            "cash": account.cash,
            "equity": account.equity(),
            "reserved_margin": account.reserved_margin,
            "open_positions": len(account.positions),
            "day_entries": account.day_entries,
            "loss_streak": account.loss_streak,
            "next_entry_ms": account.next_entry_ms,
        },
    }
    clean = _context(payload, include_candles=True)
    clean["working_interval"] = signal.interval
    fingerprint = {key: clean[key] for key in ("parameters", "advanced", "risk", "feed")}
    fingerprint["strategy"] = _strategy(signal.strategy)
    clean["config_fingerprint"] = hashlib.sha256(
        json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return clean


def _base(source, profile, link, stamp, symbol=None, side=None):
    return {
        "id": _card_id(source, profile, link),
        "source": source,
        "profile": profile,
        "symbol": symbol,
        "side": side if isinstance(side, str) and side in {"long", "short"} else None,
        "strategy": None,
        "status": "unknown",
        "created_ms": stamp,
        "updated_ms": stamp,
        "signal": None,
        "levels": {},
        "risk": {},
        "conditions": [],
        "timeline": [],
        "execution": {},
        "costs": {},
        "pnl": {"realized": None, "gross": None, "basis": "unavailable"},
        "context": None,
        "issues": [],
    }


def _timeline(card, stamp, stage, status, title, detail=""):
    card["timeline"].append(
        {"timestamp_ms": stamp, "stage": stage, "status": status, "title": title, "detail": detail}
    )
    if stamp is not None:
        card["created_ms"] = (
            min(card["created_ms"], stamp) if card["created_ms"] is not None else stamp
        )
        card["updated_ms"] = (
            max(card["updated_ms"], stamp) if card["updated_ms"] is not None else stamp
        )


def _conditions(card, event):
    context = card["context"]
    if context is None or context.get("capture_failed"):
        return
    enabled = context.get("filters_enabled")
    source = context.get("source_ready")
    blockers = event.get("setup_blockers")
    passed = not blockers if isinstance(blockers, list) and enabled is True else None
    card["conditions"] = [
        {
            "name": "source_ready",
            "value": source,
            "threshold": True,
            "passed": source,
            "note": "Готовность источника в момент сигнала",
        },
        {
            "name": "entry_filters",
            "value": len(blockers) if isinstance(blockers, list) else None,
            "threshold": 0,
            "passed": passed,
            "note": "Результат сохранённых фильтров"
            if enabled
            else "Дополнительные фильтры были отключены",
        },
    ]
    signal = card["signal"] or {}
    entry = context.get("metrics", {}).get(signal.get("interval"), {})
    for name, value in entry.items():
        if name in {
            "rsi",
            "atr_pct",
            "relative_volume",
            "breakout_relative_volume",
            "score",
            "efficiency",
            "confirmation_closes",
        }:
            card["conditions"].append(
                {
                    "name": name,
                    "value": value,
                    "threshold": None,
                    "passed": None,
                    "note": "Снимок индикатора; прохождение отдельного правила не восстановлено",
                }
            )


def _paper_event(card, event, stamp, *, include_candles=False):
    kind = event["type"]
    signal = _signal(event.get("signal"))
    if signal is not None:
        card.update(
            signal=signal, symbol=signal["symbol"], side=signal["side"], strategy=signal["strategy"]
        )
        card["levels"].update(
            {
                key: value
                for key in ("reference", "stop", "target", "level")
                if (value := _number(signal.get(key), positive=True)) is not None
            }
        )
    if (strategy := _strategy(event.get("strategy"))) is not None:
        card["strategy"] = strategy
    if (
        context := _context(event.get("decision_context"), include_candles=include_candles)
    ) is not None:
        card["context"] = context
        card["risk"].update(context.get("risk", {}))
        _conditions(card, event)
    card["levels"].update(
        {
            key: value
            for key in ("entry", "exit", "stop", "target")
            if (value := _number(event.get(key), positive=True)) is not None
        }
    )
    if kind == "signal":
        card["status"] = "signal"
        _timeline(card, stamp, "signal", "observed", "Сигнал сохранён")
        blockers = event.get("setup_blockers")
        if isinstance(blockers, list):
            _timeline(
                card,
                stamp,
                "filters",
                "failed" if blockers else "passed",
                "Проверка условий сигнала",
                "Есть блокирующие условия" if blockers else "Блокирующих условий не записано",
            )
    elif kind == "entry_skipped":
        card["status"] = "skipped"
        reason = event.get("reason")
        _timeline(
            card,
            stamp,
            "risk",
            "blocked",
            "Вход пропущен",
            REASONS.get(reason, "Сохранена причина отказа; подробности не распознаны")
            if isinstance(reason, str)
            else "Причина отказа не распознана",
        )
    elif kind == "paper_open":
        card["status"] = "open"
        card["execution"].update(_numeric_fields(event, {"quantity", "margin", "opened_ms"}))
        if (risk := _number(event.get("risk"))) is not None:
            card["risk"]["estimated_risk"] = risk
        if (fee := _number(event.get("entry_fee"))) is not None:
            card["costs"]["entry_fee"] = fee
        _timeline(card, stamp, "risk", "passed", "Размер прошёл проверку Paper")
        _timeline(
            card,
            stamp,
            "execution",
            "simulated",
            "Виртуальная позиция открыта",
            "Модель Paper; это не исполнение Walt",
        )
        if all(key in card["levels"] for key in ("stop", "target")):
            _timeline(card, stamp, "protection", "simulated", "Виртуальные SL/TP установлены")
    elif kind == "paper_protection":
        if (risk := _number(event.get("risk"))) is not None:
            card["risk"]["estimated_risk"] = risk
        _timeline(card, stamp, "protection", "simulated", "Виртуальная защита изменена")
    elif kind == "paper_close":
        card["status"] = "closed"
        card["execution"].update(_numeric_fields(event, {"quantity", "opened_ms", "closed_ms"}))
        card["costs"].update(_numeric_fields(event, {"entry_fee", "exit_fee", "funding"}))
        card["pnl"] = {
            "realized": _number(event.get("net_pnl")),
            "gross": _number(event.get("gross_pnl")),
            "basis": "paper_ledger",
        }
        reason = event.get("reason")
        _timeline(
            card,
            stamp,
            "closed",
            "simulated",
            "Виртуальная позиция закрыта",
            REASONS.get(reason, "Причина закрытия не распознана")
            if isinstance(reason, str)
            else "Причина закрытия не распознана",
        )


def _finish(card):
    adaptive = (card.get("signal") or {}).get("adaptive")
    if adaptive is not None:
        card["adaptive"] = adaptive
        card["conditions"].append(
            {
                "name": "adaptive_quality",
                "value": adaptive["quality"],
                "threshold": 65,
                "passed": adaptive["quality"] >= 65,
                "note": "Сохранённая рубрика качества, не вероятность прибыли",
            }
        )
        _timeline(
            card,
            card["signal"]["end_ms"],
            "signal",
            "observed",
            "Автоматический адаптивный отбор",
            f"Сценарий: {adaptive['scenario']}; режим: {adaptive['regime']}; "
            f"качество: {adaptive['quality']}/100. Голоса одного семейства не суммируются.",
        )
    if card["context"] is None:
        card["issues"].append("decision_context_not_recorded")
    elif card["context"].get("capture_failed"):
        card["issues"].append("decision_context_capture_failed")
    if card["signal"] is None:
        card["issues"].append("signal_context_not_recorded")
    if card["strategy"] is None:
        card["issues"].append("strategy_unknown")
    card["timeline"].sort(key=lambda row: (row["timestamp_ms"] is None, row["timestamp_ms"] or 0))
    card["issues"] = list(dict.fromkeys(card["issues"]))
    return card


class DecisionCards:
    def __init__(self, controller, market, live):
        self.controller, self.market, self.live = controller, market, live

    def _paper(self, profile, *, include_candles=False):
        path = self.controller.data_dir / f"{profile}.sqlite3"
        cards, issues = {}, []
        if not path.is_file():
            return [], issues
        invalid, limited = 0, False
        try:
            with sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2
            ) as connection:
                rows = connection.execute(
                    "SELECT id,timestamp_ms,substr(payload,1,?) "
                    "FROM events ORDER BY id DESC LIMIT ?",
                    (MAX_PAYLOAD + 1, MAX_EVENTS + 1),
                ).fetchall()
            limited = len(rows) > MAX_EVENTS
            for ident, stamp, payload in reversed(rows[:MAX_EVENTS]):
                if (
                    _stamp(stamp) is None
                    or not isinstance(payload, str)
                    or len(payload) > MAX_PAYLOAD
                ):
                    invalid += 1
                    continue
                try:
                    event = json.loads(payload)
                except (ValueError, TypeError, RecursionError):
                    invalid += 1
                    continue
                if (
                    not isinstance(event, dict)
                    or not isinstance(event.get("type"), str)
                    or event.get("type") not in KINDS
                ):
                    continue
                signal = _signal(event.get("signal"))
                link = _link(event)
                previous = cards.get(link) if link is not None else None
                symbol = (
                    _symbol(event.get("symbol"))
                    or (signal or {}).get("symbol")
                    or (previous or {}).get("symbol")
                )
                if symbol is None:
                    invalid += 1
                    continue
                if signal is not None and (
                    signal["symbol"] != symbol
                    or (event["type"] == "signal" and link != _signal_key(signal))
                ):
                    invalid += 1
                    continue
                orphan = link is None
                link = link or f"orphan-event:{ident}"
                card = cards.get(link)
                if card is not None and card["symbol"] != symbol:
                    invalid += 1
                    continue
                side = event.get("side") or (signal or {}).get("side")
                if (
                    card is not None
                    and card["side"] is not None
                    and isinstance(side, str)
                    and side in {"long", "short"}
                    and card["side"] != side
                ):
                    invalid += 1
                    continue
                if card is None:
                    card = cards[link] = _base(
                        "paper", profile, link, stamp, symbol, event.get("side")
                    )
                    if orphan:
                        card["issues"].append("missing_correlation_key")
                _paper_event(card, event, stamp, include_candles=include_candles)
        except (OSError, ValueError, sqlite3.Error):
            return [], [{"code": "paper_ledger_unavailable", "profile": profile}]
        if invalid:
            issues.append({"code": "invalid_paper_events", "profile": profile, "count": invalid})
        if limited:
            issues.append({"code": "paper_window_limited", "profile": profile, "limit": MAX_EVENTS})
        return [_finish(card) for card in cards.values()], issues

    def _walt(self, *, include_candles=False):
        issues, cards = [], []
        try:
            snapshot = self.live.snapshot()
            if not isinstance(snapshot, dict):
                raise ValueError("snapshot")
            rows = snapshot.get("history", [])
            if not isinstance(rows, list):
                raise ValueError("history")
        except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
            return [], [{"code": "walt_history_unavailable"}]
        if len(rows) > MAX_EVENTS:
            issues.append({"code": "walt_window_limited", "limit": MAX_EVENTS})
        seen = set()
        for event in rows[:MAX_EVENTS]:
            if not isinstance(event, dict):
                continue
            request = event.get("id")
            if (
                not isinstance(request, str | int)
                or isinstance(request, bool)
                or not 1 <= len(str(request)) <= 128
            ):
                continue
            if str(request) in seen:
                continue
            seen.add(str(request))
            stamp = _stamp(event.get("created_ms"))
            if stamp is None or _symbol(event.get("symbol")) is None:
                continue
            card = _base("walt", "agent", str(request), stamp, event["symbol"], event.get("side"))
            kind = (
                event.get("kind")
                if isinstance(event.get("kind"), str)
                and event.get("kind") in {"open", "close", "protection"}
                else "unknown"
            )
            state = event.get("state")
            state = state if isinstance(state, str) and state in STATES else "unknown"
            if state in {"signal", "skipped", "open", "closed"}:
                state = "unknown"
            card["status"] = state
            card["strategy"] = _strategy(event.get("strategy"))
            card["signal"] = _signal(event.get("signal"))
            if card["signal"] is not None and (
                card["signal"]["symbol"] != card["symbol"] or card["signal"]["side"] != card["side"]
            ):
                card["signal"] = None
                card["issues"].append("signal_context_mismatch")
            card["context"] = _context(
                event.get("decision_context"), include_candles=include_candles
            )
            card["levels"] = {
                key: value
                for key in ("reference", "entry", "stop", "target")
                if (value := _number(event.get(key), positive=True)) is not None
            }
            card["risk"] = _numeric_fields(
                event,
                {
                    "estimated_risk",
                    "risk_budget",
                    "amount",
                    "estimated_base",
                    "fee_rate",
                    "slippage",
                    "funding_hourly",
                },
            )
            card["execution"] = {
                "kind": kind,
                "state": state,
                "filled": state == "confirmed" and kind in {"open", "close"},
                "quantity": None,
                "price": None,
            }
            if card["signal"] is not None:
                recorded_signal = card["signal"]
                card["strategy"] = recorded_signal["strategy"] or card["strategy"]
                _timeline(
                    card,
                    recorded_signal["end_ms"],
                    "signal",
                    "observed",
                    "Закрытие сигнальной свечи",
                    "Время свечи, а не время отправки заявки",
                )
            if card["context"] is not None:
                card["risk"] = {**card["context"].get("risk", {}), **card["risk"]}
            card["issues"].extend(
                ["walt_realized_pnl_unavailable", "operation_history_not_full_lifecycle"]
            )
            if state == "prepared":
                _timeline(
                    card,
                    stamp,
                    "submitted",
                    "pending",
                    "Предпросмотр подготовлен",
                    "Заявка ещё не подтверждена как отправленная",
                )
            elif state in {"executing", "submitted", "uncertain"}:
                _timeline(
                    card,
                    stamp,
                    "submitted",
                    "unknown" if state == "uncertain" else "pending",
                    "Операция требует сверки"
                    if state == "uncertain"
                    else "Операция отправляется или ожидает сверки",
                    "Исполнение не подтверждено",
                )
            elif state == "confirmed":
                at = _stamp(event.get("confirmed_ms"))
                stage = (
                    "closed"
                    if kind == "close"
                    else "protection"
                    if kind == "protection"
                    else "execution"
                )
                _timeline(
                    card,
                    at,
                    stage,
                    "confirmed",
                    "Операция подтверждена Walt",
                    "Цена и объём исполнения здесь не подтверждены",
                )
                if at is None:
                    card["issues"].append("confirmation_timestamp_unknown")
            else:
                _timeline(
                    card,
                    None,
                    "execution",
                    state,
                    "Текущее состояние операции",
                    "Подробная история переходов не записана",
                )
            _conditions(card, event)
            cards.append(_finish(card))
        return cards, issues

    @staticmethod
    def _filters(filters):
        if filters is None:
            return {}
        if not isinstance(filters, dict) or filters.keys() - {
            "source",
            "profile",
            "symbol",
            "side",
            "strategy",
            "status",
            "date_from",
            "date_to",
        }:
            raise ValueError("Некорректные фильтры карточек")
        filters = {key: value for key, value in filters.items() if value not in (None, "")}
        for key, choices in (
            ("source", {"paper", "walt"}),
            ("profile", set(PROFILES)),
            ("side", {"long", "short"}),
            ("strategy", {*STRATEGY_MODES, "manual_ticket"}),
            ("status", STATES),
        ):
            if key in filters and (
                not isinstance(filters[key], str) or filters[key] not in choices
            ):
                raise ValueError("Выберите допустимый фильтр карточек")
        if "symbol" in filters and _symbol(filters["symbol"]) is None:
            raise ValueError("Выберите инструмент")
        for key in ("date_from", "date_to"):
            if key in filters:
                value = filters[key]
                if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    raise ValueError("Дата должна иметь формат YYYY-MM-DD")
                try:
                    filters[key] = int(
                        datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC).timestamp() * 1000
                    )
                except (ValueError, OverflowError, OSError):
                    raise ValueError("Некорректная дата") from None
        if filters.get("date_from", 0) > filters.get("date_to", MAX_TIMESTAMP):
            raise ValueError("Начало периода позже окончания")
        return filters

    def list(self, filters=None, limit=100, offset=0):
        if (
            type(limit) is not int
            or not 1 <= limit <= 200
            or type(offset) is not int
            or not 0 <= offset <= 40_000
        ):
            raise ValueError("Некорректная страница карточек")
        selected = self._filters(filters)
        cards, issues = [], []
        profiles = (selected["profile"],) if "profile" in selected else PROFILES
        if selected.get("source") != "walt":
            for profile in profiles:
                items, errors = self._paper(profile)
                cards.extend(items)
                issues.extend(errors)
        if selected.get("source") != "paper":
            items, errors = self._walt()
            cards.extend(items)
            issues.extend(errors)
        cards = [
            card
            for card in cards
            if all(
                card.get(key) == value
                for key, value in selected.items()
                if key not in {"profile", "date_from", "date_to"}
            )
            and ("date_from" not in selected or card["created_ms"] >= selected["date_from"])
            and ("date_to" not in selected or card["created_ms"] < selected["date_to"] + 86_400_000)
        ]
        cards.sort(key=lambda card: (-(card["updated_ms"] or 0), card["id"]))
        return {
            "items": cards[offset : offset + limit],
            "total": len(cards),
            "issues": issues,
            "scope": {
                "paper_profiles": list(profiles),
                "paper_event_limit": MAX_EVENTS,
                "walt": "current_snapshot_history",
                "realized_pnl": "paper_only",
                "read_only": True,
            },
        }

    def detail(self, card_id):
        if not isinstance(card_id, str) or not CARD_ID.fullmatch(card_id):
            raise ValueError("Карточка не найдена")
        if card_id.startswith("dc-paper-"):
            profile = card_id.split("-")[2]
            cards, _ = self._paper(profile, include_candles=True)
        else:
            cards, _ = self._walt(include_candles=True)
        for card in cards:
            if card["id"] == card_id:
                return card
        raise ValueError("Карточка не найдена в доступном окне истории")

    def chart(self, card_id):
        card = self.detail(card_id)
        signal = card.get("signal") or {}
        interval = signal.get("interval")
        result = {
            "symbol": card["symbol"],
            "interval": interval,
            "candles": [],
            "levels": card["levels"],
            "markers": [],
            "issues": [],
        }
        if interval not in {"1m", "5m"}:
            result["issues"].append("interval_not_recorded")
            return result
        try:
            rows = self.market.history(card["symbol"], interval, 500, select=False)
            if not isinstance(rows, list) or len(rows) > 1000:
                raise ValueError("history")
        except (OSError, RuntimeError, ValueError, TypeError, KeyError):
            result["issues"].append("public_history_unavailable")
            return result
        width = 60 if interval == "1m" else 300
        stamps = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            stamp = row.get("time")
            values = {
                key: _number(row.get(key), positive=True)
                for key in ("open", "high", "low", "close")
            }
            if (
                type(stamp) is not int
                or stamp < 0
                or stamp > MAX_TIMESTAMP // 1000
                or stamp % width
                or stamp in stamps
                or any(value is None for value in values.values())
            ):
                result["issues"].append("invalid_public_candles")
                continue
            if Decimal(values["low"]) > min(
                Decimal(values["open"]), Decimal(values["close"])
            ) or Decimal(values["high"]) < max(Decimal(values["open"]), Decimal(values["close"])):
                result["issues"].append("invalid_public_candles")
                continue
            stamps.add(stamp)
            values["time"] = stamp
            if (volume := _number(row.get("volume"))) is not None and Decimal(volume) >= 0:
                values["volume"] = volume
            result["candles"].append(values)
        result["candles"].sort(key=lambda row: row["time"])
        if not result["candles"]:
            result["issues"].append("public_history_empty")
            return result
        lower = result["candles"][0]["time"] * 1000
        upper = (result["candles"][-1]["time"] + width) * 1000
        points = [(signal.get("end_ms"), card["levels"].get("reference"), "signal", "Сигнал")]
        execution = card["execution"]
        if card["source"] == "paper":
            points.extend(
                [
                    (
                        execution.get("opened_ms"),
                        card["levels"].get("entry"),
                        "entry",
                        "Вход Paper",
                    ),
                    (execution.get("closed_ms"), card["levels"].get("exit"), "exit", "Выход Paper"),
                ]
            )
        for stamp, price, kind, label in points:
            if _stamp(stamp) is None or _number(price, positive=True) is None:
                continue
            if not lower <= stamp < upper:
                result["issues"].append("decision_outside_chart_window")
                continue
            bucket = stamp // (width * 1000) * width
            if bucket not in stamps:
                result["issues"].append("decision_candle_missing")
                continue
            result["markers"].append(
                {
                    "time": bucket,
                    "timestamp_ms": stamp,
                    "price": price,
                    "kind": kind,
                    "label": label,
                }
            )
        result["issues"].append("public_chart_not_venue_execution")
        result["issues"] = list(dict.fromkeys(result["issues"]))
        return result
