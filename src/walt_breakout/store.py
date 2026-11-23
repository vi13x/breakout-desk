from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from .models import Account, jsonable


class ProcessLock:
    """OS advisory lock: a crash releases the lock without deleting user data."""

    def __init__(self, path: Path):
        self.path = Path(path).resolve()
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = path.open("a+b")
        try:
            if os.fstat(self.handle.fileno()).st_size == 0:
                self.handle.write(b"0")
                self.handle.flush()
            self.handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.handle.close()
            raise RuntimeError("Another bot already owns this ledger") from exc

    def close(self) -> None:
        if self.handle.closed:
            return
        self.handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        self.handle.close()


class Store:
    def __init__(self, path: Path, identity: str, initial: Account):
        self.path = path
        self.lock = ProcessLock(Path(str(path) + ".lock"))
        try:
            self.connection = sqlite3.connect(path)
            self.connection.execute("PRAGMA journal_mode=WAL")
            self.connection.execute("PRAGMA synchronous=FULL")
            self.connection.executescript("""
                CREATE TABLE IF NOT EXISTS state (
                    id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL,
                    identity TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, timestamp_ms INTEGER NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS signals (key TEXT PRIMARY KEY);
            """)
            row = self.connection.execute(
                "SELECT version, identity FROM state WHERE id=1"
            ).fetchone()
            if row is None:
                with self.connection:
                    self.connection.execute(
                        "INSERT INTO state VALUES (1,1,?,?)",
                        (identity, json.dumps(jsonable(initial))),
                    )
            elif row != (1, identity):
                raise ValueError(
                    "Ledger schema/config mismatch. Use a new state_path; keep old ledger."
                )
            self.load()  # Corrupt state must fail closed, never reset silently.
        except BaseException:
            if hasattr(self, "connection"):
                self.connection.close()
            self.lock.close()
            raise

    def load(self) -> Account:
        row = self.connection.execute("SELECT payload FROM state WHERE id=1").fetchone()
        return Account.from_dict(json.loads(row[0]))

    def seen(self, signal_key: str) -> bool:
        return (
            self.connection.execute("SELECT 1 FROM signals WHERE key=?", (signal_key,)).fetchone()
            is not None
        )

    def commit(
        self,
        account: Account,
        now_ms: int,
        events: list[dict] | None = None,
        signal_key: str | None = None,
    ) -> None:
        with self.connection:
            if signal_key is not None:
                self.connection.execute("INSERT INTO signals VALUES (?)", (signal_key,))
            self.connection.execute(
                "UPDATE state SET payload=? WHERE id=1", (json.dumps(jsonable(account)),)
            )
            self.connection.executemany(
                "INSERT INTO events(timestamp_ms,payload) VALUES (?,?)",
                [(now_ms, json.dumps(jsonable(e))) for e in events or []],
            )

    def close(self) -> None:
        self.connection.close()
        self.lock.close()


def read_status(path: Path) -> dict:
    if not path.is_file():
        raise FileNotFoundError(f"Ledger not found: {path}")
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        row = conn.execute("SELECT payload FROM state WHERE id=1").fetchone()
        account = Account.from_dict(json.loads(row[0]))
        count = conn.execute("SELECT count(*) FROM events").fetchone()[0]
    return {
        "mode": "paper",
        "cash": account.cash,
        "equity": account.equity(),
        "reserved_margin": account.reserved_margin,
        "day_entries": account.day_entries,
        "loss_streak": account.loss_streak,
        "permanent_halt": account.halted,
        "daily_halt": account.day_halted,
        "positions": account.positions,
        "events": count,
    }


def read_events(path: Path) -> list[tuple[int, dict]]:
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        return [
            (stamp, json.loads(payload))
            for stamp, payload in conn.execute(
                "SELECT timestamp_ms,payload FROM events ORDER BY id"
            )
        ]
