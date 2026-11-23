"""Durable, local price alerts. No credentials, network access or order methods."""

from __future__ import annotations

import copy
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

KINDS = {"above", "below", "cross_up", "cross_down", "change_24h"}
MAX_ALERTS = 50
MAX_HISTORY = 500
MAX_AGE_MS = 15_000
SPEC_FIELDS = {
    "symbol",
    "kind",
    "threshold",
    "enabled",
    "repeat",
    "cooldown_seconds",
    "notify_telegram",
}
SYMBOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")


def _millis():
    return time.time_ns() // 1_000_000


def _decimal(value, *, negative=False):
    if isinstance(value, bool) or not isinstance(value, str | int | float | Decimal):
        raise ValueError("Введите числовой порог")
    try:
        number = Decimal(str(value))
    except (ValueError, InvalidOperation):
        raise ValueError("Некорректный числовой порог") from None
    if not number.is_finite() or not Decimal("1e-18") <= abs(number) <= Decimal("1e12"):
        raise ValueError(
            "Порог должен быть конечным ненулевым числом от 0,000000000000000001 до 1000000000000"
        )
    if not negative and number <= 0:
        raise ValueError("Цена должна быть положительной")
    return number


def _number(value):
    if isinstance(value, bool) or not isinstance(value, str | int | float | Decimal):
        return None
    try:
        number = Decimal(str(value))
        return number if number.is_finite() and abs(number) <= Decimal("1e18") else None
    except (InvalidOperation, ValueError):
        return None


