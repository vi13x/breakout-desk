"""Independent public Hyperliquid market display; no account or order access.

Wire formats: official Hyperliquid info endpoint / perpetuals and WS subscription
documentation. Funding is an hourly fraction; change24h is a percentage.
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
import threading
import time
from datetime import UTC, datetime

from websockets.exceptions import ConnectionClosed, InvalidHandshake

from .catalog import CORE_SYMBOLS, load_catalog
from .go_transport import connect
from .http import post_json

SYMBOLS = CORE_SYMBOLS  # Compatibility for old callers; service universe is catalog-driven.
HISTORY_INTERVALS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}
INFO_URL = "https://api.hyperliquid.xyz/info"
WS_URL = "wss://api.hyperliquid.xyz/ws"


def _number(value, *, positive: bool = False) -> float:
    if isinstance(value, bool):
        raise ValueError("Boolean is not a market number")
    result = float(value)
    if not math.isfinite(result) or (positive and result <= 0):
        raise ValueError("Invalid market number")
    return result


def _millis() -> int:
    return time.time_ns() // 1_000_000


def normalize_history(raw, symbol: str, interval: str, limit: int, at_ms: int) -> list[dict]:
    if not isinstance(raw, list):
        raise ValueError("Expected candleSnapshot array")
    width = HISTORY_INTERVALS[interval]
    records = {}
    for row in raw:
        if not isinstance(row, dict) or row.get("s") != symbol or row.get("i") != interval:
            raise ValueError("History instrument mismatch")
        stamp = int(row["t"])
        if stamp < 0 or stamp % width or int(row["T"]) != stamp + width - 1 or stamp > at_ms + 3000:
            raise ValueError("Invalid candle time")
        o, h, low, close = (_number(row[k], positive=True) for k in ("o", "h", "l", "c"))
        volume = _number(row["v"])
        if low > min(o, close) or h < max(o, close) or low > h or volume < 0:
            raise ValueError("Invalid OHLCV candle")
        records[stamp] = {
            "time": stamp // 1000,
            "open": o,
            "high": h,
            "low": low,
            "close": close,
            "volume": volume,
        }
    return [records[t] for t in sorted(records)][-limit:]


class MarketService:
    def __init__(self, catalog_path=None, symbols=None, mappings_path=None):
        self._catalog = load_catalog(catalog_path, mappings_path, symbols)
        self.symbols = tuple(row["symbol"] for row in self._catalog)
        self._by_symbol = {row["symbol"]: row for row in self._catalog}
        self._provider_to_symbol = {
            row["provider_symbol"]: row["symbol"] for row in self._catalog if row["available"]
        }
        self._dexes = tuple(sorted({row["dex"] for row in self._catalog if row["available"]}))
        self._selected_symbol = "BTC" if "BTC" in self._by_symbol else self.symbols[0]
        self._lock = threading.RLock()
        self._history_guard = threading.Lock()
        self._history_locks: dict[tuple, threading.Lock] = {}
        self._history_cache: dict[tuple, tuple[float, list[dict]]] = {}
        self._http_slots = threading.BoundedSemaphore(3)
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._stop_requested = False
        self._running = False
        self._prev_day: dict[str, float] = {}
        self._state = {
            "source": "Hyperliquid public market data",
            "connection_status": "idle",
            "last_update": None,
            "last_update_iso": None,
            "error": "",
            "metadata_error": "",
            "history_error": "",
            "tickers": {
                s: {
                    **self._by_symbol[s],
                    "price": None,
                    "change24h": None,
                    "volume24h": None,
                    "funding": None,
                    "funding_pct": None,
                    "bid": None,
                    "ask": None,
                    "spread": None,
                    "spread_bps": None,
                    "updated_ms": None,
                }
                for s in self.symbols
            },
        }

    def catalog(self) -> list[dict]:
        return copy.deepcopy(self._catalog)

    def select_symbol(self, symbol: str) -> bool:
        if symbol not in self._by_symbol:
            raise ValueError("Unknown Walt instrument")
        with self._lock:
            self._selected_symbol = symbol
        return self._by_symbol[symbol]["available"]

    def snapshot(self) -> dict:
        with self._lock:
            result = copy.deepcopy(self._state)
        stamp = result["last_update"]
        result["age_ms"] = max(0, _millis() - stamp) if stamp is not None else None
        result["stale"] = stamp is None or result["age_ms"] > 15_000
        result["catalog"] = self.catalog()
        result["instrument_count"] = len(self.symbols)
        result["available_count"] = len(self._provider_to_symbol)
        return result

    def _touch(self, stamp: int) -> None:
        self._state["last_update"] = stamp
        self._state["last_update_iso"] = datetime.fromtimestamp(stamp / 1000, UTC).isoformat()

    def _set_price(self, symbol: str, price: float, stamp: int) -> None:
        ticker = self._state["tickers"][symbol]
        ticker.update(price=price, updated_ms=stamp)
        previous = self._prev_day.get(symbol)
        if previous:
            ticker["change24h"] = (price / previous - 1) * 100

    def _apply_metadata(self, raw, stamp: int, dex: str = "") -> None:
        if (
            not isinstance(raw, list)
            or len(raw) != 2
            or not isinstance(raw[0], dict)
            or not isinstance(raw[0].get("universe"), list)
            or not isinstance(raw[1], list)
            or len(raw[0]["universe"]) != len(raw[1])
        ):
            raise ValueError("Invalid metaAndAssetCtxs response")
        parsed = []
        for asset, context in zip(raw[0]["universe"], raw[1], strict=True):
            provider = asset.get("name")
            if dex and isinstance(provider, str) and ":" not in provider:
                provider = dex + ":" + provider
            symbol = self._provider_to_symbol.get(provider)
            if symbol is None:
                continue
            previous = _number(context["prevDayPx"], positive=True)
            price = _number(context.get("midPx") or context["markPx"], positive=True)
            volume = _number(context["dayNtlVlm"])
            funding = _number(context["funding"])
            if volume < 0:
                raise ValueError("Negative volume")
            parsed.append((symbol, previous, price, volume, funding))
        if not parsed:
            raise ValueError("No requested markets in metadata")
        with self._lock:
            for symbol, previous, price, volume, funding in parsed:
                self._prev_day[symbol] = previous
                ticker = self._state["tickers"][symbol]
                if ticker["updated_ms"] is None or stamp - ticker["updated_ms"] > 10_000:
                    self._set_price(symbol, price, stamp)
                ticker.update(
                    change24h=(ticker["price"] / previous - 1) * 100,
                    volume24h=volume,
                    funding=funding,
                    funding_pct=funding * 100,
                )
            self._state["metadata_error"] = ""
            self._touch(stamp)

    def _handle_message(self, message: str, received_ms: int) -> None:
        row = json.loads(message)
        if not isinstance(row, dict):
            raise ValueError("Expected WebSocket object")
        channel, data = row.get("channel"), row.get("data")
        if channel == "error":
            raise ValueError("Subscription rejected")
        if channel == "allMids":
            if not isinstance(data, dict) or not isinstance(data.get("mids"), dict):
                raise ValueError("Invalid allMids message")
            updates = {
                self._provider_to_symbol[p]: _number(v, positive=True)
                for p, v in data["mids"].items()
                if p in self._provider_to_symbol
            }
            with self._lock:
                for symbol, price in updates.items():
                    self._set_price(symbol, price, received_ms)
                if updates:
                    self._touch(received_ms)
        elif channel == "l2Book":
            if not isinstance(data, dict):
                raise ValueError("Invalid l2Book message")
            symbol = self._provider_to_symbol.get(data.get("coin"))
            if symbol is None:
                return
            stamp = int(data["time"])
            if stamp > received_ms + 5000 or received_ms - stamp > 30_000:
                return
            bids, asks = data["levels"]
            if not bids or not asks:
                return
            bid, ask = _number(bids[0]["px"], positive=True), _number(asks[0]["px"], positive=True)
            if bid > ask:
                raise ValueError("Crossed order book")
            with self._lock:
                ticker = self._state["tickers"][symbol]
                old_stamp = ticker.get("book_updated_ms")
                if old_stamp is not None and stamp < old_stamp:
                    return
                self._set_price(symbol, (bid + ask) / 2, stamp)
                ticker.update(
                    bid=bid,
                    ask=ask,
                    spread=ask - bid,
                    spread_bps=(ask - bid) / ((bid + ask) / 2) * 10_000,
                    book_updated_ms=stamp,
                )
                self._touch(received_ms)

    def history(self, symbol: str, interval: str, limit: int = 300, *, select=True) -> list[dict]:
        if symbol not in self._by_symbol or interval not in HISTORY_INTERVALS:
            raise ValueError("Unknown symbol or interval")
        if not (self.select_symbol(symbol) if select else self._by_symbol[symbol]["available"]):
            raise RuntimeError("Для инструмента нет подтверждённого источника графика")
        provider = self._by_symbol[symbol]["provider_symbol"]
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("History limit must be an integer in 1..1000")
        key = (symbol, interval, limit)
        with self._history_guard:
            key_lock = self._history_locks.setdefault(key, threading.Lock())
        with key_lock:
            with self._history_guard:
                cached = self._history_cache.get(key)
                if cached and time.monotonic() - cached[0] < 3:
                    return copy.deepcopy(cached[1])
            at = _millis()
            width = HISTORY_INTERVALS[interval]
            try:
                with self._http_slots:
                    for attempt in range(3):
                        try:
                            raw = post_json(
                                INFO_URL,
                                {
                                    "type": "candleSnapshot",
                                    "req": {
                                        "coin": provider,
                                        "interval": interval,
                                        "startTime": (at // width - limit) * width,
                                        "endTime": at,
                                    },
                                },
                                timeout=10,
                            )
                            break
                        except OSError:
                            if attempt == 2:
                                raise
                            time.sleep(0.5 * (attempt + 1))
                records = normalize_history(raw, provider, interval, limit, at)
                if not records:
                    raise ValueError("Empty market history")
            except Exception as exc:
                with self._lock:
                    self._state["history_error"] = f"История недоступна ({type(exc).__name__})"
                raise RuntimeError("Не удалось загрузить историю рынка") from None
            with self._history_guard:
                self._history_cache[key] = (time.monotonic(), records)
                if len(self._history_cache) > 64:
                    oldest = min(self._history_cache, key=lambda k: self._history_cache[k][0])
                    self._history_cache.pop(oldest, None)
            with self._lock:
                self._state["history_error"] = ""
            return copy.deepcopy(records)

    async def _metadata_loop(self) -> None:
        slots = asyncio.Semaphore(2)

        async def refresh(dex):
            try:
                async with slots:
                    raw = await asyncio.to_thread(
                        post_json, INFO_URL, {"type": "metaAndAssetCtxs", "dex": dex}, timeout=10
                    )
                self._apply_metadata(raw, _millis(), dex)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                with self._lock:
                    self._state["metadata_error"] = f"Обзор рынка недоступен ({type(exc).__name__})"

        while True:
            await asyncio.gather(*(refresh(dex) for dex in self._dexes))
            await asyncio.sleep(60)

    async def _websocket_loop(self) -> None:
        if not self._dexes:
            with self._lock:
                self._state.update(
                    connection_status="unavailable", error="Нет подтверждённых источников"
                )
            await asyncio.Future()
        failures = 0
        while True:
            with self._lock:
                self._state["connection_status"] = "connecting" if failures == 0 else "reconnecting"
            try:
                async with connect(
                    WS_URL,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=15,
                    close_timeout=3,
                    max_size=2_000_000,
                    max_queue=64,
                ) as ws:
                    for dex in self._dexes:
                        await ws.send(
                            json.dumps(
                                {
                                    "method": "subscribe",
                                    "subscription": {"type": "allMids", "dex": dex},
                                }
                            )
                        )
                    with self._lock:
                        self._state.update(connection_status="live", error="")
                    failures = 0
                    current_book = None
                    last_message = time.monotonic()
                    while True:
                        with self._lock:
                            selected = self._by_symbol[self._selected_symbol]["provider_symbol"]
                        if selected != current_book:
                            if current_book is not None:
                                await ws.send(
                                    json.dumps(
                                        {
                                            "method": "unsubscribe",
                                            "subscription": {
                                                "type": "l2Book",
                                                "coin": current_book,
                                            },
                                        }
                                    )
                                )
                            if selected is not None:
                                await ws.send(
                                    json.dumps(
                                        {
                                            "method": "subscribe",
                                            "subscription": {"type": "l2Book", "coin": selected},
                                        }
                                    )
                                )
                            current_book = selected
                        try:
                            message = await asyncio.wait_for(ws.recv(), timeout=1)
                        except TimeoutError:
                            if time.monotonic() - last_message > 30:
                                raise
                            continue
                        last_message = time.monotonic()
                        self._handle_message(message, _millis())
            except asyncio.CancelledError:
                raise
            except (
                OSError,
                TimeoutError,
                ConnectionClosed,
                InvalidHandshake,
                ValueError,
                KeyError,
                TypeError,
                OverflowError,
            ) as exc:
                failures += 1
                with self._lock:
                    self._state.update(
                        connection_status="reconnecting",
                        error=f"Нет потока рынка ({type(exc).__name__})",
                    )
                await asyncio.sleep(min(30, 2 ** min(failures, 5)))

    async def _run(self) -> None:
        jobs = [
            asyncio.create_task(self._websocket_loop()),
            asyncio.create_task(self._metadata_loop()),
        ]
        try:
            await asyncio.gather(*jobs)
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)

    def start(self) -> bool:
        with self._lock:
            if self._running:
                return False
            self._running, self._stop_requested = True, False
            self._state.update(connection_status="connecting", error="")
            self._thread = threading.Thread(
                target=self._worker, daemon=True, name="public-market-data"
            )
            self._thread.start()
        return True

    def _worker(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        task = loop.create_task(self._run())
        with self._lock:
            self._loop, self._task = loop, task
            if self._stop_requested:
                task.cancel()
        try:
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            with self._lock:
                self._state["error"] = f"Сервис рынка остановлен ({type(exc).__name__})"
        finally:
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()
            with self._lock:
                self._loop = self._task = None
                self._running = False
                self._state["connection_status"] = "stopped"

    def stop(self, timeout: float = 3.0) -> bool:
        with self._lock:
            self._stop_requested = True
            if self._loop is not None and self._task is not None:
                try:
                    self._loop.call_soon_threadsafe(self._task.cancel)
                except RuntimeError:
                    pass
            thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout)
        with self._lock:
            return not self._running
