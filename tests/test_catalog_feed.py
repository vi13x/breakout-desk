import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import AT

from walt_breakout.catalog_feed import CatalogPaperFeed
from walt_breakout.config import load_config
from walt_breakout.engine import Engine
from walt_breakout.feed import FeedGap
from walt_breakout.models import INTERVAL_MS, Candle, MarketRules, Quote, dec
from walt_breakout.store import Store, read_events

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def catalog_cfg(cfg):
    return replace(
        cfg,
        symbols=("SOL", "TSLA"),
        markets={
            "SOL": cfg.markets["SOL"],
            "TSLA": MarketRules(dec(".0001"), dec(".0001"), dec(".1")),
        },
        provider_symbols={"SOL": "SOL", "TSLA": "xyz:TSLA"},
        feed=replace(cfg.feed, readiness_scope="symbol", history_bars=60),
    )


def candle(symbol, interval, start, *, low="99", high="101"):
    return Candle(
        symbol,
        interval,
        start,
        start + INTERVAL_MS[interval],
        dec("100"),
        dec(high),
        dec(low),
        dec("100"),
        dec("10"),
    )


def test_catalog_profile_contains_every_verified_mapping_with_walt_size_rules():
    cfg = load_config(ROOT / "config/paper-catalog.toml")
    mapping = json.loads((ROOT / "config/market_mappings.json").read_text())["mappings"]
    assert set(cfg.symbols) == set(mapping)
    assert len(cfg.symbols) > 4 and cfg.risk.leverage == 1
    assert cfg.feed.readiness_scope == "symbol" and not cfg.external.block_new_entries
    assert cfg.provider_symbols["TSLA"].endswith(":TSLA")
    contracts = json.loads((ROOT / "config/walt_catalog.json").read_text())["contracts"]
    tsla = next(c for c in contracts if c["base_asset"] == "TSLA")
    assert cfg.markets["TSLA"].min_qty == dec(tsla["min_size_base"])
    assert cfg.markets["TSLA"].qty_step == dec(tsla["step_size"])
    assert cfg.markets["TSLA"].min_margin == dec(tsla["min_size_quote"])


def test_existing_profiles_remain_four_and_guarded():
    guarded = load_config(ROOT / "config/paper.toml")
    isolated = load_config(ROOT / "config/paper-isolated.toml")
    assert len(guarded.symbols) == len(isolated.symbols) == 4
    assert guarded.external.block_new_entries and not guarded.provider_symbols
    assert not isolated.provider_symbols


