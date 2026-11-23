from __future__ import annotations

import asyncio
import json
import math
import random
import time
from collections.abc import Callable

from websockets.exceptions import ConnectionClosed, InvalidHandshake

from .config import Config
from .engine import Engine
from .go_transport import connect
from .http import info
from .models import INTERVAL_MS, Candle, Quote, dec
from .strategy import BreakoutStrategy

WS_URL = "wss://api.hyperliquid.xyz/ws"


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class FeedGap(RuntimeError):
    pass


class CandleBuffer:
    def __init__(self, grace_ms: int):
        self.grace_ms = grace_ms
        self.pending: dict[tuple[str, str, int], Candle] = {}
        self.last: dict[tuple[str, str], int] = {}

    def seed(self, rows: list[Candle]) -> None:
        for c in rows:
            key = (c.symbol, c.interval)
            self.last[key] = max(self.last.get(key, -1), c.start_ms)

    def put(self, candle: Candle) -> None:
        if candle.start_ms <= self.last.get((candle.symbol, candle.interval), -1):
            return  # Duplicate or late correction; never rewrite an executed decision.
        self.pending[(candle.symbol, candle.interval, candle.start_ms)] = candle
        if len(self.pending) > 2000:
            raise FeedGap("Candle backlog overflow")

    def drain(self, at_ms: int) -> list[Candle]:
        due = sorted(
            (c for c in self.pending.values() if c.end_ms + self.grace_ms <= at_ms),
            key=lambda c: (c.end_ms, -INTERVAL_MS[c.interval], c.symbol),
        )
        # Validate the WHOLE batch before consuming any candle.
        latest = dict(self.last)
        for c in due:
            key = (c.symbol, c.interval)
            last = latest.get(key)
            if last is not None and c.start_ms != last + INTERVAL_MS[c.interval]:
                raise FeedGap("Missing candle; reconnect and backfill required")
            latest[key] = c.start_ms
        self.last = latest
        for c in due:
            del self.pending[(c.symbol, c.interval, c.start_ms)]
        return due


def parse_message(message: str, symbols: tuple[str, ...]) -> tuple[list[Candle], Quote | None]:
    row = json.loads(message)
    if not isinstance(row, dict):
        raise ValueError("Expected a JSON object")
    channel = row.get("channel")
    data = row.get("data")
    if channel == "error":
        raise FeedGap("Provider rejected a subscription")
    if channel == "candle":
        rows = data if isinstance(data, list) else [data]
        candles = [Candle.from_wire(c) for c in rows]
        if any(c.symbol not in symbols for c in candles):
            raise ValueError("Unexpected candle symbol")
        return candles, None
    if channel == "l2Book":
        if data["coin"] not in symbols:
            raise ValueError("Unexpected quote symbol")
        bids, asks = data["levels"]
        if not bids or not asks:
            return [], None
        return [], Quote(data["coin"], int(data["time"]), dec(bids[0]["px"]), dec(asks[0]["px"]))
    return [], None


