import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from walt_breakout.catalog import load_catalog
from walt_breakout.market_service import (
    HISTORY_INTERVALS,
    SYMBOLS,
    MarketService,
    normalize_history,
)

AT = 1_767_225_600_000


def wire(t=AT, symbol="BTC", interval="1m", close="100.5"):
    return {
        "s": symbol,
        "i": interval,
        "t": t,
        "T": t + HISTORY_INTERVALS[interval] - 1,
        "o": "100",
        "h": "101",
        "l": "99",
        "c": close,
        "v": "12.5",
    }


@pytest.mark.parametrize("interval", HISTORY_INTERVALS)
def test_history_normalizes_supported_intervals_sorted_deduplicated(interval):
    width = HISTORY_INTERVALS[interval]
    rows = [
        wire(AT + width, interval=interval),
        wire(AT, interval=interval),
        wire(AT, interval=interval, close="100.75"),
    ]
    result = normalize_history(rows, "BTC", interval, 300, AT + width * 2)
    assert len(result) == 2
    assert result[0]["time"] == AT // 1000 and result[1]["time"] == (AT + width) // 1000
    assert result[0]["close"] == 100.75 and result[0]["volume"] == 12.5


@pytest.mark.parametrize(
    "changes",
    [
        {"s": "ETH"},
        {"i": "5m"},
        {"c": "NaN"},
        {"o": "Infinity"},
        {"v": "-1"},
        {"l": "102"},
        {"h": "99"},
        {"T": AT + 60000},
    ],
)
def test_history_rejects_invalid_provider_data(changes):
    row = {**wire(), **changes}
    with pytest.raises((ValueError, KeyError)):
        normalize_history([row], "BTC", "1m", 300, AT + 60_000)


@pytest.mark.parametrize(
    "symbol,interval,limit",
    [
        ("BAD", "1m", 300),
        ("BTC", "2m", 300),
        ("BTC", "1m", 0),
        ("BTC", "1m", True),
        ("BTC", "1m", 1001),
    ],
)
def test_history_request_input_validation(symbol, interval, limit):
    with pytest.raises(ValueError):
        MarketService().history(symbol, interval, limit)


def test_history_cache_is_copy_isolated_and_per_key_locked(monkeypatch):
    calls = []

    def fetch(url, payload, **kwargs):
        calls.append(payload)
        time.sleep(0.02)
        return [wire()]

    monkeypatch.setattr("walt_breakout.market_service.post_json", fetch)
    monkeypatch.setattr("walt_breakout.market_service._millis", lambda: AT + 60_000)
    service = MarketService()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: service.history("BTC", "1m"), range(4)))
    assert len(calls) == 1
    results[0][0]["close"] = 0
    assert service.history("BTC", "1m")[0]["close"] == 100.5
    assert calls[0]["type"] == "candleSnapshot"


