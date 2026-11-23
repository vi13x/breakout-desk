"""Price alerts only consume fresh verified public quotes, never place orders."""

import copy
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from walt_breakout.price_alerts import PriceAlertStore

AT = 1_800_000_000_000


class Clock:
    def __init__(self):
        self.now = AT

    def __call__(self):
        return self.now


@pytest.fixture
def alerts(tmp_path):
    clock = Clock()
    store = PriceAlertStore(tmp_path / "alerts.sqlite3", ["BTC", "ETH"], clock_ms=clock)
    return store, clock


def market(price=100, *, stamp=AT, change=0, available=True):
    return {
        "connection_status": "live",
        "stale": False,
        "catalog": [{"symbol": "BTC", "available": available}],
        "tickers": {"BTC": {"price": price, "change24h": change, "updated_ms": stamp}},
    }


def spec(**patch):
    return {"symbol": "BTC", "kind": "above", "threshold": "101", **patch}


def test_creation_defaults_delivery_off_and_persists_without_evaluation(alerts):
    store, clock = alerts
    alert = store.create(spec())
    assert alert["enabled"] and not alert["repeat"] and not alert["notify_telegram"]
    assert alert["last_trigger_ms"] is None and alert["trigger_count"] == 0
    assert store.history() == []
    restored = PriceAlertStore(store.path, ["BTC", "ETH"], clock_ms=clock)
    assert restored.list() == [alert]


@pytest.mark.parametrize(
    "patch",
    [
        {"symbol": "UNKNOWN"},
        {"kind": []},
        {"kind": "execute"},
        {"threshold": "NaN"},
        {"threshold": "Infinity"},
        {"threshold": True},
        {"threshold": 0},
        {"threshold": -1},
        {"threshold": "1e13"},
        {"threshold": "1e-19"},
        {"enabled": 1},
        {"repeat": "true"},
        {"notify_telegram": 1},
        {"cooldown_seconds": -1},
        {"cooldown_seconds": 1.2},
        {"api_key": "not-allowed"},
        {"leverage": 100},
    ],
)
def test_invalid_settings_do_not_create_alerts(alerts, patch):
    store, _ = alerts
    with pytest.raises(ValueError):
        store.create(spec(**patch))
    assert store.list() == [] and store.history() == []


def test_above_can_trigger_on_first_fresh_quote_once_and_preserves_event_on_delete(alerts):
    store, _ = alerts
    alert = store.create(spec(notify_telegram=True))
    events = store.evaluate(market(102), AT)
    assert len(events) == 1
    event = events[0]
    assert event["type"] == "price_alert" and event["alert_id"] == alert["id"]
    assert event["price"] == "102" and event["notify_telegram"] is True
    assert event["quote_timestamp_ms"] == AT and event["source"] == "Hyperliquid public"
    assert store.evaluate(market(103, stamp=AT + 1), AT + 1) == []
    disabled = store.list()[0]
    assert not disabled["enabled"] and disabled["trigger_count"] == 1 and disabled["revision"] == 2
    store.delete(alert["id"], expected_revision=2)
    assert store.list() == [] and store.history()[0] == event


@pytest.mark.parametrize(
    ("kind", "sequence"), [("cross_up", [100, 101]), ("cross_down", [102, 101])]
)
def test_crossing_needs_a_prior_fresh_observation_and_exact_boundary_counts(alerts, kind, sequence):
    store, _ = alerts
    store.create(spec(kind=kind))
    assert store.evaluate(market(sequence[0]), AT) == []
    result = store.evaluate(market(sequence[1], stamp=AT + 1000), AT + 1000)
    assert len(result) == 1 and result[0]["value"] == "101"


def test_crossing_initially_beyond_threshold_does_not_fabricate_a_cross(alerts):
    store, _ = alerts
    store.create(spec(kind="cross_up"))
    assert store.evaluate(market(102), AT) == []
    assert store.evaluate(market(103, stamp=AT + 1), AT + 1) == []
    assert store.evaluate(market(100, stamp=AT + 2), AT + 2) == []
    assert len(store.evaluate(market(101, stamp=AT + 3), AT + 3)) == 1


def test_repeat_requires_leaving_condition_and_new_cross_after_cooldown(alerts):
    store, _ = alerts
    store.create(spec(repeat=True, cooldown_seconds=2))
    assert len(store.evaluate(market(102), AT)) == 1
    assert store.evaluate(market(103, stamp=AT + 500), AT + 500) == []
    assert store.evaluate(market(100, stamp=AT + 1000), AT + 1000) == []
    assert store.evaluate(market(102, stamp=AT + 1500), AT + 1500) == []
    assert store.evaluate(market(103, stamp=AT + 3000), AT + 3000) == []
    assert store.evaluate(market(100, stamp=AT + 4000), AT + 4000) == []
    assert len(store.evaluate(market(102, stamp=AT + 5000), AT + 5000)) == 1
    assert store.list()[0]["trigger_count"] == 2


@pytest.mark.parametrize("threshold,change", [("3", 3), ("-4", -4)])
def test_daily_change_uses_percent_field_with_direction(alerts, threshold, change):
    store, _ = alerts
    store.create(spec(kind="change_24h", threshold=threshold))
    event = store.evaluate(market(100, change=change), AT)[0]
    assert event["value"] == threshold and event["price"] == "100"


