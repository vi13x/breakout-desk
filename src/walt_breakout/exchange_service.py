"""Manual market tickets over the existing venue and paper risk engines."""

from __future__ import annotations

import copy
import math
import re
import secrets
import threading
import time
from types import SimpleNamespace

from .manual_execution import public_quote
from .models import Quote, Signal, dec
from .protection_math import convert_margin_roi, protection_intent

WALT_URL = "https://t.me/walt"
NUMBER = re.compile(r"(?:[0-9]{1,20}(?:\.[0-9]{0,18})?|\.[0-9]{1,18})")


def millis():
    return time.time_ns() // 1_000_000


def positive(value, label):
    if isinstance(value, bool):
        raise ValueError(f"{label}: укажите положительное число")
    text = str(value).strip().replace(",", ".")
    if not NUMBER.fullmatch(text) or dec(text) <= 0:
        raise ValueError(f"{label}: укажите положительное число")
    return str(dec(text))


class ExchangeService:
    def __init__(self, controller, live, *, quote_provider=public_quote, clock_ms=millis):
        self.controller, self.live = controller, live
        self.quote_provider, self.clock = quote_provider, clock_ms
        self._lock = threading.RLock()
        self._operation = threading.Lock()
        self._pending = {}
        self._generation = 0
        self._busy = False
        self._orders = {}

    def _symbol(self, value):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", value):
            raise ValueError("Выберите инструмент из списка рынков")
        return value

    def _values(self, raw):
        if not isinstance(raw, dict) or raw.keys() - {
            "mode",
            "action",
            "symbol",
            "side",
            "amount",
            "stop",
            "target",
            "protection_mode",
            "stop_pct",
            "target_pct",
        }:
            raise ValueError("Проверьте параметры заявки")
        mode, kind = raw.get("mode", "walt"), raw.get("action", "open")
        if (
            not isinstance(mode, str)
            or mode not in {"paper", "walt"}
            or not isinstance(kind, str)
            or kind not in {"open", "close", "protect"}
        ):
            raise ValueError("Выберите режим и действие")
        values = {"mode": mode, "action": kind, "symbol": self._symbol(raw.get("symbol"))}
        intent = protection_intent(raw, kind)
        if intent is not None:
            values["protection_intent"] = intent
        if kind == "open":
            if not isinstance(raw.get("side"), str) or raw["side"] not in {"long", "short"}:
                raise ValueError("Выберите LONG или SHORT")
            values["side"] = raw["side"]
            values["stop"] = None if intent else positive(raw.get("stop"), "Stop-loss")
            values["target"] = None if intent else positive(raw.get("target"), "Take-profit")
            amount = raw.get("amount")
            values["amount"] = None if amount in (None, "") else positive(amount, "Маржа")
        elif kind == "protect":
            for key in ("stop", "target"):
                value = raw.get(key)
                values[key] = None if value in (None, "") else positive(value, key.upper())
            if not intent and not any(values.get(key) for key in ("stop", "target")):
                raise ValueError("Укажите хотя бы один защитный уровень")
        return values

    def _paper_quote(self, symbol):
        profile = self.controller.get_snapshot().get("profile", "pro")
        cfg = self.controller._config(profile)
        if symbol not in cfg.symbols:
            raise ValueError("Для этого рынка запустите данные Paper через «Только анализ»")
        quote = self.quote_provider(SimpleNamespace(symbol=symbol), cfg)
        if not isinstance(quote, Quote) or quote.symbol != symbol:
            raise ValueError("Котировка не соответствует выбранному рынку")
        if (
            not -cfg.feed.max_clock_skew_ms
            <= self.clock() - quote.timestamp_ms
            <= cfg.feed.max_quote_age_ms
        ):
            raise ValueError("Котировка устарела. Дождитесь обновления рынка")
        return quote, cfg

    def _expire(self):
        with self._lock:
            expired = [
                key
                for key, value in self._pending.items()
                if value["public"]["expires_ms"] <= self.clock()
            ]
            pending = [self._pending.pop(key) for key in expired]
        for item in pending:
            if item["broker_id"]:
                self.live.cancel(item["broker_id"])

    def clear(self):
        with self._lock:
            self._generation += 1
            pending = list(self._pending.values())
            self._pending.clear()
        for item in pending:
            if item["broker_id"]:
                self.live.cancel(item["broker_id"])

    def _current(self, generation):
        with self._lock:
            if generation != self._generation:
                raise ValueError("Операция отменена. Подготовьте новый предпросмотр")

    def preview(self, values):
        values = self._values(values)
        if not self._operation.acquire(blocking=False):
            raise ValueError("Предыдущая операция ещё выполняется")
        broker_id = None
        try:
            self._expire()
            with self._lock:
                if self._pending:
                    raise ValueError("Подтвердите или отмените предыдущую заявку")
                generation = self._generation
                self._busy = True
            mode, kind, symbol = values["mode"], values["action"], values["symbol"]
            deadline = self.clock() + 30_000
            signal = None
            if mode == "walt":
                options = {"manual_ticket": True, "signal_deadline_ms": deadline}
                if values.get("protection_intent"):
                    options["protection_intent"] = values["protection_intent"]
                if kind == "open":
                    prepared = self.live.prepare_open(
                        symbol,
                        values["side"],
                        values["stop"],
                        values["target"],
                        requested_amount=values["amount"],
                        **options,
                    )
                elif kind == "close":
                    prepared = self.live.prepare_close(symbol, **options)
                else:
                    prepared = self.live.prepare_protection(
                        symbol,
                        values.get("stop"),
                        values.get("target"),
                        **options,
                    )
                broker_id = prepared["id"]
            else:
                if self.live.snapshot().get("automatic"):
                    raise ValueError("Для Paper сначала остановите автоматическую торговлю Walt")
                quote, cfg = self._paper_quote(symbol)
                intent = values.get("protection_intent")
                conversion = None
                if intent:
                    if kind == "open":
                        sign = dec(1 if values["side"] == "long" else -1)
                        entry = (quote.ask if sign == 1 else quote.bid) * (
                            1 + sign * cfg.risk.slippage_bps / 10_000
                        )
                        conversion = convert_margin_roi(
                            values["side"],
                            entry,
                            1,
                            entry / cfg.risk.leverage,
                            intent,
                            quote_currency="USDT_SIM",
                            fee_rate=cfg.risk.fee_rate,
                            slippage=cfg.risk.slippage_bps / 10_000,
                            funding_hourly=cfg.risk.funding_hourly,
                            hold_minutes=cfg.risk.max_hold_minutes,
                        )
                    else:
                        position = (
                            self.controller.get_snapshot()
                            .get("account", {})
                            .get("positions", {})
                            .get(symbol)
                        )
                        if not isinstance(position, dict):
                            raise ValueError(
                                "Для процентов нужна проверенная открытая Paper-позиция"
                            )
                        conversion = convert_margin_roi(
                            position["side"],
                            position["entry"],
                            position["quantity"],
                            position["margin"],
                            intent,
                            quote_currency="USDT_SIM",
                            estimated=False,
                            fee_rate=cfg.risk.fee_rate,
                            slippage=cfg.risk.slippage_bps / 10_000,
                            funding_hourly=cfg.risk.funding_hourly,
                            hold_minutes=cfg.risk.max_hold_minutes,
                            existing_stop=position["stop"],
                            existing_target=position["target"],
                        )
                    values["stop"] = (
                        conversion["stop_price"] if intent["stop_pct"] is not None else None
                    )
                    values["target"] = (
                        conversion["target_price"] if intent["target_pct"] is not None else None
                    )
                if kind == "open":
                    signal = Signal(
                        symbol,
                        values["side"],
                        "1m",
                        self.clock(),
                        quote.mid,
                        dec(values["stop"]),
                        dec(values["target"]),
                        quote.mid,
                        max(abs(quote.mid - dec(values["stop"])), dec("0.00000001")),
                        strategy="manual_ticket",
                        manual_only=True,
                        explanation=("Ручная заявка владельца",),
                    )
                    position = self.controller.preview_ticket(signal, quote, values["amount"])
                    account = self.controller.get_snapshot().get("account", {})
                    capital = min(
                        dec(account.get("equity", cfg.initial_balance)), cfg.risk.capital_limit
                    )
                    prepared = {
                        "amount": str(position.margin),
                        "quantity": str(position.quantity),
                        "reference": str(position.entry),
                        "stop": str(position.stop),
                        "target": str(position.target),
                        "estimated_risk": str(position.risk),
                        "risk_budget": str(capital * cfg.risk.manual_per_trade_pct),
                        "fee_rate": str(cfg.risk.fee_rate),
                        "entry_fee": str(position.entry_fee),
                        "expires_ms": deadline,
                    }
                    if intent:
                        conversion = convert_margin_roi(
                            position.side,
                            position.entry,
                            position.quantity,
                            position.margin,
                            intent,
                            quote_currency="USDT_SIM",
                            fee_rate=cfg.risk.fee_rate,
                            slippage=cfg.risk.slippage_bps / 10_000,
                            funding_hourly=cfg.risk.funding_hourly,
                            hold_minutes=cfg.risk.max_hold_minutes,
                        )
                        if (
                            dec(conversion["stop_price"]) != position.stop
                            or dec(conversion["target_price"]) != position.target
                        ):
                            raise ValueError("Расчёт Paper ROI изменился; нужен новый предпросмотр")
                else:
                    prepared = self.controller.preview_position_action(
                        kind, symbol, quote, values.get("stop"), values.get("target")
                    )
                    prepared["expires_ms"] = deadline
                if conversion is not None:
                    prepared["protection"] = conversion
                prepared["quote_currency"] = "USDT_SIM"
            self._current(generation)
            expiry = min(deadline, prepared.get("expires_ms", deadline))
            if expiry <= self.clock():
                raise ValueError("Предпросмотр истёк во время проверки. Рассчитайте заявку заново")
            ident = secrets.token_hex(12)
            public = {
                key: copy.deepcopy(prepared[key])
                for key in (
                    "amount",
                    "quantity",
                    "estimated_base",
                    "reference",
                    "stop",
                    "target",
                    "estimated_risk",
                    "estimated_reward",
                    "risk_budget",
                    "manual_limits_override",
                    "validation_policy",
                    "risk_warnings",
                    "fee_rate",
                    "slippage",
                    "funding_hourly",
                    "entry_fee",
                    "estimated_exit",
                    "estimated_pnl",
                    "side",
                    "protection",
                    "quote_currency",
                )
                if key in prepared
            }
            if "amount" not in public:
                public["amount"] = prepared.get("margin")
            public.update(
                id=ident,
                mode=mode,
                kind=kind,
                symbol=symbol,
                side=prepared.get("side", values.get("side")),
                expires_ms=expiry,
                warnings=[
                    "Рыночное исполнение может отличаться от оценки."
                    if mode == "walt"
                    else "Виртуальные средства; модель учитывает издержки."
                ],
            )
            for warning in prepared.get("warnings", []):
                if isinstance(warning, str):
                    public["warnings"].append(warning)
                elif isinstance(warning, dict):
                    public["warnings"].append(
                        str(warning.get("description", "Предупреждение Walt"))
                    )
            for warning in prepared.get("risk_warnings", []):
                if isinstance(warning, str):
                    public["warnings"].append(warning)
            with self._lock:
                self._current(generation)
                self._pending[ident] = {
                    "public": public,
                    "values": values,
                    "signal": signal,
                    "broker_id": broker_id,
                    "expected": prepared.get("expected_position"),
                    "generation": generation,
                }
            return copy.deepcopy(public)
        except Exception:
            if broker_id:
                self.live.cancel(broker_id)
            raise
        finally:
            with self._lock:
                self._busy = False
            self._operation.release()

    def confirm(self, ident):
        if not self._operation.acquire(blocking=False):
            raise ValueError("Предыдущая операция ещё выполняется")
        pending = None
        try:
            self._expire()
            with self._lock:
                pending = self._pending.pop(ident, None) if isinstance(ident, str) else None
                if pending is None:
                    raise ValueError("Предпросмотр истёк, отменён или уже использован")
                self._busy = True
            self._current(pending["generation"])
            public, values = pending["public"], pending["values"]
            if pending["broker_id"]:
                return self.live.execute(pending["broker_id"], ticket_approval=True)
            if self.live.snapshot().get("automatic"):
                raise ValueError("Режим исполнения изменился. Нужен новый предпросмотр")
            quote, _ = self._paper_quote(public["symbol"])
            self._current(pending["generation"])
            if self.clock() >= public["expires_ms"]:
                raise ValueError("Предпросмотр истёк во время проверки котировки")
            if public["kind"] == "open":
                if public.get("protection"):
                    checked = self.controller.preview_ticket(
                        pending["signal"], quote, values.get("amount")
                    )
                    if dec(checked.quantity) != dec(public["protection"]["quantity"]):
                        raise ValueError(
                            "Расчётное количество изменилось; нужен новый предпросмотр ROI"
                        )
                return self.controller.open_ticket(
                    pending["signal"], quote, ident, dec(public["quantity"]), values.get("amount")
                )
            if public.get("protection"):
                current = (
                    self.controller.get_snapshot()
                    .get("account", {})
                    .get("positions", {})
                    .get(public["symbol"])
                )
                if not isinstance(current, dict) or any(
                    dec(current[key]) != dec(public["protection"][field])
                    for key, field in (
                        ("entry", "entry"),
                        ("quantity", "quantity"),
                        ("margin", "margin"),
                    )
                ):
                    raise ValueError("Основа ROI позиции изменилась; нужен новый предпросмотр")
            return self.controller.confirm_position_action(
                public["kind"],
                public["symbol"],
                quote,
                ident,
                pending["expected"],
                values.get("stop"),
                values.get("target"),
            )
        finally:
            if pending and pending["broker_id"]:
                self.live.cancel(pending["broker_id"])
            with self._lock:
                self._busy = False
            self._operation.release()

    def cancel(self, ident):
        with self._lock:
            pending = self._pending.pop(ident, None) if isinstance(ident, str) else None
        if pending and pending["broker_id"]:
            self.live.cancel(pending["broker_id"])
        return {"ok": True, "message": "Предпросмотр отменён"}

    def orders(self, symbol):
        symbol = self._symbol(symbol)
        with self._lock:
            cached = copy.deepcopy(self._orders.get(symbol))
            if cached and self.clock() - cached["updated_ms"] < 2_000:
                return {
                    "symbol": symbol,
                    "orders": cached["rows"],
                    "updated_ms": cached["updated_ms"],
                }
        if not self.live.client.snapshot().get("connected"):
            raise ValueError("Подключите Walt для чтения заявок")
        with self.live._lock:
            contract = copy.deepcopy(self.live._contracts.get(symbol))
        if contract is None:
            raise ValueError("Контракт ещё не загружен. Обновите счёт Walt")
        result = self.live._read(
            "perps_list_orders", {"contractId": contract["contract_id"], "limit": 50}
        )
        if not isinstance(result, dict) or not isinstance(result.get("orders"), list):
            raise ValueError("Walt не вернул список заявок")
        allowed = {
            "id",
            "order_id",
            "status",
            "type",
            "side",
            "contract_id",
            "created_at",
            "updated_at",
            "amount",
            "price",
            "price_quote",
            "value_base",
            "value_quote",
            "margin_quote",
            "filled_base",
            "avg_fill_price",
            "leverage",
            "error_code",
        }
        rows = [
            {
                key: value
                for key, value in row.items()
                if key in allowed
                and (value is None or isinstance(value, str | int | float))
                and not isinstance(value, bool)
                and (not isinstance(value, float) or math.isfinite(value))
                and (not isinstance(value, str) or len(value) <= 300)
            }
            for row in result["orders"][:50]
            if isinstance(row, dict)
        ]
        stamp = self.clock()
        with self._lock:
            if len(self._orders) >= 16 and symbol not in self._orders:
                oldest = min(self._orders, key=lambda key: self._orders[key]["updated_ms"])
                self._orders.pop(oldest)
            self._orders[symbol] = {"rows": rows, "updated_ms": stamp}
        return {"symbol": symbol, "orders": copy.deepcopy(rows), "updated_ms": stamp}

    def snapshot(self, bot, live, market):
        tickers = market.get("tickers", {})
        positions = {"paper": [], "walt": []}
        for mode in positions:
            raw = (
                bot.get("account", {}).get("positions", {})
                if mode == "paper"
                else live.get("account", {}).get("positions", [])
            )
            raw = raw if isinstance(raw, dict | list) else []
            for row in raw.values() if isinstance(raw, dict) else raw:
                if not isinstance(row, dict):
                    continue
                symbol = row.get("symbol") if mode == "paper" else row.get("contract_base_asset")
                ticker = tickers.get(symbol, {})
                entry = row.get("entry") if mode == "paper" else row.get("avg_entry_price")
                quantity = row.get("quantity") if mode == "paper" else row.get("value_base")
                auto = row.get("auto_close") or {}
                auto = auto if isinstance(auto, dict) else {}
                stop_leg, target_leg = auto.get("stop_loss") or {}, auto.get("take_profit") or {}
                stop_leg = stop_leg if isinstance(stop_leg, dict) else {}
                target_leg = target_leg if isinstance(target_leg, dict) else {}
                normalized = {
                    "symbol": symbol,
                    "side": row.get("side"),
                    "quantity": quantity,
                    "entry": entry,
                    "margin": row.get("margin") if mode == "paper" else row.get("margin_quote"),
                    "stop": row.get("stop")
                    if mode == "paper"
                    else stop_leg.get("trigger_price_quote"),
                    "target": row.get("target")
                    if mode == "paper"
                    else target_leg.get("trigger_price_quote"),
                    "leverage": 1 if mode == "paper" else row.get("leverage"),
                    "funding_paid": row.get("funding")
                    if mode == "paper"
                    else row.get("funding_paid_quote"),
                    "liquidation_price": row.get("liquidation_price"),
                    "pnl_estimate": None,
                    "pnl_source": None,
                }
                try:
                    age = self.clock() - int(ticker["updated_ms"])
                    if (
                        not market.get("stale")
                        and 0 <= age <= 5_000
                        and row.get("side") in {"long", "short"}
                        and min(dec(ticker["price"]), dec(entry), dec(quantity)) > 0
                    ):
                        sign = 1 if row["side"] == "long" else -1
                        normalized.update(
                            pnl_estimate=str(
                                (dec(ticker["price"]) - dec(entry)) * dec(quantity) * sign
                            ),
                            pnl_source="Hyperliquid",
                            quote_age_ms=age,
                        )
                except (KeyError, ValueError, TypeError):
                    pass
                positions[mode].append(normalized)
        with self._lock:
            return {
                "capabilities": {"market_orders": True, "limit_orders": False, "leverage": 1},
                "busy": self._busy,
                "orders": copy.deepcopy(self._orders),
                "positions": positions,
                "funding_url": WALT_URL,
                "analysis_only": bool(bot.get("health", {}).get("automatic_entries_paused"))
                and not live.get("automatic"),
                "pnl_note": "Оценка по публичной цене Hyperliquid, без комиссий и funding.",
            }