def _ident(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise ValueError("Некорректный идентификатор уведомления")
    return value


class PriceAlertStore:
    def __init__(self, path, allowed_symbols=None, *, clock_ms=None, max_age_ms=MAX_AGE_MS):
        self.path = Path(path)
        self.clock = clock_ms or _millis
        if (
            not callable(self.clock)
            or type(max_age_ms) is not int
            or not 1_000 <= max_age_ms <= 60_000
        ):
            raise ValueError("Некорректные параметры времени уведомлений")
        self.max_age_ms = max_age_ms
        self.allowed_symbols = None if allowed_symbols is None else frozenset(allowed_symbols)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path, timeout=5) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                r[0]
                for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if version not in {0, 1} or version == 0 and tables:
                raise ValueError("Это хранилище другого назначения или неподдерживаемой версии")
            if tables - {
                "price_alerts",
                "price_alert_events",
                "price_alert_meta",
                "sqlite_sequence",
            }:
                raise ValueError("Это не отдельное хранилище ценовых уведомлений")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS price_alerts (
                    id TEXT PRIMARY KEY, revision INTEGER NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS price_alert_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
                    alert_id TEXT NOT NULL, timestamp_ms INTEGER NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS price_alert_meta (
                    id INTEGER PRIMARY KEY CHECK(id=1), last_clock_ms INTEGER NOT NULL
                );
                INSERT OR IGNORE INTO price_alert_meta VALUES(1,0);
                PRAGMA user_version=1;
            """)

    @contextmanager
    def _transaction(self):
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        connection.execute("PRAGMA busy_timeout=5000")
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _now(self):
        value = self.clock()
        if type(value) is not int or value < 0:
            raise ValueError("Некорректное время уведомления")
        return value

    def _spec(self, values, current=None):
        if not isinstance(values, dict) or values.keys() - SPEC_FIELDS:
            raise ValueError("Неизвестные параметры ценового уведомления")
        spec = (
            {
                "symbol": None,
                "kind": "above",
                "threshold": None,
                "enabled": True,
                "repeat": False,
                "cooldown_seconds": 300,
                "notify_telegram": False,
            }
            if current is None
            else {key: current[key] for key in SPEC_FIELDS}
        )
        spec.update(values)
        symbol, kind = spec["symbol"], spec["kind"]
        if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol):
            raise ValueError("Выберите инструмент из каталога")
        if self.allowed_symbols is not None and symbol not in self.allowed_symbols:
            raise ValueError("Инструмент отсутствует в каталоге")
        if not isinstance(kind, str) or kind not in KINDS:
            raise ValueError("Выберите поддерживаемое условие уведомления")
        threshold = _decimal(spec["threshold"], negative=kind == "change_24h")
        if kind == "change_24h" and abs(threshold) > 10_000:
            raise ValueError("Порог изменения за 24 часа не должен превышать 10000%")
        spec["threshold"] = format(threshold.normalize(), "f")
        for field in ("enabled", "repeat", "notify_telegram"):
            if type(spec[field]) is not bool:
                raise ValueError("Параметры включения и доставки должны быть логическими")
        if type(spec["cooldown_seconds"]) is not int or not 0 <= spec["cooldown_seconds"] <= 86_400:
            raise ValueError("Пауза уведомлений должна быть целым числом от 0 до 86400 секунд")
        return spec

    @staticmethod
    def _decode(row):
        if row is None:
            raise ValueError("Уведомление не найдено")
        try:
            data = json.loads(row[2])
        except (TypeError, ValueError):
            raise ValueError(
                "Хранилище уведомлений повреждено; исходные данные сохранены"
            ) from None
        if not isinstance(data, dict):
            raise ValueError("Некорректные данные уведомления")
        return {"id": row[0], "revision": row[1], **data}

    @staticmethod
    def _encode(alert):
        return json.dumps(
            {key: value for key, value in alert.items() if key not in {"id", "revision"}},
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @staticmethod
    def _check_revision(alert, expected):
        if expected is not None and (type(expected) is not int or expected != alert["revision"]):
            raise ValueError("Уведомление изменилось. Обновите список и повторите")

    @staticmethod
    def _public(alert):
        fields = SPEC_FIELDS | {
            "id",
            "revision",
            "created_ms",
            "updated_ms",
            "last_trigger_ms",
            "trigger_count",
            "last_observed_ms",
            "last_value",
        }
        return {key: copy.deepcopy(value) for key, value in alert.items() if key in fields}

    def create(self, values):
        spec = self._spec(values)
        now = self._now()
        alert = {
            "id": uuid4().hex,
            "revision": 1,
            **spec,
            "created_ms": now,
            "updated_ms": now,
            "last_trigger_ms": None,
            "trigger_count": 0,
            "last_observed_ms": None,
            "last_value": None,
            "last_condition": None,
        }
        with self._transaction() as connection:
            if connection.execute("SELECT COUNT(*) FROM price_alerts").fetchone()[0] >= MAX_ALERTS:
                raise ValueError(f"Достигнут предел: {MAX_ALERTS} уведомлений")
            connection.execute(
                "INSERT INTO price_alerts VALUES(?,?,?)",
                (alert["id"], alert["revision"], self._encode(alert)),
            )
        return self._public(alert)

    def update(self, ident, patch, expected_revision=None):
        _ident(ident)
        with self._transaction() as connection:
            alert = self._decode(
                connection.execute("SELECT * FROM price_alerts WHERE id=?", (ident,)).fetchone()
            )
            self._check_revision(alert, expected_revision)
            spec = self._spec(patch, alert)
            reset = any(
                spec[key] != alert[key]
                for key in ("symbol", "kind", "threshold", "enabled", "repeat")
            )
            alert.update(spec, revision=alert["revision"] + 1, updated_ms=self._now())
            if reset:
                alert.update(last_observed_ms=None, last_value=None, last_condition=None)
            connection.execute(
                "UPDATE price_alerts SET revision=?,payload=? WHERE id=?",
                (alert["revision"], self._encode(alert), ident),
            )
        return self._public(alert)

    def delete(self, ident, expected_revision=None):
        _ident(ident)
        with self._transaction() as connection:
            alert = self._decode(
                connection.execute("SELECT * FROM price_alerts WHERE id=?", (ident,)).fetchone()
            )
            self._check_revision(alert, expected_revision)
            connection.execute("DELETE FROM price_alerts WHERE id=?", (ident,))
        return {"id": ident, "deleted": True}

    def list(self):
        with sqlite3.connect(self.path, timeout=5) as connection:
            return [
                self._public(self._decode(row))
                for row in connection.execute("SELECT * FROM price_alerts ORDER BY id")
            ]

    def history(self, limit=100):
        if type(limit) is not int or not 0 <= limit <= MAX_HISTORY:
            raise ValueError(f"Размер истории должен быть от 0 до {MAX_HISTORY}")
        with sqlite3.connect(self.path, timeout=5) as connection:
            return [
                json.loads(row[0])
                for row in connection.execute(
                    "SELECT payload FROM price_alert_events ORDER BY sequence DESC LIMIT ?",
                    (limit,),
                )
            ]

    def snapshot(self):
        return {"alerts": self.list(), "history": self.history(100)}

    def _observation(self, market, symbol, kind, now):
        if (
            not isinstance(market, dict)
            or market.get("connection_status") != "live"
            or market.get("stale") is not False
        ):
            return None
        catalog, tickers = market.get("catalog"), market.get("tickers")
        if not isinstance(catalog, list) or not isinstance(tickers, dict):
            return None
        verified = any(
            isinstance(row, dict) and row.get("symbol") == symbol and row.get("available") is True
            for row in catalog
        )
        ticker = tickers.get(symbol)
        if not verified or not isinstance(ticker, dict):
            return None
        stamp = ticker.get("updated_ms")
        if type(stamp) is not int or not 0 <= now - stamp <= self.max_age_ms:
            return None
        price = _number(ticker.get("price"))
        if price is None or price <= 0:
            return None
        value = _number(ticker.get("change24h")) if kind == "change_24h" else price
        return (stamp, value, price) if value is not None else None

    @staticmethod
    def _condition(kind, value, threshold):
        if kind in {"above", "cross_up"}:
            return value >= threshold
        if kind in {"below", "cross_down"}:
            return value <= threshold
        return value >= threshold if threshold > 0 else value <= threshold

    @staticmethod
    def _crossed(alert, value, condition, threshold):
        previous = _number(alert.get("last_value"))
        if alert["kind"] == "cross_up":
            return previous is not None and previous < threshold <= value
        if alert["kind"] == "cross_down":
            return previous is not None and previous > threshold >= value
        return condition and alert.get("last_condition") is not True

    @staticmethod
    def _event(alert, stamp, value, price, now):
        names = {
            "above": "Цена достигла верхнего порога",
            "below": "Цена достигла нижнего порога",
            "cross_up": "Цена пересекла уровень вверх",
            "cross_down": "Цена пересекла уровень вниз",
            "change_24h": "Изменение за 24 часа достигло порога",
        }
        return {
            "id": uuid4().hex,
            "type": "price_alert",
            "alert_id": alert["id"],
            "symbol": alert["symbol"],
            "kind": alert["kind"],
            "threshold": alert["threshold"],
            "value": format(value.normalize(), "f"),
            "price": format(price.normalize(), "f"),
            "timestamp_ms": now,
            "quote_timestamp_ms": stamp,
            "source": "Hyperliquid public",
            "notify_telegram": alert["notify_telegram"],
            "message": (
                f"{alert['symbol']}: {names[alert['kind']]}. "
                f"Порог {alert['threshold']}; значение {format(value.normalize(), 'f')}."
            ),
        }

    def evaluate(self, market_snapshot, now_ms):
        if type(now_ms) is not int or now_ms < 0:
            raise ValueError("Некорректное время проверки уведомлений")
        events = []
        with self._transaction() as connection:
            last_clock = connection.execute(
                "SELECT last_clock_ms FROM price_alert_meta WHERE id=1"
            ).fetchone()[0]
            if now_ms < last_clock:
                return []
            connection.execute("UPDATE price_alert_meta SET last_clock_ms=? WHERE id=1", (now_ms,))
            alerts = [self._decode(row) for row in connection.execute("SELECT * FROM price_alerts")]
            for alert in alerts:
                if not alert["enabled"]:
                    continue
                observation = self._observation(
                    market_snapshot, alert["symbol"], alert["kind"], now_ms
                )
                if observation is None:
                    if alert["last_value"] is not None:
                        alert.update(last_value=None, last_condition=None)
                        connection.execute(
                            "UPDATE price_alerts SET payload=? WHERE id=?",
                            (self._encode(alert), alert["id"]),
                        )
                    continue
                stamp, value, price = observation
                previous_stamp = alert["last_observed_ms"]
                if previous_stamp is not None and stamp <= previous_stamp:
                    continue
                if previous_stamp is not None and stamp - previous_stamp > self.max_age_ms:
                    alert.update(last_value=None, last_condition=None)
                threshold = _decimal(alert["threshold"], negative=alert["kind"] == "change_24h")
                condition = self._condition(alert["kind"], value, threshold)
                crossed = self._crossed(alert, value, condition, threshold)
                last_trigger = alert["last_trigger_ms"]
                cooled = (
                    last_trigger is None
                    or now_ms - last_trigger >= alert["cooldown_seconds"] * 1000
                )
                if crossed and cooled:
                    event = self._event(alert, stamp, value, price, now_ms)
                    events.append(event)
                    connection.execute(
                        "INSERT INTO price_alert_events(id,alert_id,timestamp_ms,payload) "
                        "VALUES(?,?,?,?)",
                        (event["id"], alert["id"], now_ms, json.dumps(event, ensure_ascii=False)),
                    )
                    alert.update(
                        last_trigger_ms=now_ms,
                        trigger_count=alert["trigger_count"] + 1,
                        updated_ms=now_ms,
                        revision=alert["revision"] + 1,
                    )
                    if not alert["repeat"]:
                        alert["enabled"] = False
                alert.update(
                    last_observed_ms=stamp,
                    last_value=format(value.normalize(), "f"),
                    last_condition=condition,
                )
                connection.execute(
                    "UPDATE price_alerts SET revision=?,payload=? WHERE id=?",
                    (alert["revision"], self._encode(alert), alert["id"]),
                )
            if events:
                connection.execute(
                    "DELETE FROM price_alert_events WHERE sequence NOT IN "
                    "(SELECT sequence FROM price_alert_events ORDER BY sequence DESC LIMIT ?)",
                    (MAX_HISTORY,),
                )
        return copy.deepcopy(events)
