from __future__ import annotations

import copy
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from decimal import ROUND_FLOOR, Decimal

from .adapters.paper import PaperBroker
from .analysis import ClosedBarAnalysis
from .config import Config
from .decision_cards import capture_decision_context
from .models import INTERVAL_MS, Account, Candle, Position, Quote, Signal, dec, jsonable
from .risk import roll_day, size_position, update_limits
from .store import Store
from .strategy import BreakoutStrategy


class Engine:
    def __init__(
        self, config: Config, store: Store, emit: Callable[[dict], None] = lambda event: None
    ):
        self.config, self.store, self.emit = config, store, emit
        self.account = store.load()
        self.strategy = BreakoutStrategy(config.strategy, config.feed.history_bars)
        self.analysis = ClosedBarAnalysis(config, self.strategy)
        self.broker = PaperBroker(config)
        self.quotes: dict[str, Quote] = {}
        self.ready = False
        self._manual_keys = set()
        self._manual_order = deque(maxlen=2000)

    def commit(
        self, working: Account, now_ms: int, events: list[dict], signal_key: str | None = None
    ) -> None:
        # Durable state, signal de-duplication and ledger are one SQLite transaction.
        self.store.commit(working, now_ms, events, signal_key)
        self.account = working
        for event in events:
            self.emit(event)

    def on_quote(self, quote: Quote, now_ms: int) -> None:
        f = self.config.feed
        if not -f.max_clock_skew_ms <= now_ms - quote.timestamp_ms <= f.max_quote_age_ms:
            return
        old = self.quotes.get(quote.symbol)
        if old and quote.timestamp_ms < old.timestamp_ms:
            return
        self.quotes[quote.symbol] = quote
        working = copy.deepcopy(self.account)
        roll_day(working, now_ms)
        result = self.broker.on_quote(working, quote, now_ms)
        events = [result] if result else []
        limit = update_limits(working, self.config)
        if quote.symbol in working.positions and (limit or self.config.kill_file.exists()):
            events.append(
                self.broker.close_position(
                    working, quote.symbol, quote, now_ms, limit or "kill_switch"
                )
            )
        update_limits(working, self.config)
        if (
            events
            or working.halted != self.account.halted
            or working.day_halted != self.account.day_halted
        ):
            self.commit(working, now_ms, events)
        else:
            self.account = working  # Frequent marks/carry are checkpointed every heartbeat.

    def on_candle(
        self, candle: Candle, now_ms: int, *, historical: bool = False, defer_entry: bool = False
    ) -> Signal | None:
        if candle.end_ms + self.config.feed.candle_grace_ms > now_ms:
            return
        if candle.interval == "1m" and candle.symbol in self.account.positions:
            working = copy.deepcopy(self.account)
            roll_day(working, candle.end_ms)
            closed = self.broker.on_bar(working, candle)
            update_limits(working, self.config)
            if closed:
                self.commit(working, now_ms, [closed])
            else:
                self.account = working
        signal = self.strategy.add(candle, evaluate=not historical)
        if not historical:
            for candidate in self.strategy.manual_candidates(
                candle.symbol, candle.interval, candle.end_ms
            ):
                self._emit_manual_candidate(candidate, now_ms)
        if signal is not None:
            if not defer_entry:
                self.on_signal(signal, now_ms)
            return signal
        return None

    def _emit_manual_candidate(self, signal: Signal, now_ms: int):
        if (
            not signal.manual_only
            or not 0 <= now_ms - signal.end_ms <= self.config.feed.max_signal_age_ms
        ):
            return
        if signal.key in self._manual_keys:
            return
        if len(self._manual_order) == self._manual_order.maxlen:
            self._manual_keys.discard(self._manual_order[0])
        self._manual_order.append(signal.key)
        self._manual_keys.add(signal.key)
        self.emit(
            {
                "type": "manual_candidate",
                "signal": signal,
                "source_ready": bool(self.ready),
                "requires_fresh_quote": True,
                "expires_ms": signal.end_ms + self.config.feed.max_signal_age_ms,
            }
        )

    def on_signal(self, signal: Signal, now_ms: int, *, blocked_reason: str = "") -> None:
        if signal.manual_only:
            self._emit_manual_candidate(signal, now_ms)
            return
        if self.store.seen(signal.key):
            return
        working = copy.deepcopy(self.account)
        roll_day(working, now_ms)
        quote = self.quotes.get(signal.symbol)
        setup_blockers = self.analysis.entry_blockers(signal)
        events = [
            {
                "type": "signal",
                "signal_key": signal.key,
                "signal": signal,
                "setup_blockers": setup_blockers,
                "filters_enabled": self.config.advanced.enabled,
                "source_ready": bool(self.ready and not blocked_reason),
            }
        ]
        if blocked_reason:
            position, reason = None, blocked_reason
        elif (self.config.kill_file.parent / "ENTRY_PAUSE").exists():
            position, reason = None, "entries_paused"
        elif (self.config.kill_file.parent / "AUTO_ENTRY_PAUSE").exists():
            position, reason = None, "automatic_entries_paused"
        elif not self.ready:
            position, reason = None, "feed_not_ready"
        elif quote is None:
            position, reason = None, "missing_quote"
        elif setup_blockers:
            position, reason = None, setup_blockers[0]
        else:
            position, reason = size_position(working, self.config, signal, quote, now_ms)
        try:
            metrics = {
                interval: self.analysis.metrics(signal.symbol, interval, signal.end_ms)
                for interval in {signal.interval, "5m"}
            }
            candles = {
                interval: [
                    jsonable(row)
                    for row in list(self.strategy.history.get((signal.symbol, interval), ()))[
                        -limit:
                    ]
                    if row.end_ms <= signal.end_ms
                ]
                for interval, limit in (
                    (signal.interval, 80),
                    ("5m", 80 if signal.interval == "5m" else 40),
                )
            }
            events[0]["decision_context"] = capture_decision_context(
                self.config,
                signal,
                quote,
                working,
                metrics,
                now_ms,
                source_ready=bool(self.ready and not blocked_reason),
                candles=candles,
            )
        except Exception:
            # Research recording is optional and cannot veto or change a trade.
            events[0]["decision_context"] = {
                "schema_version": 1,
                "captured_ms": now_ms,
                "capture_failed": True,
            }
        if position is None:
            events.append(
                {
                    "type": "entry_skipped",
                    "signal": signal.key,
                    "signal_key": signal.key,
                    "symbol": signal.symbol,
                    "side": signal.side,
                    "reason": reason,
                }
            )
        else:
            events.append(self.broker.open_position(working, position))
        self.commit(working, now_ms, events, signal.key)

    def validate_manual_source(self, signal: Signal, now_ms: int, health=None) -> None:
        """Validate a current owner-click idea independently of the execution venue."""
        if signal.manual_only is not True:
            raise ValueError("Для ручного открытия нужна отдельная ручная идея")
        if signal.interval not in INTERVAL_MS:
            raise ValueError("Некорректный интервал ручной идеи")
        if not 0 <= now_ms - signal.end_ms <= self.config.feed.max_signal_age_ms:
            raise ValueError("Ручная идея устарела; нужен новый расчёт")
        if not self.ready:
            raise ValueError("Источник рынка ещё не готов")
        if (self.config.kill_file.parent / "ENTRY_PAUSE").exists():
            raise ValueError("Новые входы находятся на паузе")
        if health is not None:
            if health.get("connected") is not True:
                raise ValueError("Источник рынка отключён")
            if signal.symbol in health.get("unavailable_symbols", {}):
                raise ValueError("История инструмента требует повторной проверки")
            if health.get("entries_paused"):
                raise ValueError("Новые входы находятся на паузе")
        for interval in {signal.interval, "5m"}:
            history = self.strategy.history.get((signal.symbol, interval), ())
            needed = max(
                self.config.strategy.lookback + 2,
                self.config.strategy.atr_period + 3,
                self.config.strategy.ema_slow + 2,
                self.config.advanced.rsi_period + 1,
            )
            if len(history) < needed:
                raise ValueError("История ручной идеи ещё не прогрета")
            if now_ms - history[-1].end_ms > (
                INTERVAL_MS[interval]
                + self.config.feed.candle_grace_ms
                + self.config.feed.max_signal_age_ms
            ):
                raise ValueError("Закрытая история инструмента устарела")
            if history[-1].end_ms + self.config.feed.candle_grace_ms > now_ms:
                raise ValueError("Последняя свеча ещё не подтверждена")
        selected = self.strategy.history[(signal.symbol, signal.interval)][-1]
        if selected.end_ms != signal.end_ms:
            raise ValueError("После идеи появилась новая свеча; нужен новый расчёт")

    def _manual_position(self, signal: Signal, quote: Quote, now_ms: int, health=None):
        self.validate_manual_source(signal, now_ms, health)
        if quote.symbol != signal.symbol:
            raise ValueError("Инструмент ручной идеи не совпадает")
        if signal.reference <= 0 or (
            abs(quote.mid / signal.reference - 1) * 10_000
            > self.config.risk.max_entry_deviation_bps
        ):
            raise ValueError("Цена ушла от ручной идеи; нужен новый расчёт")
        working = copy.deepcopy(self.account)
        roll_day(working, now_ms)
        working.marks[signal.symbol] = quote.mid
        refreshed = replace(signal, end_ms=now_ms, reference=quote.mid)
        position, reason = size_position(
            working, self.config, refreshed, quote, now_ms, manual_approved=True
        )
        if position is None:
            raise ValueError("Ручная идея не прошла риск: " + reason)
        return working, position

    def preview_manual(self, signal: Signal, quote: Quote, now_ms: int, health=None) -> Position:
        """Calculate a manual preview on copies, without touching account/ledger."""
        return self._manual_position(signal, quote, now_ms, health)[1]

    def open_manual(
        self, signal: Signal, quote: Quote, now_ms: int, request_id, maximum_quantity, health=None
    ) -> dict:
        """Explicit owner-click path, separate from automatic signal callbacks."""
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise ValueError("Некорректный идентификатор ручного подтверждения")
        key = "manual-approved:" + request_id
        if self.store.seen(key):
            raise ValueError("Ручное подтверждение уже использовано")
        approved = dec(maximum_quantity)
        if approved <= 0:
            raise ValueError("Нужно положительное подтверждённое количество")
        working, position = self._manual_position(signal, quote, now_ms, health)
        if position.quantity > approved:
            raise ValueError("Размер вырос после предпросмотра; нужен новый расчёт")
        position.signal_key = key
        event = self.broker.open_position(working, position)
        event.update(
            manual_approved=True,
            strategy=signal.strategy,
            idea_end_ms=signal.end_ms,
            explanation=list(signal.explanation),
        )
        self.commit(working, now_ms, [event], key)
        self.quotes[signal.symbol] = quote
        return {"ok": True, "position": jsonable(position), "manual_approved": True}

    def _ticket_quote(self, symbol, quote: Quote, now_ms: int, *, opening=False, health=None):
        if symbol not in self.config.markets or symbol not in self.config.symbols:
            raise ValueError("Инструмент отсутствует в активном paper-счёте")
        if not isinstance(quote, Quote) or quote.symbol != symbol:
            raise ValueError("Котировка не соответствует выбранному инструменту")
        feed = self.config.feed
        if not -feed.max_clock_skew_ms <= now_ms - quote.timestamp_ms <= feed.max_quote_age_ms:
            raise ValueError("Нет свежей котировки для ручной операции")
        if opening:
            connected = self.ready if health is None else health.get("connected") is True
            if not connected:
                raise ValueError("Запустите анализ рынка и дождитесь подключения")
            if (self.config.kill_file.parent / "ENTRY_PAUSE").exists() or (
                health is not None and health.get("entries_paused")
            ):
                raise ValueError("Новые входы находятся на паузе")
            if quote.spread_bps > self.config.risk.max_spread_bps:
                raise ValueError("Спред превышает лимит ручного входа")

    @staticmethod
    def _ticket_key(request_id):
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise ValueError("Некорректный идентификатор ручного подтверждения")
        return "ticket-approved:" + request_id

    def _ticket_position(self, signal: Signal, quote: Quote, now_ms: int, amount, health):
        if (
            not isinstance(signal, Signal)
            or signal.manual_only is not True
            or signal.strategy != "manual_ticket"
            or signal.side not in {"long", "short"}
            or signal.interval not in INTERVAL_MS
        ):
            raise ValueError("Для заявки требуется отдельное ручное решение")
        if type(signal.end_ms) is not int or not 0 <= now_ms - signal.end_ms <= 30_000:
            raise ValueError("Ручная заявка устарела; нужен новый предпросмотр")
        normalized = replace(
            signal,
            **{name: dec(getattr(signal, name)) for name in ("reference", "stop", "target")},
        )
        if min(normalized.reference, normalized.stop, normalized.target) <= 0:
            raise ValueError("Цены заявки должны быть положительными")
        self._ticket_quote(signal.symbol, quote, now_ms, opening=True, health=health)
        if (
            abs(quote.mid / normalized.reference - 1) * 10_000
            > self.config.risk.max_entry_deviation_bps
        ):
            raise ValueError("Цена изменилась; нужен новый предпросмотр")
        working = copy.deepcopy(self.account)
        roll_day(working, now_ms)
        working.marks[signal.symbol] = quote.mid
        # A ticket is an owner instruction, not an indicator signal. Its own
        # 30-second confirmation and original reference remain checked above.
        refreshed = replace(normalized, end_ms=now_ms)
        position, reason = size_position(
            working, self.config, refreshed, quote, now_ms, manual_approved=True
        )
        if position is None:
            raise ValueError("Заявка не прошла ограничения риска: " + reason)
        if amount not in (None, ""):
            requested = dec(amount)
            if requested <= 0 or requested > position.margin:
                raise ValueError("Сумма должна быть положительной и не выше расчёта риска")
            rules = self.config.markets[signal.symbol]
            quantity = requested * self.config.risk.leverage / position.entry
            quantity = (quantity / rules.qty_step).to_integral_value(
                rounding=ROUND_FLOOR
            ) * rules.qty_step
            nominal = quantity * position.entry
            margin = nominal / self.config.risk.leverage
            if (
                quantity < rules.min_qty
                or margin < rules.min_margin
                or nominal < rules.min_notional
            ):
                raise ValueError("Сумма ниже минимума; размер не округляется вверх")
            scale = quantity / position.quantity
            position = replace(
                position,
                quantity=quantity,
                margin=margin,
                risk=position.risk * scale,
                entry_fee=position.entry_fee * scale,
            )
        return working, position

    def preview_ticket(
        self, signal: Signal, quote: Quote, now_ms: int, requested_amount=None, health=None
    ) -> Position:
        return self._ticket_position(signal, quote, now_ms, requested_amount, health)[1]

    def open_ticket(
        self,
        signal: Signal,
        quote: Quote,
        now_ms: int,
        request_id,
        maximum_quantity,
        requested_amount=None,
        health=None,
    ) -> dict:
        key = self._ticket_key(request_id)
        if self.store.seen(key):
            raise ValueError("Это подтверждение уже использовано")
        approved = dec(maximum_quantity)
        if approved <= 0:
            raise ValueError("Подтверждённое количество должно быть положительным")
        working, position = self._ticket_position(signal, quote, now_ms, requested_amount, health)
        if position.quantity > approved:
            raise ValueError("Размер вырос после предпросмотра; подтвердите новый расчёт")
        position.signal_key = key
        event = self.broker.open_position(working, position)
        event.update(manual_approved=True, strategy="manual_ticket")
        self.commit(working, now_ms, [event], key)
        self.quotes[signal.symbol] = quote
        return {"ok": True, "position": jsonable(position), "manual_approved": True}

    @staticmethod
    def _position_identity(position: Position):
        return jsonable(
            {
                "side": position.side,
                "opened_ms": position.opened_ms,
                "signal_key": position.signal_key,
                "quantity": position.quantity,
                "stop": position.stop,
                "target": position.target,
                "risk": position.risk,
            }
        )

    def _protection(self, position: Position, quote: Quote, stop, target):
        if stop in (None, "") and target in (None, ""):
            raise ValueError("Укажите новый stop-loss или take-profit")
        stop = position.stop if stop in (None, "") else dec(stop)
        target = position.target if target in (None, "") else dec(target)
        if min(stop, target) <= 0 or not (
            stop < quote.bid <= quote.ask < target
            if position.side == "long"
            else target < quote.bid <= quote.ask < stop
        ):
            raise ValueError("SL/TP должны находиться с правильной стороны текущей цены")
        risk = self.config.risk
        slip = risk.slippage_bps / 10_000
        stop_fill = stop * (1 - position.sign * slip)
        target_fill = target * (1 - position.sign * slip)
        carry = position.entry * risk.funding_hourly * Decimal(risk.max_hold_minutes) / 60
        loss = (
            (position.entry - stop_fill) * position.sign
            + (position.entry + stop_fill) * risk.fee_rate
            + carry
        )
        reward = (
            (target_fill - position.entry) * position.sign
            - (position.entry + target_fill) * risk.fee_rate
            - carry
        )
        estimated_risk = max(dec(0), loss) * position.quantity
        if estimated_risk > position.risk:
            raise ValueError("Изменение стопа увеличивает риск позиции")
        if reward <= 0 or reward < max(dec(0), loss) * risk.min_net_reward_risk:
            raise ValueError("Потенциал TP после издержек ниже лимита")
        return stop, target, estimated_risk

    def _position_action(self, action, symbol, quote, now_ms, stop, target, health):
        if action not in {"close", "protect"}:
            raise ValueError("Выберите закрытие или изменение защиты")
        self._ticket_quote(symbol, quote, now_ms, health=health)
        working = copy.deepcopy(self.account)
        position = working.positions.get(symbol)
        if position is None:
            raise ValueError("Позиция уже закрыта или отсутствует")
        expected = self._position_identity(position)
        roll_day(working, now_ms)
        working.marks[symbol] = quote.mid
        public = {
            "kind": action,
            "symbol": symbol,
            "side": position.side,
            "quantity": position.quantity,
            "amount": position.margin,
            "reference": quote.mid,
            "stop": position.stop,
            "target": position.target,
            "estimated_risk": position.risk,
            "expected_position": expected,
        }
        if action == "close":
            event = self.broker.close_position(working, symbol, quote, now_ms, "manual_close")
            public.update(estimated_exit=event["exit"], estimated_pnl=event["net_pnl"])
        else:
            position.stop, position.target, position.risk = self._protection(
                position, quote, stop, target
            )
            public.update(stop=position.stop, target=position.target, estimated_risk=position.risk)
            event = {
                "type": "paper_protection",
                "symbol": symbol,
                "signal_key": position.signal_key,
                "side": position.side,
                "stop": position.stop,
                "target": position.target,
                "risk": position.risk,
            }
        update_limits(working, self.config)
        return working, jsonable(public), event

    def preview_position_action(
        self, action, symbol, quote: Quote, now_ms: int, stop=None, target=None, health=None
    ) -> dict:
        return self._position_action(action, symbol, quote, now_ms, stop, target, health)[1]

    def confirm_position_action(
        self,
        action,
        symbol,
        quote: Quote,
        now_ms: int,
        request_id,
        expected_position: dict,
        stop=None,
        target=None,
        health=None,
    ) -> dict:
        key = self._ticket_key(request_id)
        if self.store.seen(key):
            raise ValueError("Это подтверждение уже использовано")
        current = self.account.positions.get(symbol)
        if current is None or expected_position != self._position_identity(current):
            raise ValueError("Позиция изменилась; нужен новый предпросмотр")
        working, public, event = self._position_action(
            action, symbol, quote, now_ms, stop, target, health
        )
        event.update(manual_approved=True)
        self.commit(working, now_ms, [event], key)
        self.quotes[symbol] = quote
        return {"ok": True, "action": action, "result": public, "manual_approved": True}

    def heartbeat(self, now_ms: int) -> str:
        roll_day(self.account, now_ms)
        limit = update_limits(self.account, self.config)
        # No fabricated exit prices on a disconnected feed: protection resumes on fresh data.
        self.store.commit(self.account, now_ms)
        return limit or ("kill_switch" if self.config.kill_file.exists() else "")

    def recovery_gap(self, now_ms: int) -> None:
        working = copy.deepcopy(self.account)
        working.halted = "unrecoverable_data_gap"
        self.commit(working, now_ms, [{"type": "risk_halt", "reason": working.halted}])
