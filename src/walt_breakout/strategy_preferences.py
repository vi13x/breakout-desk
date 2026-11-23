"""Per-strategy indicator settings; isolated from execution/risk credentials."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .config import StrategyConfig
from .strategy_catalog import STRATEGY_MODES

INTEGER_LIMITS = {
    "lookback": (5, 100),
    "atr_period": (2, 100),
    "ema_fast": (2, 50),
    "ema_slow": (3, 100),
}
DECIMAL_LIMITS = {
    "volume_multiplier": ("0.5", "5"),
    "buffer_atr": ("0", "1"),
    "stop_atr": ("0.5", "5"),
    "reward_risk": ("1", "8"),
    "min_atr_pct": ("0.0001", "0.1"),
    "max_atr_pct": ("0.001", "0.5"),
    "min_body_fraction": ("0", "1"),
}
PARAMETER_FIELDS = frozenset(INTEGER_LIMITS) | frozenset(DECIMAL_LIMITS)
LABELS = {
    "lookback": "Длина диапазона",
    "atr_period": "Период ATR",
    "ema_fast": "Быстрая EMA",
    "ema_slow": "Медленная EMA",
    "volume_multiplier": "Множитель объёма",
    "buffer_atr": "Буфер в ATR",
    "stop_atr": "Стоп в ATR",
    "reward_risk": "Отношение цели к риску",
    "min_atr_pct": "Минимальная волатильность",
    "max_atr_pct": "Максимальная волатильность",
    "min_body_fraction": "Минимальная доля тела свечи",
}
_TABLES = {"strategy_parameter_meta", "strategy_parameters"}


class StrategyParameterConflict(ValueError):
    pass


def _mode(value):
    if not isinstance(value, str) or value not in STRATEGY_MODES:
        raise ValueError("Выберите доступную стратегию")
    return value


def _integer(name, value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,3}", value.strip()):
        value = int(value.strip())
    lower, upper = INTEGER_LIMITS[name]
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{LABELS[name]}: целое число от {lower} до {upper}")
    return value


def _decimal(name, value):
    if isinstance(value, bool) or not isinstance(value, str | int | float | Decimal):
        raise ValueError(f"{LABELS[name]}: требуется число")
    if isinstance(value, str) and len(value) > 64:
        raise ValueError(f"{LABELS[name]}: некорректное число")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{LABELS[name]}: некорректное число") from None
    lower, upper = DECIMAL_LIMITS[name]
    if not number.is_finite() or not Decimal(lower) <= number <= Decimal(upper):
        raise ValueError(f"{LABELS[name]}: допустимый диапазон {lower}–{upper}")
    # Keep serialization and later rendering bounded even for tiny exponents.
    if number and number.adjusted() < -18:
        raise ValueError(f"{LABELS[name]}: не более 18 значимых десятичных разрядов")
    text = format(number, "f") if number else "0"
    text = text.rstrip("0").rstrip(".") if "." in text else text
    if "." in text and len(text.partition(".")[2]) > 18:
        raise ValueError(f"{LABELS[name]}: не более 18 знаков после запятой")
    return text


def validate_parameters(values, current=None, *, complete=False):
    if not isinstance(values, dict) or values.keys() - PARAMETER_FIELDS:
        raise ValueError("Неизвестное поле параметров стратегии")
    if complete and values.keys() != PARAMETER_FIELDS:
        raise ValueError("Сохранённые параметры стратегии неполны")
    result = {} if current is None else dict(current)
    for name, value in values.items():
        result[name] = _integer(name, value) if name in INTEGER_LIMITS else _decimal(name, value)
    if result.keys() != PARAMETER_FIELDS:
        raise ValueError("Для стратегии нужны все параметры индикаторов")
    if result["ema_fast"] >= result["ema_slow"]:
        raise ValueError("Быстрая EMA должна быть короче медленной")
    if Decimal(result["min_atr_pct"]) >= Decimal(result["max_atr_pct"]):
        raise ValueError("Минимальная волатильность должна быть меньше максимальной")
    return {key: result[key] for key in (*INTEGER_LIMITS, *DECIMAL_LIMITS)}


def _defaults(config):
    if not isinstance(config, StrategyConfig):
        raise ValueError("Нужна базовая конфигурация выбранного профиля")
    return validate_parameters(
        {name: getattr(config, name) for name in PARAMETER_FIELDS}, complete=True
    )


def _revision(value):
    if value is None:
        return 0
    if type(value) is not int or value < 0:
        raise ValueError("Некорректная версия параметров")
    return value


class StrategyParameterStore:
    def __init__(self, path):
        self.path = Path(path).resolve()
        if self.path.suffix.lower() not in {".sqlite3", ".sqlite", ".db"}:
            raise ValueError("Для параметров нужен отдельный файл SQLite")
        self._lock = threading.RLock()
        self._check_existing()

    @staticmethod
    def _tables(connection):
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }

    @classmethod
    def _schema(cls, connection):
        tables = cls._tables(connection)
        if not tables:
            return False
        if tables != _TABLES:
            raise ValueError(
                "Параметрам стратегии нужен отдельный файл; торговый ledger менять нельзя"
            )
        try:
            row = connection.execute(
                "SELECT version FROM strategy_parameter_meta WHERE id=1"
            ).fetchone()
            columns = {
                column[1] for column in connection.execute("PRAGMA table_info(strategy_parameters)")
            }
        except sqlite3.DatabaseError:
            raise ValueError("Не удалось проверить формат параметров стратегии") from None
        if (
            row is None
            or row[0] != 1
            or columns != {"mode", "revision", "parameters_json", "deleted"}
        ):
            raise ValueError("Формат параметров стратегии не поддерживается")
        return True

    def _check_existing(self):
        if not self.path.exists():
            return False
        try:
            with sqlite3.connect(
                self.path.as_uri() + "?mode=ro", uri=True, timeout=3
            ) as connection:
                return self._schema(connection)
        except sqlite3.DatabaseError:
            raise ValueError(
                "Файл параметров стратегии повреждён или имеет другой формат"
            ) from None

    @contextmanager
    def _write_connection(self):
        # Recheck in read-only mode before obtaining a writer, then again under its transaction.
        self._check_existing()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=3)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            if not self._schema(connection):
                connection.execute(
                    "CREATE TABLE strategy_parameter_meta (id INTEGER PRIMARY KEY CHECK(id=1),"
                    "version INTEGER NOT NULL)"
                )
                connection.execute("INSERT INTO strategy_parameter_meta VALUES (1,1)")
                connection.execute(
                    "CREATE TABLE strategy_parameters (mode TEXT PRIMARY KEY,"
                    "revision INTEGER NOT NULL CHECK(revision>=1),parameters_json TEXT,"
                    "deleted INTEGER NOT NULL CHECK(deleted IN (0,1)))"
                )
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _row(connection, mode):
        row = connection.execute(
            "SELECT revision,parameters_json,deleted FROM strategy_parameters WHERE mode=?", (mode,)
        ).fetchone()
        if row is None:
            return None
        if type(row["revision"]) is not int or row["revision"] < 1 or row["deleted"] not in (0, 1):
            raise ValueError("Сохранённая версия параметров повреждена")
        if row["deleted"]:
            if row["parameters_json"] is not None:
                raise ValueError("Сохранённый сброс параметров повреждён")
            return {"revision": row["revision"], "parameters": None, "overridden": False}
        try:
            values = json.loads(row["parameters_json"])
        except (ValueError, TypeError):
            raise ValueError("Сохранённые параметры стратегии повреждены") from None
        return {
            "revision": row["revision"],
            "parameters": validate_parameters(values, complete=True),
            "overridden": True,
        }

    @staticmethod
    def _public(mode, defaults, row):
        return {
            "mode": mode,
            "parameters": dict(
                defaults if row is None or not row["overridden"] else row["parameters"]
            ),
            "defaults": dict(defaults),
            "revision": 0 if row is None else row["revision"],
            "overridden": bool(row and row["overridden"]),
        }

    def get(self, mode, defaults):
        mode, baseline = _mode(mode), _defaults(defaults)
        if not self.path.exists():
            return self._public(mode, baseline, None)
        try:
            with (
                self._lock,
                sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=3) as connection,
            ):
                connection.row_factory = sqlite3.Row
                row = self._row(connection, mode) if self._schema(connection) else None
                return self._public(mode, baseline, row)
        except sqlite3.DatabaseError:
            raise ValueError("Не удалось прочитать параметры стратегии") from None

    @staticmethod
    def _compare(row, expected):
        current = 0 if row is None else row["revision"]
        if expected != current:
            raise StrategyParameterConflict(
                "Параметры уже изменились. Обновите форму и повторите сохранение"
            )
        return current

    def save(self, mode, values, defaults, expected_revision):
        mode, baseline, expected = _mode(mode), _defaults(defaults), _revision(expected_revision)
        # Validate shape before any directory or database is created.
        if not isinstance(values, dict) or values.keys() - PARAMETER_FIELDS:
            raise ValueError("Неизвестное поле параметров стратегии")
        snapshot = self.get(mode, defaults)
        if snapshot["revision"] != expected:
            raise StrategyParameterConflict("Параметры уже изменились. Обновите форму")
        validate_parameters(values, snapshot["parameters"])
        with self._lock, self._write_connection() as connection:
            row = self._row(connection, mode)
            revision = self._compare(row, expected) + 1
            current = baseline if row is None or not row["overridden"] else row["parameters"]
            parameters = validate_parameters(values, current)
            connection.execute(
                "INSERT INTO strategy_parameters VALUES (?,?,?,0) ON CONFLICT(mode) DO UPDATE SET "
                "revision=excluded.revision,parameters_json=excluded.parameters_json,deleted=0",
                (mode, revision, json.dumps(parameters, sort_keys=True, separators=(",", ":"))),
            )
            return self._public(
                mode,
                baseline,
                {
                    "revision": revision,
                    "parameters": parameters,
                    "overridden": True,
                },
            )

    def reset(self, mode, defaults, expected_revision):
        mode, baseline, expected = _mode(mode), _defaults(defaults), _revision(expected_revision)
        if self.get(mode, defaults)["revision"] != expected:
            raise StrategyParameterConflict("Параметры уже изменились. Обновите форму")
        with self._lock, self._write_connection() as connection:
            row = self._row(connection, mode)
            revision = self._compare(row, expected) + 1
            connection.execute(
                "INSERT INTO strategy_parameters VALUES (?,?,NULL,1) "
                "ON CONFLICT(mode) DO UPDATE SET "
                "revision=excluded.revision,parameters_json=NULL,deleted=1",
                (mode, revision),
            )
            return self._public(
                mode,
                baseline,
                {
                    "revision": revision,
                    "parameters": None,
                    "overridden": False,
                },
            )

    def apply(self, config):
        identity = config.ledger_identity or config.state_identity
        saved = self.get(config.strategy.mode, config.strategy)
        parameters = {
            name: Decimal(value) if name in DECIMAL_LIMITS else value
            for name, value in saved["parameters"].items()
        }
        strategy = replace(config.strategy, **parameters)
        required_history = max(
            strategy.lookback + 2,
            strategy.atr_period + 3,
            strategy.ema_slow + 2,
            config.advanced.rsi_period + 1,
        )
        history_bars = max(config.feed.history_bars, required_history)
        return replace(
            config,
            ledger_identity=identity,
            strategy=strategy,
            feed=replace(
                config.feed,
                history_bars=history_bars,
                recovery_max_bars=max(config.feed.recovery_max_bars, history_bars),
            ),
        )