@pytest.mark.parametrize("stale", [False, True])
def test_candidate_requires_fresh_quote_without_waiting_for_other_symbols(
    catalog_cfg, account, signal, monkeypatch, stale
):
    at = AT + 62_000
    signal = replace(signal, end_ms=AT + 60_000)
    store = Store(catalog_cfg.state_path, catalog_cfg.state_identity, account)
    engine = Engine(catalog_cfg, store)
    feed = CatalogPaperFeed(catalog_cfg, engine, lambda e: None)
    feed.connected = True
    feed._warmed.add("SOL")
    buffer = feed._buffers["SOL"]
    buffer.seed([candle("SOL", "1m", AT - 60_000), candle("SOL", "5m", AT - 300_000)])
    buffer.put(candle("SOL", "1m", AT))
    engine.strategy.add = lambda *a, **kw: signal
    monkeypatch.setattr("walt_breakout.catalog_feed.now_ms", lambda: at)

    async def request(payload):
        assert payload == {"type": "l2Book", "coin": "SOL"}
        return {
            "coin": "SOL",
            "time": at - 6000 if stale else at,
            "levels": [[{"px": "99.995"}], [{"px": "100.005"}]],
        }

    feed._request = request

    async def scenario():
        task = asyncio.create_task(feed._finalize())
        try:
            async with asyncio.timeout(2):
                while not store.seen(signal.key):
                    await asyncio.sleep(0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        assert feed.market_ready(at)
        assert "TSLA" not in engine.quotes and "TSLA" not in feed._warmed
        asyncio.run(scenario())
        if stale:
            assert not engine.account.positions
            assert read_events(catalog_cfg.state_path)[-1][1]["reason"] == "fresh_quote_unavailable"
        else:
            assert "SOL" in engine.account.positions
    finally:
        store.close()


def test_live_hip3_book_protects_open_virtual_position(catalog_cfg, account, signal, monkeypatch):
    store = Store(catalog_cfg.state_path, catalog_cfg.state_identity, account)
    engine = Engine(catalog_cfg, store)
    feed = CatalogPaperFeed(catalog_cfg, engine, lambda e: None)
    engine.ready = True
    engine.on_quote(Quote("TSLA", AT, dec("99.995"), dec("100.005")), AT)
    engine.on_signal(replace(signal, symbol="TSLA"), AT)
    assert "TSLA" in engine.account.positions
    monkeypatch.setattr("walt_breakout.catalog_feed.now_ms", lambda: AT + 1000)

    class Socket:
        done = False

        async def recv(self):
            if self.done:
                raise asyncio.CancelledError
            self.done = True
            return json.dumps(
                {
                    "channel": "l2Book",
                    "data": {
                        "coin": "xyz:TSLA",
                        "time": AT + 1000,
                        "levels": [[{"px": "97"}], [{"px": "97.01"}]],
                    },
                }
            )

    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(feed._reader(Socket()))
        assert not engine.account.positions
        event = read_events(catalog_cfg.state_path)[-1][1]
        assert event["symbol"] == "TSLA" and event["reason"] == "stop_loss"
    finally:
        store.close()


def test_reconnect_replays_gap_stop_before_current_take_profit_quote(
    catalog_cfg, account, signal, quote, monkeypatch
):
    store = Store(catalog_cfg.state_path, catalog_cfg.state_identity, account)
    engine = Engine(catalog_cfg, store)
    engine.ready = True
    engine.on_quote(quote, AT)
    engine.on_signal(signal, AT)
    feed = CatalogPaperFeed(catalog_cfg, engine, lambda e: None)
    at = AT + 60 * 300_000 + 2000
    monkeypatch.setattr("walt_breakout.catalog_feed.now_ms", lambda: at)
    feed._recovery_quotes["SOL"] = Quote("SOL", at, dec("106"), dec("106.01"))

    async def history(symbol, interval, observed):
        width = INTERVAL_MS[interval]
        rows = [candle(symbol, interval, t) for t in range(AT, AT + 60 * 300_000, width)]
        if interval == "1m":
            rows[1] = candle(symbol, interval, AT + 60_000, low="97", high="106")
        return rows

    feed._history = history
    try:
        asyncio.run(feed._warm_symbol("SOL"))
        closes = [e for _, e in read_events(catalog_cfg.state_path) if e["type"] == "paper_close"]
        assert len(closes) == 1 and closes[0]["reason"] == "bar_stop_loss"
        assert dec(closes[0]["net_pnl"]) < 0
        assert "SOL" not in feed._recovering_positions and "SOL" in feed._warmed
        assert not engine.account.positions
    finally:
        store.close()


def test_gap_invalidates_only_affected_symbol(catalog_cfg, account):
    store = Store(catalog_cfg.state_path, catalog_cfg.state_identity, account)
    try:
        feed = CatalogPaperFeed(catalog_cfg, Engine(catalog_cfg, store), lambda e: None)
        feed._warmed.update(("SOL", "TSLA"))
        feed._invalidate("SOL", "missing_closed_candle")
        assert feed._warmed == {"TSLA"}
        assert feed._queue.get_nowait() == "SOL"
        assert feed.health()["universe_count"] == 2
        assert feed.health()["warmup_complete"] == 1
        assert feed.health()["unavailable_symbols"] == {"SOL": "missing_closed_candle"}
    finally:
        store.close()


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (FeedGap("Catalog history gap"), "history_gap"),
        (FeedGap("Catalog history is stale"), "stale_history"),
        (FeedGap("Insufficient catalog history"), "insufficient_history"),
        (FeedGap("Catalog history instrument mismatch"), "history_source_mismatch"),
        (OSError("private URL/token must stay hidden"), "network_unavailable"),
        (FeedGap("private provider error must stay hidden"), "market_data_unavailable"),
        (ValueError("private payload must stay hidden"), "invalid_market_data"),
    ],
)
def test_warmup_failures_expose_only_safe_reason_codes(catalog_cfg, account, error, code):
    store = Store(catalog_cfg.state_path, catalog_cfg.state_identity, account)
    events = []
    feed = CatalogPaperFeed(catalog_cfg, Engine(catalog_cfg, store), events.append)

    async def fail(symbol):
        raise error

    feed._warm_symbol = fail

    async def scenario():
        feed._enqueue("SOL")
        task = asyncio.create_task(feed._warm_worker())
        try:
            async with asyncio.timeout(2):
                await feed._queue.join()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        asyncio.run(scenario())
        assert events == [{"type": "catalog_symbol_unavailable", "symbol": "SOL", "reason": code}]
        assert feed.health()["unavailable_symbols"] == {"SOL": code}
        assert "private" not in json.dumps([events, feed.health()])
        assert not feed._warmed and not feed._queued
    finally:
        store.close()


def test_public_book_subscription_only_for_open_virtual_positions(catalog_cfg, account):
    store = Store(catalog_cfg.state_path, catalog_cfg.state_identity, account)
    engine = Engine(catalog_cfg, store)
    engine.account.positions["TSLA"] = object()
    feed = CatalogPaperFeed(catalog_cfg, engine, lambda e: None)
    messages = []

    class Socket:
        async def send(self, message):
            messages.append(json.loads(message))

    async def scenario():
        task = asyncio.create_task(feed._protect_books(Socket()))
        try:
            async with asyncio.timeout(2):
                while not messages:
                    await asyncio.sleep(0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        asyncio.run(scenario())
        assert messages == [
            {"method": "subscribe", "subscription": {"type": "l2Book", "coin": "xyz:TSLA"}}
        ]
    finally:
        store.close()


def test_catalog_rest_budget_disallows_hidden_immediate_retries(catalog_cfg, account, monkeypatch):
    store = Store(catalog_cfg.state_path, catalog_cfg.state_identity, account)
    feed = CatalogPaperFeed(catalog_cfg, Engine(catalog_cfg, store), lambda e: None)
    calls = []

    async def fail(payload, *, attempts):
        calls.append(attempts)
        raise OSError("temporary network failure")

    monkeypatch.setattr("walt_breakout.catalog_feed.info", fail)
    try:
        with pytest.raises(OSError):
            asyncio.run(feed._request({"type": "meta"}))
        assert calls == [1]
    finally:
        store.close()
