"""Broad paper scanner with incremental per-symbol warmup and verified feed mapping.

Closed candle subscriptions monitor the catalog. Depth books stream only for open
virtual positions; a fresh read-only book snapshot is required before each entry.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from dataclasses import replace

from websockets.exceptions import ConnectionClosed, InvalidHandshake

from .feed import WS_URL, CandleBuffer, FeedGap, now_ms, parse_message
from .go_transport import connect
from .http import info
from .models import INTERVAL_MS, Candle, Quote, dec


def _failure_code(exc: Exception) -> str:
    """Expose only controlled diagnostics, never arbitrary provider error text."""
    if isinstance(exc, OSError):
        return "network_unavailable"
    if isinstance(exc, FeedGap):
        return {
            "Invalid catalog history": "invalid_history",
            "Catalog history instrument mismatch": "history_source_mismatch",
            "Catalog history is stale": "stale_history",
            "Catalog history gap": "history_gap",
            "Insufficient catalog history": "insufficient_history",
            "Candle backlog overflow": "candle_backlog_overflow",
        }.get(str(exc), "market_data_unavailable")
    return "invalid_market_data"


class CatalogPaperFeed:
    def __init__(self, cfg, engine, emit):
        self.cfg, self.engine, self.emit = cfg, engine, emit
        self.mapping = dict(cfg.provider_symbols)
        self.reverse = {p: s for s, p in self.mapping.items()}
        self.connected = False
        self.last_message_monotonic = 0.0
        self.messages_seen = self.quotes_seen = self.candles_closed = 0
        self._buffers = {s: CandleBuffer(cfg.feed.candle_grace_ms) for s in cfg.symbols}
        self._warmed: set[str] = set()
        self._failed: dict[str, str] = {}
        self._recovering_positions = set(engine.account.positions)
        self._recovery_quotes = {}
        self._queued: set[str] = set()
        self._queue = asyncio.Queue()
        self._rest_gate = asyncio.Lock()
        self._next_rest = 0.0

    async def _request(self, payload):
        # Bound broad-universe REST warming to <=30 requests/minute. Public market
        # service and entry book reads share the venue IP's remaining rate budget.
        async with self._rest_gate:
            await asyncio.sleep(max(0.0, self._next_rest - time.monotonic()))
            self._next_rest = time.monotonic() + 2
        return await info(payload, attempts=1)

    def _enqueue(self, symbol):
        if symbol not in self._queued:
            self._queued.add(symbol)
            self._queue.put_nowait(symbol)

    def _invalidate(self, symbol, reason):
        self._warmed.discard(symbol)
        self._failed[symbol] = reason
        self._enqueue(symbol)
        self.emit({"type": "symbol_warmup_required", "symbol": symbol, "reason": reason})

    async def _history(self, symbol, interval, at_ms):
        width = INTERVAL_MS[interval]
        start = (at_ms // width - self.cfg.feed.history_bars) * width
        position = self.engine.account.positions.get(symbol)
        if position is not None and interval == "1m":
            recover = max(position.opened_ms, position.last_bar_end_ms) // width * width
            if at_ms - recover > self.cfg.feed.recovery_max_bars * width:
                self.engine.recovery_gap(at_ms)
            else:
                start = min(start, recover)
        raw = await self._request(
            {
                "type": "candleSnapshot",
                "req": {
                    "coin": self.mapping[symbol],
                    "interval": interval,
                    "startTime": start,
                    "endTime": at_ms,
                },
            }
        )
        if not isinstance(raw, list):
            raise FeedGap("Invalid catalog history")
        rows = []
        for row in raw:
            candle = Candle.from_wire(row)
            if candle.symbol != self.mapping[symbol] or candle.interval != interval:
                raise FeedGap("Catalog history instrument mismatch")
            if candle.end_ms + self.cfg.feed.candle_grace_ms <= at_ms:
                rows.append(replace(candle, symbol=symbol))
        rows = sorted({c.start_ms: c for c in rows}.values(), key=lambda c: c.start_ms)
        if not rows or rows[-1].end_ms < (at_ms - self.cfg.feed.candle_grace_ms) // width * width:
            raise FeedGap("Catalog history is stale")
        if any(a.end_ms != b.start_ms for a, b in zip(rows, rows[1:], strict=False)):
            if position is not None and interval == "1m":
                self.engine.recovery_gap(at_ms)
            # The strategy requires a complete fresh sequence; no gap filling.
            raise FeedGap("Catalog history gap")
        if len(rows) < max(
            self.cfg.strategy.lookback + 2,
            self.cfg.strategy.atr_period + 3,
            self.cfg.strategy.ema_slow + 2,
        ):
            raise FeedGap("Insufficient catalog history")
        return rows

    async def _warm_symbol(self, symbol):
        at = now_ms()
        groups = [await self._history(symbol, interval, at) for interval in INTERVAL_MS]
        rows = sorted(
            (c for group in groups for c in group),
            key=lambda c: (c.end_ms, -INTERVAL_MS[c.interval]),
        )
        for c in rows:
            self.engine.on_candle(c, at, historical=True)
        previous = self._buffers[symbol]
        buffer = CandleBuffer(self.cfg.feed.candle_grace_ms)
        buffer.seed(rows)
        for candle in previous.pending.values():
            buffer.put(candle)
        self._buffers[symbol] = buffer
        self._warmed.add(symbol)
        self._recovering_positions.discard(symbol)
        quote = self._recovery_quotes.pop(symbol, None)
        if quote is not None:
            self.engine.on_quote(quote, now_ms())
        self._failed.pop(symbol, None)
        self.emit(
            {
                "type": "catalog_warmup",
                "symbol": symbol,
                "completed": len(self._warmed),
                "total": len(self.cfg.symbols),
            }
        )

    async def _warm_worker(self):
        while True:
            symbol = await self._queue.get()
            try:
                await self._warm_symbol(symbol)
            except asyncio.CancelledError:
                raise
            except (OSError, ValueError, FeedGap, KeyError, TypeError) as exc:
                reason = _failure_code(exc)
                self._failed[symbol] = reason
                if symbol in self._recovering_positions:
                    self.engine.recovery_gap(now_ms())
                    self._recovering_positions.discard(symbol)
                    quote = self._recovery_quotes.pop(symbol, None)
                    if quote is not None:
                        self.engine.on_quote(quote, now_ms())
                self.emit(
                    {
                        "type": "catalog_symbol_unavailable",
                        "symbol": symbol,
                        "reason": reason,
                    }
                )
            finally:
                self._queued.discard(symbol)
                self._queue.task_done()

    def _symbol_ready(self, symbol, at):
        if symbol not in self._warmed:
            return False
        buffer = self._buffers[symbol]
        return all(
            (symbol, i) in buffer.last
            and 0
            <= at - buffer.last[(symbol, i)] - width
            <= width + self.cfg.feed.candle_grace_ms + self.cfg.feed.max_signal_age_ms
            for i, width in INTERVAL_MS.items()
        )

    def market_ready(self, at):
        return any(self._symbol_ready(s, at) for s in self._warmed)

    async def _fresh_quote(self, symbol):
        row = await self._request({"type": "l2Book", "coin": self.mapping[symbol]})
        if not isinstance(row, dict) or row.get("coin") != self.mapping[symbol]:
            raise FeedGap("Book source mismatch")
        bids, asks = row["levels"]
        if not bids or not asks:
            raise FeedGap("Empty public book")
        quote = Quote(symbol, int(row["time"]), dec(bids[0]["px"]), dec(asks[0]["px"]))
        at = now_ms()
        if (
            not -self.cfg.feed.max_clock_skew_ms
            <= at - quote.timestamp_ms
            <= self.cfg.feed.max_quote_age_ms
        ):
            raise FeedGap("Stale public book")
        self.engine.on_quote(quote, at)
        self.quotes_seen += 1
        return quote

    async def _finalize(self):
        while True:
            at = now_ms()
            for symbol in list(self._warmed):
                try:
                    due = self._buffers[symbol].drain(at)
                except FeedGap:
                    self._invalidate(symbol, "missing_closed_candle")
                    continue
                for candle in due:
                    self.candles_closed += 1
                    signal = self.engine.on_candle(candle, at, defer_entry=True)
                    if signal is None:
                        continue
                    self.engine.ready = self.connected
                    reason = ""
                    if not self._symbol_ready(symbol, at):
                        reason = "symbol_history_not_ready"
                    elif at - signal.end_ms > self.cfg.feed.max_signal_age_ms:
                        reason = "stale_signal"
                    elif symbol in self.engine.account.positions:
                        reason = "already_open"
                    elif len(self.engine.account.positions) >= self.cfg.risk.max_positions:
                        reason = "position_limit"
                    else:
                        try:
                            await self._fresh_quote(symbol)
                        except (OSError, ValueError, FeedGap, KeyError, TypeError):
                            reason = "fresh_quote_unavailable"
                    self.engine.on_signal(signal, now_ms(), blocked_reason=reason)
            await asyncio.sleep(0.5)

    async def _reader(self, ws):
        while True:
            message = await asyncio.wait_for(ws.recv(), timeout=self.cfg.feed.silence_seconds)
            self.last_message_monotonic = time.monotonic()
            self.messages_seen += 1
            candles, quote = parse_message(message, tuple(self.reverse))
            at = now_ms()
            if quote is not None:
                quote = replace(quote, symbol=self.reverse[quote.symbol])
                if quote.symbol in self._recovering_positions:
                    self._recovery_quotes[quote.symbol] = quote
                else:
                    self.engine.on_quote(quote, at)
                self.quotes_seen += 1
            for candle in candles:
                symbol = self.reverse[candle.symbol]
                if candle.start_ms > at + self.cfg.feed.max_clock_skew_ms:
                    raise FeedGap("Future catalog candle")
                self._buffers[symbol].put(replace(candle, symbol=symbol))

    async def _protect_books(self, ws):
        subscribed = set()
        while True:
            desired = set(self.engine.account.positions)
            for symbol in subscribed - desired:
                await ws.send(
                    json.dumps(
                        {
                            "method": "unsubscribe",
                            "subscription": {"type": "l2Book", "coin": self.mapping[symbol]},
                        }
                    )
                )
            for symbol in desired - subscribed:
                await ws.send(
                    json.dumps(
                        {
                            "method": "subscribe",
                            "subscription": {"type": "l2Book", "coin": self.mapping[symbol]},
                        }
                    )
                )
            subscribed = desired
            await asyncio.sleep(0.25)

    async def _retry_failed(self):
        while True:
            await asyncio.sleep(60)
            for symbol in list(self._failed):
                self._enqueue(symbol)

    async def run(self):
        failures = 0
        while True:
            self.engine.ready = False
            self.engine.quotes.clear()
            self._warmed.clear()
            self._failed.clear()
            self._recovering_positions = set(self.engine.account.positions)
            self._recovery_quotes.clear()
            self._queued.clear()
            self._queue = asyncio.Queue()
            self._buffers = {
                s: CandleBuffer(self.cfg.feed.candle_grace_ms) for s in self.cfg.symbols
            }
            jobs = []
            try:
                async with connect(
                    WS_URL,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=15,
                    close_timeout=5,
                    max_size=4_000_000,
                    max_queue=4096,
                ) as ws:
                    for symbol in self.cfg.symbols:
                        for interval in INTERVAL_MS:
                            await ws.send(
                                json.dumps(
                                    {
                                        "method": "subscribe",
                                        "subscription": {
                                            "type": "candle",
                                            "coin": self.mapping[symbol],
                                            "interval": interval,
                                        },
                                    }
                                )
                            )
                    priorities = list(self.engine.account.positions)
                    for symbol in priorities + [s for s in self.cfg.symbols if s not in priorities]:
                        self._enqueue(symbol)
                    self.connected = True
                    self.last_message_monotonic = time.monotonic()
                    self.emit(
                        {
                            "type": "feed_up",
                            "source": "Hyperliquid verified catalog",
                            "universe_count": len(self.cfg.symbols),
                        }
                    )
                    jobs = [
                        asyncio.create_task(self._reader(ws)),
                        asyncio.create_task(self._warm_worker()),
                        asyncio.create_task(self._warm_worker()),
                        asyncio.create_task(self._finalize()),
                        asyncio.create_task(self._protect_books(ws)),
                        asyncio.create_task(self._retry_failed()),
                    ]
                    finished, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
                    for task in finished:
                        task.result()
            except asyncio.CancelledError:
                raise
            except (
                OSError,
                TimeoutError,
                ConnectionClosed,
                InvalidHandshake,
                FeedGap,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                failures += 1
                self.emit(
                    {"type": "feed_down", "error_class": type(exc).__name__, "retry": failures}
                )
            finally:
                self.connected = False
                self.engine.ready = False
                for task in jobs:
                    task.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
            await asyncio.sleep(min(60, 2 ** min(failures, 6)))

    def health(self):
        age = time.monotonic() - self.last_message_monotonic if self.connected else math.inf
        return {
            "connected": self.connected,
            "entries_ready": self.connected and self.market_ready(now_ms()),
            "readiness_scope": "symbol",
            "universe_count": len(self.cfg.symbols),
            "warmup_complete": len(self._warmed),
            "warmup_failed": len(self._failed),
            "warmup_remaining": len(self.cfg.symbols) - len(self._warmed),
            "unavailable_symbols": {s: self._failed[s] for s in sorted(self._failed)},
            "message_age_seconds": round(age, 3) if math.isfinite(age) else None,
            "messages_seen": self.messages_seen,
            "quotes_seen": self.quotes_seen,
            "candles_closed": self.candles_closed,
        }
