import asyncio
import json
from dataclasses import replace

import pytest
from conftest import AT

from walt_breakout.engine import Engine
from walt_breakout.feed import CandleBuffer, FeedGap, bootstrap, parse_message
from walt_breakout.models import INTERVAL_MS, Candle, dec
from walt_breakout.store import Store


def candle(start=AT, interval="1m"):
    return Candle(
        "SOL",
        interval,
        start,
        start + INTERVAL_MS[interval],
        dec("100"),
        dec("101"),
        dec("99"),
        dec("100"),
        dec("10"),
    )


def test_in_progress_candle_waits_for_grace_and_deduplicates():
    buffer = CandleBuffer(2000)
    c = candle()
    buffer.put(c)
    buffer.put(replace(c, volume=dec("20")))
    assert buffer.drain(AT + 61_999) == []
    due = buffer.drain(AT + 62_000)
    assert len(due) == 1 and due[0].volume == dec("20")
    buffer.put(c)
    assert buffer.drain(AT + 99_999) == []


def test_gap_requires_backfill_no_synthetic_bar():
    buffer = CandleBuffer(2000)
    buffer.seed([candle()])
    buffer.put(candle(AT + 120_000))
    with pytest.raises(FeedGap):
        buffer.drain(AT + 182_000)
    assert len(buffer.pending) == 1  # Batch not partially consumed.


def test_same_close_processes_5m_before_1m():
    buffer = CandleBuffer(2000)
    buffer.put(candle(AT, "5m"))
    buffer.put(candle(AT + 240_000))
    assert [c.interval for c in buffer.drain(AT + 302_000)] == ["5m", "1m"]


def test_documented_candle_array_and_object_payloads():
    row = {
        "s": "SOL",
        "i": "1m",
        "t": AT,
        "T": AT + 59_999,
        "o": "100",
        "h": "101",
        "l": "99",
        "c": "100",
        "v": "10",
        "n": 10,
    }
    for data in [row, [row]]:
        bars, quote = parse_message(json.dumps({"channel": "candle", "data": data}), ("SOL",))
        assert quote is None and bars[0].end_ms == AT + 60_000


def test_documented_orderbook_quote():
    bars, quote = parse_message(
        json.dumps(
            {
                "channel": "l2Book",
                "data": {
                    "coin": "SOL",
                    "time": AT,
                    "levels": [[{"px": "100"}], [{"px": "100.01"}]],
                },
            }
        ),
        ("SOL",),
    )
    assert not bars and quote.bid == dec("100")


def test_subscription_error_fails_closed():
    with pytest.raises(FeedGap):
        parse_message('{"channel":"error","data":"denied"}', ("SOL",))


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-1", "0"])
def test_invalid_ohlc_rejected(bad):
    row = {
        "s": "SOL",
        "i": "1m",
        "t": AT,
        "T": AT + 59999,
        "o": bad,
        "h": "101",
        "l": "99",
        "c": "100",
        "v": "10",
    }
    with pytest.raises(ValueError):
        Candle.from_wire(row)


def test_history_bootstrap_no_entries_and_complete_warmup(cfg, account, monkeypatch):
    cfg = replace(cfg, symbols=("SOL",), markets={"SOL": cfg.markets["SOL"]})
    at = AT + 180 * 300_000 + 2000

    async def fake_info(payload):
        req = payload["req"]
        width = INTERVAL_MS[req["interval"]]
        return [
            {
                "s": "SOL",
                "i": req["interval"],
                "t": t,
                "T": t + width - 1,
                "o": "100",
                "h": "101",
                "l": "99",
                "c": "100",
                "v": "10",
            }
            for t in range(req["startTime"], (at - 2000) // width * width, width)
        ]

    monkeypatch.setattr("walt_breakout.feed.info", fake_info)
    store = Store(cfg.state_path, cfg.state_identity, account)
    try:
        engine = Engine(cfg, store)
        buffer = asyncio.run(bootstrap(engine, cfg, at))
        assert not engine.account.positions
        assert not store.connection.execute("SELECT 1 FROM signals").fetchall()
        assert len(engine.strategy.history[("SOL", "1m")]) == 180
        assert len(buffer.last) == 2
    finally:
        store.close()


def test_missing_recent_history_blocks_startup(cfg, account, monkeypatch):
    async def fake_info(payload):
        return []

    monkeypatch.setattr("walt_breakout.feed.info", fake_info)
    store = Store(cfg.state_path, cfg.state_identity, account)
    try:
        engine = Engine(cfg, store)
        with pytest.raises(FeedGap):
            asyncio.run(bootstrap(engine, cfg, AT))
        assert not engine.ready
    finally:
        store.close()


def test_reconnect_after_handshake_failure_resubscribes_and_warms_up(cfg, account, monkeypatch):
    from websockets.exceptions import InvalidHandshake

    from walt_breakout.feed import HyperliquidFeed

    attempts, subscriptions, events = [], [], []
    store = Store(cfg.state_path, cfg.state_identity, account)
    original_sleep = asyncio.sleep

    class Socket:
        async def send(self, message):
            subscriptions.append(json.loads(message))

        async def recv(self):
            await asyncio.Future()

    class Connection:
        async def __aenter__(self):
            attempts.append(1)
            if len(attempts) == 1:
                raise InvalidHandshake("temporary maintenance")
            return Socket()

        async def __aexit__(self, *args):
            return False

    async def fake_bootstrap(engine, config, at_ms):
        events.append({"type": "warmup"})
        return CandleBuffer(2000)

    async def no_delay(seconds):
        await original_sleep(0)

    monkeypatch.setattr("walt_breakout.feed.connect", lambda *a, **k: Connection())
    monkeypatch.setattr("walt_breakout.feed.bootstrap", fake_bootstrap)
    monkeypatch.setattr("walt_breakout.feed.asyncio.sleep", no_delay)

    async def scenario():
        feed = HyperliquidFeed(cfg, Engine(cfg, store), events.append)
        task = asyncio.create_task(feed.run())
        try:
            async with asyncio.timeout(2):
                while not any(e["type"] == "feed_up" for e in events):
                    await original_sleep(0)
            assert len(attempts) == 2
            assert len(subscriptions) == len(cfg.symbols) * 3
            assert events[0]["type"] == "feed_down"
            assert not feed.engine.ready  # No fresh quotes yet, even after warmup.
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert not feed.connected and not feed.engine.ready

    try:
        asyncio.run(scenario())
    finally:
        store.close()


def test_silent_symbol_blocks_ready_even_if_other_symbols_update(cfg, account):
    from walt_breakout.feed import HyperliquidFeed
    from walt_breakout.models import Quote

    store = Store(cfg.state_path, cfg.state_identity, account)
    try:
        engine = Engine(cfg, store)
        feed = HyperliquidFeed(cfg, engine, lambda e: None)
        for s in cfg.symbols:
            engine.quotes[s] = Quote(s, AT, dec("100"), dec("100.01"))
            for interval, width in INTERVAL_MS.items():
                feed.buffer.last[(s, interval)] = AT - width
        assert feed.market_ready(AT + 2000)
        engine.quotes["HYPE"] = Quote("HYPE", AT - 10_000, dec("100"), dec("100.01"))
        assert not feed.market_ready(AT + 2000)
    finally:
        store.close()
