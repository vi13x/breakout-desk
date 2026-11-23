"""Local trade annotations, independent from all execution/account ledgers."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path

STATUSES = ("new", "reviewed", "watch", "archived")
MAX_ENTRIES = 10_000
MAX_REVISIONS = 25
MAX_HISTORY = 20_000
FIELDS = {"notes", "tags", "favorite", "pinned", "status"}
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,159}")


class JournalConflict(ValueError):
    pass


def _trade_id(value):
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise ValueError("Некорректный идентификатор сделки")
    return value


def _revision(value, *, optional=False):
    if optional and value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError("Некорректная версия заметки")
    return value


def _tag(value):
    if not isinstance(value, str):
        raise ValueError("Метка должна быть текстом")
    if any(ord(char) < 32 for char in value):
        raise ValueError("Метка должна занимать одну строку без управляющих символов")
    value = " ".join(unicodedata.normalize("NFKC", value).strip().casefold().split())
    if not 1 <= len(value) <= 32 or not all(char.isalnum() or char in "_-.: " for char in value):
        raise ValueError("Метка: от 1 до 32 букв, цифр, пробелов или _-.: ")
    return value


def _tags(values):
    if not isinstance(values, list) or len(values) > 12:
        raise ValueError("Допускается список не более 12 меток")
    return sorted({_tag(value) for value in values})


def _patch(values):
    if not isinstance(values, dict) or not values or values.keys() - FIELDS:
        raise ValueError("Неизвестное или пустое изменение заметки")
    result = {}
    for key, value in values.items():
        if key == "notes":
            if not isinstance(value, str) or len(value) > 4000 or "\x00" in value:
                raise ValueError("Заметка должна содержать не более 4000 символов")
            result[key] = value
        elif key == "tags":
            result[key] = _tags(value)
        elif key in {"favorite", "pinned"}:
            if type(value) is not bool:
                raise ValueError("Признаки избранного и закрепления должны быть логическими")
            result[key] = value
        elif not isinstance(value, str) or value not in STATUSES:
            raise ValueError("Выберите допустимый статус разбора")
        else:
            result[key] = value
    return result


def _like(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class TradeJournal:
    def __init__(self, path, *, clock_ms=None):
        self.path = Path(path).resolve()
        if self.path.suffix.lower() not in {".sqlite3", ".sqlite", ".db"}:
            raise ValueError("Для журнала нужен отдельный файл SQLite")
        self._clock = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self._lock = threading.RLock()
        self._check_existing()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            connection.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS journal_meta (
                    id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL
                );
                INSERT OR IGNORE INTO journal_meta VALUES (1,1);
                CREATE TABLE IF NOT EXISTS journal_entries (
                    trade_id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    created_ms INTEGER NOT NULL,
                    updated_ms INTEGER NOT NULL,
                    notes TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    favorite INTEGER NOT NULL CHECK(favorite IN (0,1)),
                    pinned INTEGER NOT NULL CHECK(pinned IN (0,1)),
                    status TEXT NOT NULL,
                    search_text TEXT NOT NULL,
                    deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1))
                );
                CREATE INDEX IF NOT EXISTS journal_updated
                    ON journal_entries(deleted,pinned DESC,favorite DESC,updated_ms DESC);
                CREATE TABLE IF NOT EXISTS journal_history (
                    id INTEGER PRIMARY KEY,
                    trade_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    changed_ms INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    UNIQUE(trade_id,revision)
                );
                CREATE INDEX IF NOT EXISTS journal_history_trade
                    ON journal_history(trade_id,revision DESC);
            """)
            if connection.execute("SELECT version FROM journal_meta WHERE id=1").fetchone()[0] != 1:
                raise ValueError("Версия персонального журнала не поддерживается")

    def _check_existing(self):
        if not self.path.exists():
            return
        allowed = {"journal_meta", "journal_entries", "journal_history", "sqlite_sequence"}
        try:
            with sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True) as connection:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if tables - allowed:
                    raise ValueError(
                        "Журналу нужен отдельный файл; торговый ledger изменять нельзя"
                    )
                if "journal_meta" in tables:
                    version = connection.execute(
                        "SELECT version FROM journal_meta WHERE id=1"
                    ).fetchone()
                    if version is None or version[0] != 1:
                        raise ValueError("Версия персонального журнала не поддерживается")
        except sqlite3.DatabaseError:
            raise ValueError(
                "Файл персонального журнала повреждён или имеет другой формат"
            ) from None

    @contextmanager
    def _connection(self, *, write=False):
        connection = sqlite3.connect(self.path, timeout=3)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout=3000")
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _now(self):
        value = self._clock()
        if type(value) is not int or value < 0:
            raise ValueError("Некорректное время заметки")
        return value

    @staticmethod
    def _public(row):
        if row is None:
            return None
        return {
            "trade_id": row["trade_id"],
            "revision": row["revision"],
            "created_ms": row["created_ms"],
            "updated_ms": row["updated_ms"],
            "notes": row["notes"],
            "tags": json.loads(row["tags_json"]),
            "favorite": bool(row["favorite"]),
            "pinned": bool(row["pinned"]),
            "status": row["status"],
            "deleted": bool(row["deleted"]),
        }

    @staticmethod
    def _existing(connection, ident):
        return connection.execute(
            "SELECT * FROM journal_entries WHERE trade_id=?", (ident,)
        ).fetchone()

    @staticmethod
    def _check_revision(existing, expected):
        current = existing["revision"] if existing else 0
        if existing is None and expected in (None, 0):
            return
        if expected is None or expected != current:
            raise JournalConflict("Заметка уже изменилась. Обновите её перед сохранением")

    def get_entry(self, trade_id, *, include_deleted=False):
        ident = _trade_id(trade_id)
        if type(include_deleted) is not bool:
            raise ValueError("Некорректный режим просмотра")
        with self._connection() as connection:
            row = self._existing(connection, ident)
            return (
                None
                if row is not None and row["deleted"] and not include_deleted
                else self._public(row)
            )

    @staticmethod
    def _filters(filters):
        if filters is None:
            filters = {}
        if not isinstance(filters, dict) or filters.keys() - {
            "search",
            "tag",
            "tags",
            "tag_mode",
            "favorite",
            "pinned",
            "status",
            "trade_ids",
        }:
            raise ValueError("Некорректные фильтры журнала")
        where, parameters = ["deleted=0"], []
        search = filters.get("search", "")
        if not isinstance(search, str) or len(search) > 128:
            raise ValueError("Строка поиска должна содержать не более 128 символов")
        if search.strip():
            where.append("search_text LIKE ? ESCAPE '\\'")
            parameters.append("%" + _like(search.strip().casefold()) + "%")
        for key in ("favorite", "pinned"):
            if key in filters:
                if type(filters[key]) is not bool:
                    raise ValueError("Некорректный логический фильтр")
                where.append(key + "=?")
                parameters.append(int(filters[key]))
        if filters.get("status") not in (None, ""):
            status = filters["status"]
            if not isinstance(status, str) or status not in STATUSES:
                raise ValueError("Некорректный статус разбора")
            where.append("status=?")
            parameters.append(status)
        raw_tags = filters.get("tags")
        if raw_tags is None:
            tag = filters.get("tag")
            raw_tags = [tag] if tag not in (None, "") else []
        tags = _tags(raw_tags)
        tag_mode = filters.get("tag_mode", "all")
        if not isinstance(tag_mode, str) or tag_mode not in {"all", "any"}:
            raise ValueError("Режим меток должен быть all или any")
        if tags:
            operator = " AND " if tag_mode == "all" else " OR "
            where.append("(" + operator.join("tags_json LIKE ? ESCAPE '\\'" for _ in tags) + ")")
            parameters.extend(
                "%" + _like(json.dumps(tag, ensure_ascii=False)) + "%" for tag in tags
            )
        if "trade_ids" in filters:
            identifiers = filters["trade_ids"]
            if not isinstance(identifiers, list) or len(identifiers) > 500:
                raise ValueError("Некорректный список сделок")
            identifiers = list(dict.fromkeys(_trade_id(ident) for ident in identifiers))
            if not identifiers:
                where.append("0=1")
            else:
                where.append("trade_id IN (" + ",".join("?" for _ in identifiers) + ")")
                parameters.extend(identifiers)
        return " AND ".join(where), parameters

    def list_entries(self, filters=None, limit=100, offset=0):
        if (
            type(limit) is not int
            or not 1 <= limit <= 500
            or type(offset) is not int
            or not 0 <= offset <= MAX_ENTRIES
        ):
            raise ValueError("Некорректная страница журнала")
        where, parameters = self._filters(filters)
        with self._connection() as connection:
            # `where` contains only constant clauses; user values use ? placeholders.
            total = connection.execute(
                "SELECT count(*) FROM journal_entries WHERE " + where,  # nosec B608
                parameters,
            ).fetchone()[0]
            rows = connection.execute(
                "SELECT * FROM journal_entries WHERE "  # nosec B608
                + where
                + " ORDER BY pinned DESC,favorite DESC,updated_ms DESC,trade_id ASC"
                " LIMIT ? OFFSET ?",
                (*parameters, limit, offset),
            ).fetchall()
        return {
            "items": [self._public(row) for row in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    def _write(self, connection, ident, patch, expected, now, *, deleted=False, action="saved"):
        existing = self._existing(connection, ident)
        self._check_revision(existing, expected)
        if existing is None:
            count = connection.execute("SELECT count(*) FROM journal_entries").fetchone()[0]
            if count >= MAX_ENTRIES:
                raise ValueError("Достигнут лимит персонального журнала")
            current = {"notes": "", "tags": [], "favorite": False, "pinned": False, "status": "new"}
            created, revision = now, 1
        else:
            current = self._public(existing)
            current = {key: current[key] for key in FIELDS}
            created, revision = existing["created_ms"], existing["revision"] + 1
            now = max(now, existing["updated_ms"])
        current.update(patch)
        tags_json = json.dumps(current["tags"], ensure_ascii=False, separators=(",", ":"))
        search = " ".join((ident, current["notes"], *current["tags"])).casefold()
        connection.execute(
            "INSERT INTO journal_entries VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(trade_id) DO UPDATE SET revision=excluded.revision,"
            "updated_ms=excluded.updated_ms,"
            "notes=excluded.notes,tags_json=excluded.tags_json,favorite=excluded.favorite,"
            "pinned=excluded.pinned,"
            "status=excluded.status,search_text=excluded.search_text,deleted=excluded.deleted",
            (
                ident,
                revision,
                created,
                now,
                current["notes"],
                tags_json,
                int(current["favorite"]),
                int(current["pinned"]),
                current["status"],
                search,
                int(deleted),
            ),
        )
        result = self._public(self._existing(connection, ident))
        connection.execute(
            "INSERT INTO journal_history(trade_id,revision,changed_ms,action,payload) "
            "VALUES (?,?,?,?,?)",
            (ident, revision, now, action, json.dumps(result, ensure_ascii=False)),
        )
        connection.execute(
            "DELETE FROM journal_history WHERE trade_id=? AND revision NOT IN "
            "(SELECT revision FROM journal_history WHERE trade_id=? "
            "ORDER BY revision DESC LIMIT ?)",
            (ident, ident, MAX_REVISIONS),
        )
        connection.execute(
            "DELETE FROM journal_history WHERE id NOT IN "
            "(SELECT id FROM journal_history ORDER BY id DESC LIMIT ?)",
            (MAX_HISTORY,),
        )
        return result

    def save_entry(self, trade_id, patch, expected_revision=None):
        ident = _trade_id(trade_id)
        values = _patch(patch)
        expected = _revision(expected_revision, optional=True)
        now = self._now()
        with self._lock, self._connection(write=True) as connection:
            return self._write(connection, ident, values, expected, now)

    def delete_entry(self, trade_id, expected_revision):
        ident, expected = _trade_id(trade_id), _revision(expected_revision)
        with self._lock, self._connection(write=True) as connection:
            existing = self._existing(connection, ident)
            if existing is None or existing["deleted"]:
                raise ValueError("Заметка отсутствует или уже удалена")
            return self._write(
                connection, ident, {}, expected, self._now(), deleted=True, action="deleted"
            )

    def get_history(self, trade_id, limit=MAX_REVISIONS):
        ident = _trade_id(trade_id)
        if type(limit) is not int or not 1 <= limit <= MAX_REVISIONS:
            raise ValueError("Некорректный размер истории заметки")
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT revision,changed_ms,action,payload FROM journal_history "
                "WHERE trade_id=? ORDER BY revision DESC LIMIT ?",
                (ident, limit),
            ).fetchall()
        return [
            {
                "revision": row["revision"],
                "changed_ms": row["changed_ms"],
                "action": row["action"],
                "entry": json.loads(row["payload"]),
            }
            for row in rows
        ]

    def restore_entry(self, trade_id, revision, expected_revision):
        ident = _trade_id(trade_id)
        version, expected = _revision(revision), _revision(expected_revision)
        with self._lock, self._connection(write=True) as connection:
            row = connection.execute(
                "SELECT payload FROM journal_history WHERE trade_id=? AND revision=?",
                (ident, version),
            ).fetchone()
            if row is None:
                raise ValueError("Эта версия заметки больше недоступна")
            entry = json.loads(row["payload"])
            values = _patch({key: entry[key] for key in FIELDS})
            return self._write(connection, ident, values, expected, self._now(), action="restored")

    def bulk_update(self, trade_ids, patch, expected_revisions):
        if not isinstance(trade_ids, list) or not 1 <= len(trade_ids) <= 100:
            raise ValueError("Выберите от 1 до 100 заметок")
        identifiers = [_trade_id(value) for value in trade_ids]
        if len(set(identifiers)) != len(identifiers) or not isinstance(expected_revisions, dict):
            raise ValueError("Некорректный пакет заметок")
        if expected_revisions.keys() != set(identifiers):
            raise ValueError("Для каждой заметки нужна её текущая версия")
        values = _patch(patch)
        versions = {ident: _revision(expected_revisions[ident]) for ident in identifiers}
        with self._lock, self._connection(write=True) as connection:
            for ident in identifiers:
                self._check_revision(self._existing(connection, ident), versions[ident])
            now = self._now()
            return [
                self._write(connection, ident, values, versions[ident], now, action="batch_saved")
                for ident in identifiers
            ]

    def stats(self):
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT status,favorite,pinned,tags_json FROM journal_entries WHERE deleted=0"
            ).fetchall()
        tags = {}
        statuses = dict.fromkeys(STATUSES, 0)
        for row in rows:
            statuses[row["status"]] = statuses.get(row["status"], 0) + 1
            for tag in json.loads(row["tags_json"]):
                tags[tag] = tags.get(tag, 0) + 1
        return {
            "entries": len(rows),
            "favorites": sum(row["favorite"] for row in rows),
            "pinned": sum(row["pinned"] for row in rows),
            "statuses": statuses,
            "tags": [
                {"tag": tag, "count": count}
                for tag, count in sorted(tags.items(), key=lambda item: (-item[1], item[0]))[:50]
            ],
        }
