from __future__ import annotations

import csv
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from .config import Config
from .engine import Engine
from .models import ZERO, Account, Candle, Quote, dec
from .store import Store


def load_csv(path: Path, symbols: tuple[str, ...]) -> list[Candle]:
    rows = []
    previous: dict[str, int] = {}
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            symbol = row["symbol"]
            if symbol not in symbols:
                raise ValueError("CSV symbol outside configured universe")
            start = int(row["start_ms"])
            if symbol in previous and start != previous[symbol] + 60_000:
                raise ValueError("CSV must contain contiguous ascending 1m rows per symbol")
            previous[symbol] = start
            rows.append(
                Candle(
                    symbol,
                    "1m",
                    start,
                    start + 60_000,
                    *(dec(row[k]) for k in ("open", "high", "low", "close", "volume")),
                )
            )
    if not rows:
        raise ValueError("Empty CSV")
    return sorted(rows, key=lambda c: (c.end_ms, c.symbol))


def aggregate_5m(rows: list[Candle]) -> list[Candle]:
    groups: dict[tuple[str, int], list[Candle]] = {}
    for c in rows:
        groups.setdefault((c.symbol, c.start_ms // 300_000 * 300_000), []).append(c)
    output = []
    for (symbol, start), group in groups.items():
        if len(group) != 5 or [c.start_ms for c in group] != [start + n * 60_000 for n in range(5)]:
            continue  # Never synthesize a partial 5m candle.
        output.append(
            Candle(
                symbol,
                "5m",
                start,
                start + 300_000,
                group[0].open,
                max(c.high for c in group),
                min(c.low for c in group),
                group[-1].close,
                sum((c.volume for c in group), ZERO),
            )
        )
    return output


def replay(cfg: Config, csv_path: Path, state_path: Path) -> dict:
    if state_path.exists():
        raise ValueError("Replay output already exists. Choose a new ledger path.")
    cfg = replace(cfg, state_path=state_path, telegram_enabled=False)
    rows = load_csv(csv_path, cfg.symbols)
    bars = sorted(
        rows + aggregate_5m(rows), key=lambda c: (c.end_ms, -(c.end_ms - c.start_ms), c.symbol)
    )
    initial = Account(cfg.initial_balance, cfg.initial_balance, cfg.initial_balance)
    store = Store(state_path, cfg.state_identity, initial)
    events: list[dict] = []
    try:
        engine = Engine(cfg, store, events.append)
        engine.ready = True
        one_minute = {(c.symbol, c.end_ms): c for c in rows}
        active_end = -1
        for c in bars:
            at = c.end_ms + cfg.feed.candle_grace_ms
            if c.end_ms != active_end:
                # Use the just-closed market mid as a synthetic quote AFTER close.
                # Whole-bar OHLC protection happens first for existing positions.
                for symbol in cfg.symbols:
                    one = one_minute.get((symbol, c.end_ms))
                    if one is None:
                        continue
                    working = engine.account
                    result = engine.broker.on_bar(working, one)
                    if result:
                        engine.commit(working, at, [result])
                    half_spread = one.close * Decimal("0.00005")
                    engine.on_quote(
                        Quote(symbol, at, one.close - half_spread, one.close + half_spread), at
                    )
                active_end = c.end_ms
            engine.on_candle(c, at)
            engine.heartbeat(at)
        # Explicit, costed end-of-replay liquidation; do not hide open unrealized PnL.
        at = bars[-1].end_ms + cfg.feed.candle_grace_ms
        for symbol in list(engine.account.positions):
            event = engine.broker.close_position(
                engine.account, symbol, engine.quotes[symbol], at, "replay_end"
            )
            engine.commit(engine.account, at, [event])
        closes = [e for e in events if e["type"] == "paper_close"]
        return {
            "mode": "paper_replay",
            "synthetic_data": csv_path.name.startswith("demo"),
            "cash": engine.account.cash,
            "net_pnl": engine.account.cash - cfg.initial_balance,
            "opens": sum(e["type"] == "paper_open" for e in events),
            "closes": len(closes),
            "skipped_entries": sum(e["type"] == "entry_skipped" for e in events),
            "ledger": str(state_path),
        }
    finally:
        store.close()


def make_demo(path: Path) -> None:
    """Deterministic test data, NOT historical prices and NOT evidence of profitability."""
    path.parent.mkdir(parents=True, exist_ok=True)
    start = 1_767_225_600_000  # 2026-01-01 UTC, minute and 5-minute aligned.
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["symbol", "start_ms", "open", "high", "low", "close", "volume"])
        last = Decimal("100")
        for n in range(250):
            step = Decimal("0.01")
            if n in (200, 201):
                step = Decimal("1.60")
            elif 202 <= n <= 210:
                step = Decimal("0.40")
            close = last + step
            writer.writerow(
                [
                    "SOL",
                    start + n * 60_000,
                    last,
                    close + Decimal("0.40"),
                    last - Decimal("0.40"),
                    close,
                    "40" if n in (200, 201) else "10",
                ]
            )
            last = close