@pytest.mark.parametrize(
    "mutation",
    [
        lambda data: data.update(stale=True),
        lambda data: data.update(connection_status="disconnected"),
        lambda data: data["catalog"][0].update(available=False),
        lambda data: data.update(catalog=[]),
        lambda data: data["tickers"]["BTC"].update(updated_ms=AT - 15_001),
        lambda data: data["tickers"]["BTC"].update(updated_ms=AT + 1),
        lambda data: data["tickers"]["BTC"].update(updated_ms=True),
        lambda data: data["tickers"]["BTC"].update(price="NaN"),
        lambda data: data["tickers"]["BTC"].update(price=0),
    ],
)
def test_unverified_stale_future_or_invalid_quotes_never_fire(alerts, mutation):
    store, _ = alerts
    store.create(spec())
    data = market(102)
    mutation(data)
    assert store.evaluate(data, AT) == []
    assert store.history() == [] and store.list()[0]["last_trigger_ms"] is None


def test_tick_freshness_is_per_symbol_not_another_markets_update(alerts):
    store, _ = alerts
    store.create(spec())
    data = market(102, stamp=AT - 20_000)
    data["last_update"] = AT
    data["tickers"]["ETH"] = {"price": 200, "updated_ms": AT}
    assert store.evaluate(data, AT) == []


def test_source_gap_resets_crossing_reference_and_clock_rollback_does_not_fire(alerts):
    store, _ = alerts
    store.create(spec(kind="cross_up", repeat=True, cooldown_seconds=0))
    assert store.evaluate(market(100), AT) == []
    assert store.evaluate(market(102, stamp=AT + 20_000), AT + 20_000) == []
    assert store.evaluate(market(100, stamp=AT + 19_000), AT + 19_000) == []
    assert store.evaluate(market(100, stamp=AT + 21_000), AT + 21_000) == []
    assert len(store.evaluate(market(102, stamp=AT + 22_000), AT + 22_000)) == 1


def test_disconnected_observation_rearms_cross_without_replaying_old_stamp(alerts):
    store, _ = alerts
    store.create(spec(kind="cross_up"))
    store.evaluate(market(100), AT)
    disconnected = market(102, stamp=AT + 1000)
    disconnected["stale"] = True
    assert store.evaluate(disconnected, AT + 1000) == []
    assert store.evaluate(market(102, stamp=AT + 2000), AT + 2000) == []


def test_updates_use_cas_preserve_cooldown_and_do_not_reset_when_notification_changes(alerts):
    store, clock = alerts
    alert = store.create(spec(repeat=True, cooldown_seconds=10))
    store.evaluate(market(102), AT)
    with pytest.raises(ValueError, match="изменилось"):
        store.update(alert["id"], {"threshold": 103}, expected_revision=1)
    latest = store.list()[0]
    changed = store.update(alert["id"], {"notify_telegram": True}, latest["revision"])
    assert changed["last_trigger_ms"] == AT and changed["last_value"] == "102"
    clock.now += 1
    assert store.evaluate(market(104, stamp=AT + 1), AT + 1) == []
    store.update(alert["id"], {"threshold": "103"}, changed["revision"])
    assert store.list()[0]["last_value"] is None


def test_same_quote_and_concurrent_connections_emit_one_durable_event(alerts):
    store, clock = alerts
    store.create(spec())
    stores = [PriceAlertStore(store.path, ["BTC", "ETH"], clock_ms=clock) for _ in range(8)]
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda instance: instance.evaluate(market(102), AT), stores))
    assert sum(map(len, results)) == 1
    assert len(store.history()) == 1 and store.list()[0]["trigger_count"] == 1


def test_history_and_alert_list_copies_cannot_mutate_persisted_state(alerts):
    store, _ = alerts
    store.create(spec())
    emitted = store.evaluate(market(102), AT)
    emitted[0]["threshold"] = "999"
    listed = store.list()
    listed[0]["enabled"] = True
    assert store.history()[0]["threshold"] == "101" and not store.list()[0]["enabled"]


def test_history_retention_is_bounded_and_zero_limit_is_valid(alerts):
    store, _ = alerts
    store.create(spec(repeat=True, cooldown_seconds=0))
    for n in range(505):
        stamp = AT + n * 2
        store.evaluate(market(100, stamp=stamp), stamp)
        store.evaluate(market(102, stamp=stamp + 1), stamp + 1)
    assert len(store.history(500)) == 500 and store.history(0) == []
    assert store.list()[0]["trigger_count"] == 505


def test_alert_count_is_bounded_and_failed_update_is_atomic(alerts):
    store, _ = alerts
    first = store.create(spec())
    for n in range(49):
        store.create(spec(threshold=str(n + 1)))
    with pytest.raises(ValueError, match="предел"):
        store.create(spec())
    before = copy.deepcopy(store.list())
    with pytest.raises(ValueError):
        store.update(first["id"], {"threshold": "Infinity"})
    assert store.list() == before


def test_unknown_schema_or_trading_ledger_is_never_modified(tmp_path):
    path = tmp_path / "trading.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE state (id INTEGER PRIMARY KEY,payload TEXT)")
        connection.execute("INSERT INTO state VALUES(1,'original')")
    with pytest.raises(ValueError, match="назначения"):
        PriceAlertStore(path)
    with sqlite3.connect(path) as connection:
        tables = {
            r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert (
            tables == {"state"}
            and connection.execute("SELECT payload FROM state").fetchone()[0] == "original"
        )