def test_history_error_does_not_fabricate_candles(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("network unavailable")

    monkeypatch.setattr("walt_breakout.market_service.post_json", fail)
    monkeypatch.setattr("walt_breakout.market_service.time.sleep", lambda _: None)
    service = MarketService()
    with pytest.raises(RuntimeError, match="историю"):
        service.history("BTC", "1m")
    assert service.snapshot()["history_error"]
    assert service.snapshot()["tickers"]["BTC"]["price"] is None


def test_transient_history_network_failure_recovers_without_inventing_bars(monkeypatch):
    attempts = []

    def fetch(*args, **kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            raise OSError("transient TLS failure")
        return [wire()]

    monkeypatch.setattr("walt_breakout.market_service.post_json", fetch)
    monkeypatch.setattr("walt_breakout.market_service.time.sleep", lambda _: None)
    monkeypatch.setattr("walt_breakout.market_service._millis", lambda: AT + 60_000)
    service = MarketService()
    assert service.history("BTC", "1m")[0]["close"] == 100.5
    assert len(attempts) == 3 and not service.snapshot()["history_error"]


def test_all_mids_and_orderbook_update_public_snapshot():
    service = MarketService()
    service._handle_message(
        json.dumps(
            {"channel": "allMids", "data": {"mids": {"BTC": "100", "ETH": "90", "OTHER": "5"}}}
        ),
        AT,
    )
    service._handle_message(
        json.dumps(
            {
                "channel": "l2Book",
                "data": {
                    "coin": "BTC",
                    "time": AT,
                    "levels": [[{"px": "99.9"}], [{"px": "100.1"}]],
                },
            }
        ),
        AT,
    )
    state = service.snapshot()
    assert state["tickers"]["BTC"]["price"] == 100
    assert state["tickers"]["BTC"]["bid"] == 99.9
    assert state["tickers"]["BTC"]["ask"] == 100.1
    assert state["tickers"]["BTC"]["spread_bps"] == pytest.approx(20)
    assert state["tickers"]["SOL"]["price"] is None
    state["tickers"]["BTC"]["price"] = 0
    assert service.snapshot()["tickers"]["BTC"]["price"] == 100


def test_stale_and_crossed_books_do_not_replace_valid_prices():
    service = MarketService()
    service._handle_message(
        json.dumps({"channel": "allMids", "data": {"mids": {"BTC": "100"}}}), AT
    )
    service._handle_message(
        json.dumps(
            {
                "channel": "l2Book",
                "data": {
                    "coin": "BTC",
                    "time": AT - 31_000,
                    "levels": [[{"px": "90"}], [{"px": "91"}]],
                },
            }
        ),
        AT,
    )
    assert service.snapshot()["tickers"]["BTC"]["price"] == 100
    with pytest.raises(ValueError, match="Crossed"):
        service._handle_message(
            json.dumps(
                {
                    "channel": "l2Book",
                    "data": {
                        "coin": "BTC",
                        "time": AT,
                        "levels": [[{"px": "101"}], [{"px": "100"}]],
                    },
                }
            ),
            AT,
        )


def test_documented_metadata_shapes_and_funding_units():
    service = MarketService()
    universe = [{"name": s} for s in SYMBOLS]
    ctxs = [
        {
            "midPx": "100",
            "markPx": "100.1",
            "prevDayPx": "90",
            "dayNtlVlm": "1234.5",
            "funding": "-0.0001",
        }
        for _ in SYMBOLS
    ]
    service._apply_metadata([{"universe": universe}, ctxs], AT)
    state = service.snapshot()
    for symbol in SYMBOLS:
        ticker = state["tickers"][symbol]
        assert ticker["price"] == 100
        assert ticker["volume24h"] == 1234.5
        assert ticker["change24h"] == pytest.approx(11.111111)
        assert ticker["funding"] == -0.0001 and ticker["funding_pct"] == -0.01
    service._handle_message(
        json.dumps({"channel": "allMids", "data": {"mids": {"BTC": "99"}}}), AT + 1000
    )
    assert service.snapshot()["tickers"]["BTC"]["change24h"] == pytest.approx(10)


def test_invalid_metadata_fails_without_partial_mutation():
    service = MarketService()
    with pytest.raises(ValueError):
        service._apply_metadata([{"universe": [{"name": "BTC"}]}, []], AT)
    assert service.snapshot()["tickers"]["BTC"]["price"] is None


def test_background_lifecycle_and_cancellation_without_network(monkeypatch):
    async def idle(self):
        await asyncio.Future()

    monkeypatch.setattr(MarketService, "_run", idle)
    service = MarketService()
    assert service.start()
    assert not service.start()
    until = time.monotonic() + 2
    while service._task is None and time.monotonic() < until:
        time.sleep(0.01)
    assert service.stop(timeout=2)
    assert service.snapshot()["connection_status"] == "stopped"


@pytest.fixture
def multi_market(tmp_path):
    catalog = tmp_path / "walt.json"
    mappings = tmp_path / "mappings.json"
    catalog.write_text(
        json.dumps(
            {
                "contracts": [
                    {"base_asset": "BTC", "contract_id": 1, "contract_name": "BTC-USDC"},
                    {"base_asset": "TSLA", "contract_id": 101, "contract_name": "TSLA-USDC"},
                    {"base_asset": "EURUSD", "contract_id": 102, "contract_name": "EURUSD-USDC"},
                    {
                        "base_asset": "1000BONK",
                        "contract_id": 103,
                        "contract_name": "1000BONK-USDC",
                    },
                ]
            }
        )
    )
    mappings.write_text(
        json.dumps(
            {
                "mappings": {
                    "BTC": {"provider_symbol": "BTC", "dex": ""},
                    "TSLA": {"provider_symbol": "xyz:TSLA", "dex": "xyz"},
                    # An alias with unverified units is deliberately rejected.
                    "1000BONK": {"provider_symbol": "kBONK", "dex": ""},
                }
            }
        )
    )
    return catalog, mappings


def test_catalog_keeps_every_walt_instrument_without_inventing_aliases(multi_market):
    catalog, mappings = multi_market
    rows = load_catalog(catalog, mappings)
    assert [r["symbol"] for r in rows] == ["BTC", "TSLA", "EURUSD", "1000BONK"]
    by_symbol = {r["symbol"]: r for r in rows}
    assert by_symbol["TSLA"]["provider_symbol"] == "xyz:TSLA"
    assert by_symbol["TSLA"]["type"] == "stocks"
    assert by_symbol["EURUSD"]["type"] == "fx"
    assert not by_symbol["EURUSD"]["available"]
    assert not by_symbol["1000BONK"]["available"]
    assert by_symbol["1000BONK"]["provider_symbol"] is None


def test_unmapped_instruments_are_visible_but_have_no_fake_prices(multi_market, monkeypatch):
    catalog, mappings = multi_market
    service = MarketService(catalog_path=catalog, mappings_path=mappings)
    state = service.snapshot()
    assert state["instrument_count"] == 4 and state["available_count"] == 2
    assert state["tickers"]["EURUSD"]["price"] is None
    assert not state["tickers"]["EURUSD"]["available"]
    assert len(state["catalog"]) == 4

    def fail(*args, **kwargs):
        raise AssertionError("An unmapped asset must not cause an invented API request")

    monkeypatch.setattr("walt_breakout.market_service.post_json", fail)
    with pytest.raises(RuntimeError, match="источника"):
        service.history("EURUSD", "5m")
    service._handle_message(
        json.dumps(
            {
                "channel": "allMids",
                "data": {"mids": {"kBONK": "30", "EURUSD": "1.1", "xyz:TSLA": "200"}},
            }
        ),
        AT,
    )
    assert service.snapshot()["tickers"]["1000BONK"]["price"] is None
    assert service.snapshot()["tickers"]["EURUSD"]["price"] is None
    assert service.snapshot()["tickers"]["TSLA"]["price"] == 200


def test_hip3_history_uses_verified_provider_symbol(multi_market, monkeypatch):
    catalog, mappings = multi_market
    calls = []

    def fetch(url, payload, **kwargs):
        calls.append(payload)
        return [wire(symbol="xyz:TSLA")]

    monkeypatch.setattr("walt_breakout.market_service.post_json", fetch)
    monkeypatch.setattr("walt_breakout.market_service._millis", lambda: AT + 60_000)
    service = MarketService(catalog_path=catalog, mappings_path=mappings)
    result = service.history("TSLA", "1m")
    assert calls[0]["req"]["coin"] == "xyz:TSLA"
    assert result[0]["close"] == 100.5
    assert service._selected_symbol == "TSLA"


def test_hip3_metadata_and_book_route_back_to_walt_symbol(multi_market):
    catalog, mappings = multi_market
    service = MarketService(catalog_path=catalog, mappings_path=mappings)
    service._apply_metadata(
        [
            {"universe": [{"name": "xyz:TSLA"}]},
            [
                {
                    "midPx": "200",
                    "markPx": "201",
                    "prevDayPx": "190",
                    "dayNtlVlm": "1234",
                    "funding": "0.0001",
                }
            ],
        ],
        AT,
        "xyz",
    )
    service._handle_message(
        json.dumps(
            {
                "channel": "l2Book",
                "data": {
                    "coin": "xyz:TSLA",
                    "time": AT,
                    "levels": [[{"px": "199"}], [{"px": "201"}]],
                },
            }
        ),
        AT,
    )
    ticker = service.snapshot()["tickers"]["TSLA"]
    assert ticker["price"] == 200 and ticker["bid"] == 199 and ticker["ask"] == 201
    assert ticker["volume24h"] == 1234


def test_exact_suffix_mapping_rejects_wrong_dex(multi_market):
    catalog, mappings = multi_market
    raw = json.loads(mappings.read_text())
    raw["mappings"]["TSLA"]["dex"] = "other"
    mappings.write_text(json.dumps(raw))
    rows = load_catalog(catalog, mappings)
    assert not next(r for r in rows if r["symbol"] == "TSLA")["available"]


def test_default_service_uses_full_walt_catalog_not_fixed_four():
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "config/walt_catalog.json"
    raw = json.loads(path.read_text())
    service = MarketService()
    assert set(service.snapshot()["tickers"]) == {c["base_asset"] for c in raw["contracts"]}
    assert len(service.catalog()) > 4


def test_explicit_four_is_available_for_small_test_instances():
    service = MarketService(symbols=("BTC", "ETH", "SOL", "HYPE"))
    assert len(service.catalog()) == 4
    assert set(service.snapshot()["tickers"]) == {"BTC", "ETH", "SOL", "HYPE"}


def test_websocket_subscribes_all_dex_mids_but_only_selected_book(multi_market, monkeypatch):
    catalog, mappings = multi_market
    service = MarketService(catalog_path=catalog, mappings_path=mappings)
    messages = []

    class Socket:
        def __init__(self):
            self.received = 0

        async def send(self, message):
            messages.append(json.loads(message))

        async def recv(self):
            self.received += 1
            if self.received == 1:
                service.select_symbol("TSLA")
                return json.dumps({"channel": "allMids", "data": {"mids": {"BTC": "100"}}})
            await asyncio.Future()

    class Connection:
        async def __aenter__(self):
            return Socket()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("walt_breakout.market_service.connect", lambda *a, **k: Connection())

    async def scenario():
        task = asyncio.create_task(service._websocket_loop())
        try:
            async with asyncio.timeout(2):
                while not any(m["subscription"].get("coin") == "xyz:TSLA" for m in messages):
                    await asyncio.sleep(0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    mids = [m["subscription"]["dex"] for m in messages if m["subscription"]["type"] == "allMids"]
    assert set(mids) == {"", "xyz"}
    books = [m for m in messages if m["subscription"]["type"] == "l2Book"]
    assert books == [
        {"method": "subscribe", "subscription": {"type": "l2Book", "coin": "BTC"}},
        {"method": "unsubscribe", "subscription": {"type": "l2Book", "coin": "BTC"}},
        {"method": "subscribe", "subscription": {"type": "l2Book", "coin": "xyz:TSLA"}},
    ]
