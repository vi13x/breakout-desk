"""Personal layouts and watchlists, kept separate from trading permissions."""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .store import ProcessLock

VERSION = 1
MAX_WORKSPACES = 12
MAX_WATCHLISTS = 6
MAX_SYMBOLS = 100
MAX_IMPORT_BYTES = 262_144
INTERVALS = {"1m", "5m", "15m", "1h", "4h"}
CATEGORIES = {"all", "crypto", "stocks", "commodities", "forex", "indices", "other"}
SORT_ORDERS = {"volume", "name", "change"}
SYMBOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,40}")


def _text(value, label, maximum, *, empty=False):
    if not isinstance(value, str) or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{label}: недопустимый текст")
    value = value.strip()
    if len(value) > maximum or not empty and not value:
        raise ValueError(f"{label}: допустимая длина от {0 if empty else 1} до {maximum}")
    return value


def _identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("Некорректный идентификатор рабочего пространства или списка")
    return value


def _boolean(value, label):
    if type(value) is not bool:
        raise ValueError(f"{label}: требуется логическое значение")
    return value


class WorkspaceStore:
    def __init__(self, path, allowed_symbols=None):
        self.path = Path(path)
        self._thread_lock = threading.RLock()
        self.allowed_symbols = None if allowed_symbols is None else frozenset(allowed_symbols)
        if self.allowed_symbols is not None and any(
            not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol)
            for symbol in self.allowed_symbols
        ):
            raise ValueError("Каталог содержит некорректный инструмент")

    @contextmanager
    def _locked(self):
        with self._thread_lock:
            deadline = time.monotonic() + 3
            while True:
                try:
                    lock = ProcessLock(self.path.with_name(self.path.name + ".lock"))
                    break
                except RuntimeError:
                    if time.monotonic() >= deadline:
                        raise ValueError(
                            "Настройки уже изменяются другим окном. Повторите сохранение"
                        ) from None
                    time.sleep(0.01)
            try:
                yield
            finally:
                lock.close()

    def _symbol(self, value, *, optional=False):
        if value is None and optional:
            return None
        if not isinstance(value, str) or not SYMBOL.fullmatch(value):
            raise ValueError("Выберите инструмент из каталога")
        if self.allowed_symbols is not None and value not in self.allowed_symbols:
            raise ValueError(f"Инструмент отсутствует в каталоге: {value}")
        return value

    def _symbols(self, value):
        if not isinstance(value, list) or len(value) > MAX_SYMBOLS:
            raise ValueError(f"В списке может быть не более {MAX_SYMBOLS} инструментов")
        return list(dict.fromkeys(self._symbol(symbol) for symbol in value))

    def _chart(self, value):
        fields = {"show_ema", "show_volume", "focus", "table_expanded"}
        if not isinstance(value, dict) or value.keys() != fields:
            raise ValueError("Проверьте параметры отображения графика")
        return {name: _boolean(value[name], name) for name in fields}

    def _filters(self, value):
        if not isinstance(value, dict) or value.keys() != {
            "category",
            "sort",
            "search",
            "favorites_only",
        }:
            raise ValueError("Проверьте фильтры каталога")
        if not isinstance(value["category"], str) or value["category"] not in CATEGORIES:
            raise ValueError("Неизвестная категория рынка")
        if not isinstance(value["sort"], str) or value["sort"] not in SORT_ORDERS:
            raise ValueError("Неизвестная сортировка рынка")
        return {
            "category": value["category"],
            "sort": value["sort"],
            "search": _text(value["search"], "Поиск", 80, empty=True),
            "favorites_only": _boolean(value["favorites_only"], "Только избранное"),
        }

    def _watchlists(self, value):
        if not isinstance(value, list) or len(value) > MAX_WATCHLISTS:
            raise ValueError(f"Допускается не более {MAX_WATCHLISTS} списков наблюдения")
        result, identifiers = [], set()
        for row in value:
            if not isinstance(row, dict) or row.keys() != {"id", "name", "symbols"}:
                raise ValueError("Некорректный список наблюдения")
            ident = _identifier(row["id"])
            if ident in identifiers:
                raise ValueError("Идентификаторы списков наблюдения должны различаться")
            identifiers.add(ident)
            result.append(
                {
                    "id": ident,
                    "name": _text(row["name"], "Название списка", 64),
                    "symbols": self._symbols(row["symbols"]),
                }
            )
        return result

    def _workspace(self, value):
        if not isinstance(value, dict) or value.keys() != {
            "id",
            "name",
            "selected_symbol",
            "interval",
            "chart",
            "filters",
            "favorites",
            "watchlists",
        }:
            raise ValueError("Неизвестные или отсутствующие поля рабочего пространства")
        if not isinstance(value["interval"], str) or value["interval"] not in INTERVALS:
            raise ValueError("Недопустимый интервал графика")
        return {
            "id": _identifier(value["id"]),
            "name": _text(value["name"], "Название", 64),
            "selected_symbol": self._symbol(value["selected_symbol"], optional=True),
            "interval": value["interval"],
            "chart": self._chart(value["chart"]),
            "filters": self._filters(value["filters"]),
            "favorites": self._symbols(value["favorites"]),
            "watchlists": self._watchlists(value["watchlists"]),
        }

    def _document(self, value):
        if not isinstance(value, dict) or value.keys() != {
            "version",
            "revision",
            "active_id",
            "workspaces",
        }:
            raise ValueError("Некорректный файл рабочих пространств")
        if type(value["version"]) is not int or value["version"] != VERSION:
            raise ValueError("Версия рабочих пространств не поддерживается")
        if type(value["revision"]) is not int or value["revision"] < 0:
            raise ValueError("Некорректная ревизия настроек")
        rows = value["workspaces"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_WORKSPACES:
            raise ValueError(f"Требуется от 1 до {MAX_WORKSPACES} рабочих пространств")
        rows = [self._workspace(row) for row in rows]
        ids = [row["id"] for row in rows]
        if len(set(ids)) != len(ids) or value["active_id"] not in ids:
            raise ValueError("Активное пространство или идентификаторы некорректны")
        return {
            "version": VERSION,
            "revision": value["revision"],
            "active_id": value["active_id"],
            "workspaces": rows,
        }

    def _default(self):
        if self.allowed_symbols is None:
            symbols = ["BTC", "ETH", "SOL", "HYPE"]
        else:
            symbols = [s for s in ("BTC", "ETH", "SOL", "HYPE") if s in self.allowed_symbols]
            if not symbols and self.allowed_symbols:
                symbols = [sorted(self.allowed_symbols)[0]]
        row = {
            "id": "default",
            "name": "Основное",
            "selected_symbol": symbols[0] if symbols else None,
            "interval": "5m",
            "chart": {
                "show_ema": True,
                "show_volume": True,
                "focus": False,
                "table_expanded": False,
            },
            "filters": {"category": "all", "sort": "volume", "search": "", "favorites_only": False},
            "favorites": symbols,
            "watchlists": [{"id": "main", "name": "Основной список", "symbols": symbols}],
        }
        return {"version": VERSION, "revision": 0, "active_id": "default", "workspaces": [row]}

    def _read(self):
        if not self.path.exists():
            return self._default()
        if self.path.stat().st_size > MAX_IMPORT_BYTES:
            raise ValueError("Файл рабочих пространств превышает допустимый размер")
        try:
            return self._document(json.loads(self.path.read_text(encoding="utf-8")))
        except (UnicodeError, json.JSONDecodeError):
            raise ValueError("Файл рабочих пространств повреждён; исходный файл сохранён") from None

    def _write(self, document):
        encoded = json.dumps(document, ensure_ascii=False, indent=2)
        if len(encoded.encode("utf-8")) > MAX_IMPORT_BYTES:
            raise ValueError("Слишком большой набор рабочих пространств")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + "." + uuid4().hex + ".tmp")
        try:
            with temporary.open("w", encoding="utf-8", newline="\n") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _revision(document, expected):
        if expected is not None and (type(expected) is not int or expected != document["revision"]):
            raise ValueError("Настройки изменились в другом окне. Обновите данные и повторите")

    def snapshot(self):
        with self._locked():
            return copy.deepcopy(self._read())

    get = snapshot

    def _change(self, callback, expected_revision):
        with self._locked():
            document = self._read()
            self._revision(document, expected_revision)
            callback(document)
            document["revision"] += 1
            document = self._document(document)
            self._write(document)
            return copy.deepcopy(document)

    @staticmethod
    def _find(document, ident):
        return next((row for row in document["workspaces"] if row["id"] == ident), None)

    def save(self, workspace_id, patch, expected_revision=None):
        _identifier(workspace_id)
        allowed = {
            "name",
            "selected_symbol",
            "interval",
            "chart",
            "filters",
            "favorites",
            "watchlists",
        }
        if not isinstance(patch, dict) or patch.keys() - allowed:
            raise ValueError("Проверьте изменяемые поля рабочего пространства")
        patch = copy.deepcopy(patch)

        def update(document):
            row = self._find(document, workspace_id)
            if row is None:
                raise ValueError("Рабочее пространство не найдено")
            for key, value in patch.items():
                if key in {"chart", "filters"}:
                    if not isinstance(value, dict) or value.keys() - row[key].keys():
                        raise ValueError("Неизвестные параметры графика или фильтра")
                    row[key] = {**row[key], **value}
                else:
                    row[key] = value

        return self._change(update, expected_revision)

    def create(self, name, copy_from=None, expected_revision=None):
        name = _text(name, "Название", 64)
        if copy_from is not None:
            _identifier(copy_from)

        def add(document):
            if len(document["workspaces"]) >= MAX_WORKSPACES:
                raise ValueError(f"Достигнут предел: {MAX_WORKSPACES} рабочих пространств")
            source = (
                self._default()["workspaces"][0]
                if copy_from is None
                else self._find(document, copy_from)
            )
            if source is None:
                raise ValueError("Исходное рабочее пространство не найдено")
            row = copy.deepcopy(source)
            row.update(id=uuid4().hex[:16], name=name)
            document["workspaces"].append(row)
            document["active_id"] = row["id"]

        return self._change(add, expected_revision)

    def remove(self, workspace_id, expected_revision=None):
        _identifier(workspace_id)

        def remove(document):
            if self._find(document, workspace_id) is None:
                raise ValueError("Рабочее пространство не найдено")
            if len(document["workspaces"]) == 1:
                raise ValueError("Последнее рабочее пространство удалить нельзя")
            document["workspaces"] = [
                row for row in document["workspaces"] if row["id"] != workspace_id
            ]
            if document["active_id"] == workspace_id:
                document["active_id"] = document["workspaces"][0]["id"]

        return self._change(remove, expected_revision)

    def activate(self, workspace_id, expected_revision=None):
        _identifier(workspace_id)

        def activate(document):
            if self._find(document, workspace_id) is None:
                raise ValueError("Рабочее пространство не найдено")
            document["active_id"] = workspace_id

        return self._change(activate, expected_revision)

    def export_json(self):
        return json.dumps(self.snapshot(), ensure_ascii=False, indent=2)

    def import_json(self, text, expected_revision=None):
        if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_IMPORT_BYTES:
            raise ValueError("Файл импорта превышает допустимый размер")
        try:
            incoming = self._document(json.loads(text))
        except json.JSONDecodeError:
            raise ValueError("Импорт должен содержать корректный JSON") from None

        def replace(document):
            document.update(
                active_id=incoming["active_id"], workspaces=copy.deepcopy(incoming["workspaces"])
            )

        return self._change(replace, expected_revision)
