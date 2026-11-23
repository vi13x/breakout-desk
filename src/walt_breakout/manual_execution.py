"""Owner-click previews for expiring ideas; never used by the automatic lane."""

from __future__ import annotations

import secrets
import threading
import time

from .http import post_json
from .manual_ideas import ManualIdeaBook
from .market_service import INFO_URL
from .models import Quote, Signal, dec


def millis():
    return time.time_ns() // 1_000_000


def public_quote(signal, config):
    """Fresh executable bid/ask from the documented public Hyperliquid book."""
    coin = config.provider_symbols.get(signal.symbol, signal.symbol)
    raw = post_json(INFO_URL, {"type": "l2Book", "coin": coin}, timeout=5)
    if not isinstance(raw, dict) or raw.get("coin") != coin:
        raise ValueError("Не удалось проверить котировку выбранного рынка")
    try:
        bids, asks = raw["levels"]
        return Quote(signal.symbol, int(raw["time"]), dec(bids[0]["px"]), dec(asks[0]["px"]))
    except (KeyError, TypeError, IndexError):
        raise ValueError("Нет свежей двусторонней котировки") from None


class ManualExecution:
    def __init__(self, controller, live, *, clock_ms=millis, quote_provider=public_quote):
        self.controller, self.live = controller, live
        self.clock, self.quote_provider = clock_ms, quote_provider
        self.book = ManualIdeaBook(clock_ms=clock_ms)
        self._lock = threading.RLock()
        self._pending = {}

    def offer_event(self, event):
        if event.get("type") != "manual_candidate" or event.get("source_ready") is not True:
            return
        raw = event.get("signal")
        if not isinstance(raw, dict) or raw.get("manual_only") is not True:
            return
        try:
            values = dict(raw)
            for field in ("reference", "stop", "target", "level", "atr"):
                values[field] = dec(values[field])
            values["explanation"] = tuple(values.get("explanation", ()))
            self.book.offer(Signal(**values))
        except (ValueError, KeyError, TypeError):
            return

    def _prune(self):
        now = self.clock()
        for ident, pending in list(self._pending.items()):
            if pending["public"]["expires_ms"] <= now:
                self._pending.pop(ident)
                if pending["broker_id"]:
                    self.live.cancel(pending["broker_id"])

    def list(self):
        with self._lock:
            self._prune()
            rows = []
            age = self.live.config.feed.max_signal_age_ms
            for row in self.book.list(32):
                try:
                    signal = self.book.get(row["id"])
                except ValueError:
                    continue
                row["expires_ms"] = min(row["expires_ms"], signal.end_ms + age)
                if row["expires_ms"] > self.clock():
                    rows.append(row)
            return rows[:3]

    def clear(self):
        with self._lock:
            for pending in self._pending.values():
                if pending["broker_id"]:
                    self.live.cancel(pending["broker_id"])
            self._pending.clear()
            self.book.clear()

    def _quote(self, signal):
        profile = self.controller.get_snapshot().get("profile", "guarded")
        cfg = self.controller._config(profile)
        if signal.symbol not in cfg.symbols:
            raise ValueError("Инструмент отсутствует в активном сканере")
        quote = self.quote_provider(signal, cfg)
        now = self.clock()
        if not isinstance(quote, Quote) or quote.symbol != signal.symbol:
            raise ValueError("Котировка не соответствует инструменту")
        if not -cfg.feed.max_clock_skew_ms <= now - quote.timestamp_ms <= cfg.feed.max_quote_age_ms:
            raise ValueError("Котировка устарела; повторите анализ")
        if quote.spread_bps > cfg.risk.max_spread_bps:
            raise ValueError("Спред превышает лимит риска")
        if abs(quote.mid / signal.reference - 1) * 10000 > cfg.risk.max_entry_deviation_bps:
            raise ValueError("Цена ушла от идеи; нужен новый анализ")
        if not (
            signal.stop < quote.mid < signal.target
            if signal.side == "long"
            else signal.target < quote.mid < signal.stop
        ):
            raise ValueError("Защитные уровни больше не соответствуют цене")
        return quote

    def preview(self, idea_id, mode="walt"):
        if mode not in {"walt", "paper"}:
            raise ValueError("Выберите режим Walt или paper")
        with self._lock:
            self._prune()
            if self._pending:
                raise ValueError("Сначала подтвердите или отмените предыдущий ручной предпросмотр")
            signal = self.book.get(idea_id)
            self.controller.validate_manual_source(signal)
            quote = self._quote(signal)
            broker_id = None
            if mode == "walt":
                prepared = self.live.prepare_open(
                    signal.symbol,
                    signal.side,
                    str(signal.stop),
                    str(signal.target),
                    signal_reference=quote.mid,
                    manual_only=True,
                    idea_id=idea_id,
                    manual_deadline_ms=signal.end_ms + self.live.config.feed.max_signal_age_ms,
                    manual_validator=lambda: self.controller.validate_manual_source(signal),
                )
                broker_id = prepared["id"]
                public = dict(prepared)
            else:
                if self.live.snapshot().get("automatic") or self.live.snapshot().get("enabled"):
                    raise ValueError("Для paper-входа сначала остановите реальные операции Walt")
                position = self.controller.preview_manual(signal, quote)
                public = {
                    "amount": str(position.margin),
                    "quantity": str(position.quantity),
                    "reference": str(position.entry),
                    "stop": str(position.stop),
                    "target": str(position.target),
                    "estimated_risk": str(position.risk),
                    "risk_budget": str(position.risk),
                    "warnings": [],
                    "expires_ms": self.clock() + 30_000,
                }
            try:
                # A slow venue preview must not revive an expired or superseded candle.
                self.book.get(idea_id)
                self.controller.validate_manual_source(signal)
                rows = [row for row in self.book.list(32) if row["id"] == idea_id]
                if not rows:
                    raise ValueError("Идея истекла во время предпросмотра")
                expiry = min(
                    rows[0]["expires_ms"], signal.end_ms + self.live.config.feed.max_signal_age_ms
                )
                ident = secrets.token_urlsafe(24)
                public.update(
                    id=ident,
                    symbol=signal.symbol,
                    side=signal.side,
                    strategy=signal.strategy,
                    quality=signal.quality,
                    mode=mode,
                    manual_only=True,
                    expires_ms=min(expiry, public["expires_ms"], self.clock() + 30_000),
                )
                if public["expires_ms"] <= self.clock():
                    raise ValueError("Предпросмотр устарел")
                public["warnings"] = [
                    "Ранний вход: полное подтверждение стратегии отсутствует.",
                    "SL ограничивает плановый риск; проскальзывание может увеличить убыток.",
                    *public.get("warnings", []),
                ]
                self._pending[ident] = {
                    "idea_id": idea_id,
                    "signal": signal,
                    "public": public,
                    "broker_id": broker_id,
                }
                return dict(public)
            except Exception:
                if broker_id:
                    self.live.cancel(broker_id)
                raise

    def confirm(self, ident):
        with self._lock:
            self._prune()
            pending = self._pending.pop(ident, None) if isinstance(ident, str) else None
            if pending is None:
                raise ValueError("Предпросмотр истёк, отменён или уже использован")
            try:
                signal = self.book.get(pending["idea_id"])
                if signal != pending["signal"]:
                    raise ValueError("Условия идеи изменились; нужен новый предпросмотр")
                self.controller.validate_manual_source(signal)
                quote = self._quote(signal)
                self.book.discard(pending["idea_id"])
                if pending["broker_id"]:
                    return self.live.execute(pending["broker_id"], manual_approval=True)
                return self.controller.open_manual(
                    signal,
                    quote,
                    request_id=ident,
                    maximum_quantity=dec(pending["public"]["quantity"]),
                )
            finally:
                if pending["broker_id"]:
                    self.live.cancel(pending["broker_id"])

    def cancel(self, ident):
        with self._lock:
            pending = self._pending.pop(ident, None) if isinstance(ident, str) else None
            if pending and pending["broker_id"]:
                self.live.cancel(pending["broker_id"])
        return {"ok": True, "message": "Ручной предпросмотр отменён"}