async def bootstrap(engine: Engine, cfg: Config, at_ms: int) -> CandleBuffer:
    """REST warmup/recovery is read-only. Historical candles can EXIT, never ENTER."""
    semaphore = asyncio.Semaphore(2)

    async def fetch(symbol: str, interval: str) -> list[Candle]:
        width = INTERVAL_MS[interval]
        start = (at_ms // width - cfg.feed.history_bars) * width
        p = engine.account.positions.get(symbol)
        if p and interval == "1m":
            recover_start = (max(p.opened_ms, p.last_bar_end_ms) // width) * width
            if at_ms - recover_start > cfg.feed.recovery_max_bars * width:
                engine.recovery_gap(at_ms)
                recover_start = (at_ms // width - cfg.feed.history_bars) * width
            start = min(start, recover_start)
        async with semaphore:
            raw = await info(
                {
                    "type": "candleSnapshot",
                    "req": {
                        "coin": symbol,
                        "interval": interval,
                        "startTime": start,
                        "endTime": at_ms,
                    },
                }
            )
        if not isinstance(raw, list):
            raise FeedGap("Unexpected candleSnapshot response")
        rows = sorted((Candle.from_wire(c) for c in raw), key=lambda c: c.start_ms)
        if any(c.symbol != symbol or c.interval != interval for c in rows):
            raise FeedGap("History symbol/interval mismatch")
        rows = [c for c in rows if c.end_ms + cfg.feed.candle_grace_ms <= at_ms]
        if not rows or rows[-1].end_ms < (at_ms - cfg.feed.candle_grace_ms) // width * width:
            raise FeedGap("Missing recent history")
        if any(a.end_ms != b.start_ms for a, b in zip(rows, rows[1:], strict=False)):
            if p and interval == "1m":
                engine.recovery_gap(at_ms)
            raise FeedGap("Non-contiguous provider history")
        if (
            p
            and interval == "1m"
            and rows[0].start_ms > max(p.opened_ms, p.last_bar_end_ms) + width
        ):
            engine.recovery_gap(at_ms)
        return rows

    groups = await asyncio.gather(*(fetch(s, i) for s in cfg.symbols for i in INTERVAL_MS))
    rows = sorted(
        (c for group in groups for c in group),
        key=lambda c: (c.end_ms, -INTERVAL_MS[c.interval], c.symbol),
    )
    engine.strategy = BreakoutStrategy(cfg.strategy, cfg.feed.history_bars)
    for c in rows:
        engine.on_candle(c, at_ms, historical=True)
    engine.heartbeat(at_ms)
    buffer = CandleBuffer(cfg.feed.candle_grace_ms)
    buffer.seed(rows)
    return buffer


class HyperliquidFeed:
    def __init__(self, cfg: Config, engine: Engine, emit: Callable[[dict], None]):
        self.cfg, self.engine, self.emit = cfg, engine, emit
        self.connected = False
        self.last_message_monotonic = 0.0
        self.buffer = CandleBuffer(cfg.feed.candle_grace_ms)
        self.messages_seen = 0
        self.quotes_seen = 0
        self.candles_closed = 0

    def market_ready(self, at_ms: int) -> bool:
        quotes_fresh = all(
            s in self.engine.quotes
            and -self.cfg.feed.max_clock_skew_ms
            <= at_ms - self.engine.quotes[s].timestamp_ms
            <= self.cfg.feed.max_quote_age_ms
            for s in self.cfg.symbols
        )
        candles_fresh = all(
            (s, i) in self.buffer.last
            and 0
            <= at_ms - self.buffer.last[(s, i)] - width
            <= width + self.cfg.feed.candle_grace_ms + self.cfg.feed.max_signal_age_ms
            for s in self.cfg.symbols
            for i, width in INTERVAL_MS.items()
        )
        return quotes_fresh and candles_fresh

    async def run(self) -> None:
        failures = 0
        while True:
            self.engine.ready = False
            self.engine.quotes.clear()
            started = time.monotonic()
            try:
                async with connect(
                    WS_URL,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=15,
                    close_timeout=5,
                    max_size=4_000_000,
                    max_queue=1024,
                ) as ws:
                    for symbol in self.cfg.symbols:
                        for interval in INTERVAL_MS:
                            await ws.send(
                                json.dumps(
                                    {
                                        "method": "subscribe",
                                        "subscription": {
                                            "type": "candle",
                                            "coin": symbol,
                                            "interval": interval,
                                        },
                                    }
                                )
                            )
                        await ws.send(
                            json.dumps(
                                {
                                    "method": "subscribe",
                                    "subscription": {"type": "l2Book", "coin": symbol},
                                }
                            )
                        )
                    self.buffer = await bootstrap(self.engine, self.cfg, now_ms())
                    self.connected = True
                    self.last_message_monotonic = time.monotonic()
                    self.emit({"type": "feed_up", "source": "Hyperliquid public data"})
                    while True:
                        message = await asyncio.wait_for(
                            ws.recv(), timeout=self.cfg.feed.silence_seconds
                        )
                        self.last_message_monotonic = time.monotonic()
                        self.messages_seen += 1
                        candles, quote = parse_message(message, self.cfg.symbols)
                        at = now_ms()
                        if quote is not None:
                            self.quotes_seen += 1
                            self.engine.on_quote(quote, at)
                        for c in candles:
                            if c.start_ms > at + self.cfg.feed.max_clock_skew_ms:
                                raise FeedGap("Future candle; check host clock")
                            self.buffer.put(c)
                        due = self.buffer.drain(at)
                        self.engine.ready = self.market_ready(at)
                        for c in due:
                            self.candles_closed += 1
                            self.engine.on_candle(c, at)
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
                OverflowError,
            ) as exc:
                # Only market/network/schema failures reconnect. Persistence/programming errors
                # propagate to supervisor and stop the process instead of hiding a broken ledger.
                if time.monotonic() - started > 120:
                    failures = 0
                failures += 1
                self.emit(
                    {"type": "feed_down", "error_class": type(exc).__name__, "retry": failures}
                )
            finally:
                self.connected = False
                self.engine.ready = False
            delay = min(60.0, 2 ** min(failures, 6)) + random.uniform(0, 1)
            await asyncio.sleep(delay)

    def health(self) -> dict:
        age = time.monotonic() - self.last_message_monotonic if self.connected else math.inf
        return {
            "connected": self.connected,
            "entries_ready": self.connected and self.market_ready(now_ms()),
            "message_age_seconds": round(age, 3) if math.isfinite(age) else None,
            "messages_seen": self.messages_seen,
            "quotes_seen": self.quotes_seen,
            "candles_closed": self.candles_closed,
        }
