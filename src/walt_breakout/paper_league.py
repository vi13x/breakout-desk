"""Isolated forward Paper accounts sharing one observed market and cost model."""

from __future__ import annotations

import copy
import json
import re
import threading
import time
from collections import Counter, deque
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from .engine import Engine
from .models import ZERO, Account, Candle, Quote, dec, jsonable
from .replay import aggregate_5m
from .store import ProcessLock
from .strategy_catalog import STRATEGY_MODES

RUN_ID = re.compile(r"[0-9a-f]{32}\Z")
MAX_RUNS = 100
MAX_EVENTS = 400
MAX_TRADES = 500
MAX_CURVE = 720
MAX_REPORT_BYTES = 8_000_000
ACTIVE = {"starting", "warming", "running", "stopping"}


def now_ms():
    return time.time_ns() // 1_000_000


def _number(value, name, lower, upper):
    if isinstance(value, bool):
        raise ValueError(f"{name}: требуется число")
    try:
        number = dec(value)
    except (ValueError, TypeError):
        raise ValueError(f"{name}: требуется конечное число") from None
    if not dec(lower) <= number <= dec(upper):
        raise ValueError(f"{name}: допустимо от {lower} до {upper}")
    return number


def _read_json(path):
    if path.stat().st_size > MAX_REPORT_BYTES:
        raise ValueError("Файл Paper-лиги превышает допустимый размер")
    try:
        return json.loads(
            path.read_text(encoding="utf-8"),
            parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
        )
    except (UnicodeError, ValueError):
        raise ValueError("Хранилище Paper-лиги повреждено; оно не было сброшено") from None


def _write_json(path, value):
    payload = json.dumps(jsonable(value), ensure_ascii=False, allow_nan=False)
    if len(payload.encode("utf-8")) > MAX_REPORT_BYTES:
        raise ValueError("Отчёт Paper-лиги превышает допустимый размер")
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(payload, encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class _MemoryStore:
    """Engine's transactional interface, scoped to one disposable virtual account."""

    def __init__(self, initial):
        self.account = copy.deepcopy(initial)
        self.keys = set()
        self.order = deque()

    def load(self):
        return copy.deepcopy(self.account)

    def seen(self, key):
        return key in self.keys

    def commit(self, account, timestamp_ms, events=None, signal_key=None):
        if signal_key is not None:
            if signal_key in self.keys:
                raise ValueError("Повторный сигнал Paper-лиги")
            self.keys.add(signal_key)
            self.order.append(signal_key)
            if len(self.order) > 20_000:
                self.keys.discard(self.order.popleft())
        self.account = copy.deepcopy(account)


class LeagueService:
    """Explicit-start forward comparison; it never connects to an execution venue.

    All symbols use the SAME clearly modeled bid/ask around a fresh public mid.
    Fees, adverse carry, slippage, risk limits and venue minima are frozen at start.
    A stopped/crashed run is an immutable report, never silently resumed or closed.
    """

    def __init__(
        self,
        config_factory,
        market,
        directory,
        *,
        strategy_parameters=None,
        clock_ms=now_ms,
        autostart_worker=True,
    ):
        self.config_factory, self.market = config_factory, market
        self.strategy_parameters = strategy_parameters
        self.clock_ms, self.autostart_worker = clock_ms, autostart_worker
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tick_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None
        self._process_lock = None
        self._closed = False
        self._generation = 0
        self._engines, self._stats, self._histories = {}, {}, {}
        self._last_end, self._next_fetch = {}, {}
        self._report, self._index = None, []
        self._failure = ""
        self._last_checkpoint = 0
        try:
            self._load_archive()
        except (OSError, ValueError, TypeError, KeyError):
            self._failure = "Хранилище Paper-лиги недоступно или повреждено. Данные сохранены."

    def _load_archive(self):
        self._report = None
        path = self.directory / "index.json"
        if not path.exists():
            if any(self.directory.glob("[0-9a-f]*.json")):
                raise ValueError("Индекс Paper-лиги отсутствует")
            self._index = []
            return
        value = _read_json(path)
        if not isinstance(value, dict) or value.get("version") != 1:
            raise ValueError("Неизвестный формат Paper-лиги")
        entries = value.get("runs")
        if not isinstance(entries, list) or len(entries) > MAX_RUNS:
            raise ValueError("Некорректный индекс Paper-лиги")
        seen = set()
        for item in entries:
            if not isinstance(item, dict) or not RUN_ID.fullmatch(str(item.get("id", ""))):
                raise ValueError("Некорректный идентификатор Paper-лиги")
            if item["id"] in seen:
                raise ValueError("Повторный идентификатор Paper-лиги")
            seen.add(item["id"])
            self._validate_metadata(item)
        self._index = entries
        files = {path.stem for path in self.directory.glob("*.json") if RUN_ID.fullmatch(path.stem)}
        if files != seen:
            raise ValueError("Индекс и отчёты Paper-лиги не совпали; данные сохранены")
        if entries:
            self._report = self._load_report(entries[-1]["id"])
            if self._report["run"]["status"] in ACTIVE:
                self._report["run"]["status"] = "interrupted"
                for row in self._report["strategies"]:
                    if row["stats"].get("status") in ACTIVE:
                        row["stats"]["status"] = "interrupted"
                self._report["issues"] = [
                    *self._report.get("issues", []),
                    "Предыдущий процесс завершился. Позиции сохранены; автопродолжение отключено.",
                ]

    @staticmethod
    def _validate_metadata(item):
        if item.get("status") not in {*ACTIVE, "stopped", "failed", "interrupted"}:
            raise ValueError("Некорректное состояние Paper-лиги")
        for key in ("started_ms", "updated_ms"):
            if type(item.get(key)) is not int or item[key] < 0:
                raise ValueError("Некорректное время Paper-лиги")
        if not isinstance(item.get("modes"), list) or not 1 <= len(item["modes"]) <= 6:
            raise ValueError("Некорректные стратегии Paper-лиги")
        if any(mode not in STRATEGY_MODES for mode in item["modes"]):
            raise ValueError("Неизвестная стратегия Paper-лиги")
        symbols = item.get("symbols")
        if not isinstance(symbols, list) or not 1 <= len(symbols) <= 4:
            raise ValueError("Некорректные рынки Paper-лиги")
        if any(not isinstance(symbol, str) or len(symbol) > 64 for symbol in symbols):
            raise ValueError("Некорректное название рынка Paper-лиги")

    def _load_report(self, run_id):
        if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
            raise ValueError("Некорректный идентификатор Paper-лиги")
        report = _read_json(self.directory / f"{run_id}.json")
        if not isinstance(report, dict) or report.get("version") != 1:
            raise ValueError("Неизвестный формат отчёта Paper-лиги")
        run = report.get("run")
        if not isinstance(run, dict) or run.get("id") != run_id:
            raise ValueError("Идентификатор отчёта Paper-лиги не совпал")
        self._validate_metadata(run)
        issues = report.get("issues")
        if (
            not isinstance(issues, list)
            or len(issues) > 20
            or any(not isinstance(issue, str) for issue in issues)
        ):
            raise ValueError("Повреждены сообщения отчёта Paper-лиги")
        rows = report.get("strategies")
        if not isinstance(rows, list) or len(rows) != len(run["modes"]):
            raise ValueError("Повреждены результаты Paper-лиги")
        if [row.get("mode") for row in rows if isinstance(row, dict)] != run["modes"]:
            raise ValueError("Режимы отчёта Paper-лиги не совпали")
        for row in rows:
            if not isinstance(row.get("stats"), dict) or not isinstance(row.get("positions"), list):
                raise ValueError("Повреждён виртуальный счёт Paper-лиги")
            for key, maximum in (
                ("events", MAX_EVENTS),
                ("trades", MAX_TRADES),
                ("equity_curve", MAX_CURVE),
            ):
                if not isinstance(row.get(key), list) or len(row[key]) > maximum:
                    raise ValueError("Повреждена история Paper-лиги")
            for key in ("positions", "events", "trades", "equity_curve"):
                if any(not isinstance(item, dict) for item in row[key]):
                    raise ValueError("Повреждена запись Paper-лиги")
        return report

    def _spec(self, spec, cfg, market):
        if not isinstance(spec, dict) or set(spec) - {
            "symbols",
            "modes",
            "initial_balance",
            "interval",
            "spread_bps",
        }:
            raise ValueError("Некорректные параметры Paper-лиги")
        modes, symbols = spec.get("modes"), spec.get("symbols")
        if (
            not isinstance(modes, list)
            or not 1 <= len(modes) <= 6
            or any(not isinstance(mode, str) or mode not in STRATEGY_MODES for mode in modes)
            or len(set(modes)) != len(modes)
        ):
            raise ValueError("Выберите от одной до шести разных стратегий")
        supported = {
            row["symbol"]
            for row in market.get("catalog", [])
            if isinstance(row, dict) and row.get("available") is True
        }
        if (
            not isinstance(symbols, list)
            or not 1 <= len(symbols) <= 4
            or any(
                not isinstance(symbol, str) or symbol not in supported or symbol not in cfg.markets
                for symbol in symbols
            )
            or len(set(symbols)) != len(symbols)
        ):
            raise ValueError("Выберите от одного до четырёх рынков с подтверждённым источником")
        interval = spec.get("interval", "1m")
        if interval not in {"1m", "5m"}:
            raise ValueError("Интервал Paper-лиги — 1m или 5m")
        return {
            "modes": list(modes),
            "symbols": list(symbols),
            "initial_balance": _number(spec.get("initial_balance", "5"), "Баланс", ".5", 1000),
            "interval": interval,
            "spread_bps": _number(spec.get("spread_bps", "1"), "Модельный спред, bps", 0, 100),
        }

    def start(self, spec):
        with self._lock:
            if self._closed:
                raise ValueError("Paper-лига закрывается")
            if self._failure:
                raise ValueError(self._failure)
            if self._report and self._report["run"]["status"] in ACTIVE:
                raise ValueError("Сначала остановите текущую Paper-лигу")
            if self._thread is not None and self._thread.is_alive():
                raise ValueError("Дождитесь остановки предыдущего расчёта")
            cfg = self.config_factory()
            settings = self._spec(spec, cfg, self.market.snapshot())
            lock = ProcessLock(self.directory / "league.lock")
            try:
                self._load_archive()
                if len(self._index) >= MAX_RUNS:
                    raise ValueError(
                        "Сохранено 100 запусков. Используйте отдельное хранилище лиги."
                    )
                previous = (
                    self._report,
                    self._engines,
                    self._stats,
                    self._histories,
                    self._last_end,
                    self._next_fetch,
                    copy.deepcopy(self._index),
                )
                try:
                    self._create(cfg, settings)
                    self._persist()
                except BaseException:
                    (
                        self._report,
                        self._engines,
                        self._stats,
                        self._histories,
                        self._last_end,
                        self._next_fetch,
                        self._index,
                    ) = previous
                    raise
            except BaseException:
                lock.close()
                raise
            self._process_lock = lock
            self._stop_event.clear()
            self._generation += 1
            generation = self._generation
            if self.autostart_worker:
                self._thread = threading.Thread(
                    target=self._run, args=(generation,), name="forward-paper-league", daemon=True
                )
                try:
                    self._thread.start()
                except RuntimeError:
                    self._report["run"]["status"] = "failed"
                    self._issue("Не удалось запустить локальный расчёт Paper-лиги")
                    try:
                        self._persist()
                    finally:
                        self._process_lock.close()
                        self._process_lock = None
                    raise
            return self.snapshot()

    def _create(self, cfg, settings):
        ident, stamp = uuid4().hex, self.clock_ms()
        if (self.directory / f"{ident}.json").exists():
            raise ValueError("Идентификатор Paper-лиги уже занят; прежний отчёт сохранён")
        balance = settings["initial_balance"]
        self._engines, self._stats, self._histories = {}, {}, {}
        self._last_end, self._next_fetch = {}, {}
        self._report = {
            "version": 1,
            "run": {
                "id": ident,
                "status": "starting",
                "started_ms": stamp,
                "updated_ms": stamp,
                **jsonable(settings),
                "source": "Hyperliquid public / modeled spread",
                "cost_model": {
                    "spread_bps": str(settings["spread_bps"]),
                    "quote": "Modeled bid/ask around a fresh observed public mid for ALL symbols",
                    "funding": "Fixed adverse hourly carry for both directions, not actual funding",
                    "equity": "Mid marks; future exit costs excluded from open unrealized PnL",
                    "fee_rate": str(cfg.risk.fee_rate),
                    "capital_limit": str(min(balance, cfg.risk.capital_limit)),
                    "slippage_bps": str(cfg.risk.slippage_bps),
                    "funding_hourly": str(cfg.risk.funding_hourly),
                },
            },
            "strategies": [],
            "issues": [],
        }
        for mode in settings["modes"]:
            config = replace(cfg, strategy=replace(cfg.strategy, mode=mode))
            if self.strategy_parameters is not None:
                config = self.strategy_parameters(config)
            if (
                config.risk != cfg.risk
                or config.strategy.mode != mode
                or config.markets != cfg.markets
            ):
                raise ValueError("Настройки стратегии не должны изменять риск или рынки лиги")
            history_size = max(
                config.feed.history_bars,
                config.strategy.lookback + 2,
                config.strategy.atr_period + 3,
                config.strategy.ema_slow + 2,
                config.advanced.rsi_period + 1,
            )
            unique = self.directory / ident / mode
            config = replace(
                config,
                profile="forward-paper-league",
                initial_balance=balance,
                risk=replace(config.risk, capital_limit=min(balance, config.risk.capital_limit)),
                feed=replace(
                    config.feed,
                    history_bars=history_size,
                    recovery_max_bars=max(config.feed.recovery_max_bars, history_size),
                ),
                external=replace(config.external, block_new_entries=False, known_open_symbols=()),
                symbols=tuple(settings["symbols"]),
                markets={symbol: config.markets[symbol] for symbol in settings["symbols"]},
                telegram_enabled=False,
                state_path=unique / "memory-only.sqlite3",
                log_dir=unique / "unused-logs",
                kill_file=unique / "STOP",
                ledger_identity=None,
            )
            account = Account(balance, balance, balance)
            self._engines[mode] = Engine(
                config, _MemoryStore(account), lambda event, mode=mode: self._capture(mode, event)
            )
            self._stats[mode] = {
                "closed": 0,
                "wins": 0,
                "net": ZERO,
                "fees": ZERO,
                "funding": ZERO,
                "peak": balance,
                "max_drawdown": ZERO,
                "skips": Counter(),
                "open_signals": {},
            }
            self._report["strategies"].append(
                {
                    "mode": mode,
                    "positions": [],
                    "trades": [],
                    "events": [],
                    "equity_curve": [{"timestamp_ms": stamp, "equity": str(balance)}],
                    "skip_reasons": {},
                    "stats": {},
                    "config": jsonable(
                        {
                            "strategy": config.strategy,
                            "risk": config.risk,
                            "advanced": config.advanced,
                            "markets": config.markets,
                        }
                    ),
                }
            )
        self._update_report(stamp)

    def _capture(self, mode, event):
        kind = event.get("type")
        if kind not in {"signal", "entry_skipped", "paper_open", "paper_close", "risk_halt"}:
            return
        row = next(row for row in self._report["strategies"] if row["mode"] == mode)
        safe = {
            key: jsonable(event[key])
            for key in (
                "type",
                "symbol",
                "side",
                "quantity",
                "entry",
                "exit",
                "stop",
                "target",
                "risk",
                "signal",
                "reason",
                "entry_fee",
                "exit_fee",
                "funding",
                "gross_pnl",
                "net_pnl",
                "opened_ms",
                "closed_ms",
                "setup_blockers",
                "source_ready",
                "filters_enabled",
            )
            if key in event
        }
        safe["timestamp_ms"] = self._tick_at
        if kind == "signal" and hasattr(event.get("signal"), "key"):
            safe["signal_key"] = event["signal"].key
        row["events"].append(safe)
        del row["events"][:-MAX_EVENTS]
        stats = self._stats[mode]
        if kind == "entry_skipped":
            stats["skips"][str(event.get("reason", "unknown"))] += 1
        if kind == "paper_open":
            stats["fees"] += dec(event.get("entry_fee", 0))
            stats["open_signals"][event["symbol"]] = copy.deepcopy(safe)
        if kind == "paper_close":
            stats["closed"] += 1
            stats["wins"] += dec(event["net_pnl"]) > 0
            stats["net"] += dec(event["net_pnl"])
            stats["fees"] += dec(event.get("exit_fee", 0))
            stats["funding"] += dec(event.get("funding", 0))
            opened = stats["open_signals"].pop(event["symbol"], {})
            trade = {
                **safe,
                "id": f"{self._report['run']['id']}:{mode}:{stats['closed']}",
                "mode": mode,
                "signal_key": opened.get("signal"),
                "stop": opened.get("stop"),
                "target": opened.get("target"),
                "risk": opened.get("risk"),
            }
            row["trades"].append(trade)
            del row["trades"][:-MAX_TRADES]

    def _update_report(self, stamp):
        balance = dec(self._report["run"]["initial_balance"])
        for row in self._report["strategies"]:
            mode = row["mode"]
            engine, stats = self._engines[mode], self._stats[mode]
            account = engine.account
            equity = account.equity()
            stats["peak"] = max(stats["peak"], equity)
            drawdown = (stats["peak"] - equity) / stats["peak"] * 100
            stats["max_drawdown"] = max(stats["max_drawdown"], drawdown)
            row["positions"] = [
                {
                    "symbol": symbol,
                    **jsonable(position),
                    "mark": str(account.marks.get(symbol, position.entry)),
                    "unrealized_pnl": str(position.pnl(account.marks.get(symbol, position.entry))),
                }
                for symbol, position in account.positions.items()
            ]
            row["skip_reasons"] = dict(stats["skips"])
            row["stats"] = jsonable(
                {
                    "mode": mode,
                    "equity": equity,
                    "cash": account.cash,
                    "return_pct": (equity / balance - 1) * 100,
                    "net_pnl": stats["net"],
                    "unrealized_pnl": equity - account.cash,
                    "fees": stats["fees"],
                    "funding": stats["funding"]
                    + sum((p.funding for p in account.positions.values()), ZERO),
                    "max_drawdown_pct": stats["max_drawdown"],
                    "trades": stats["closed"],
                    "wins": stats["wins"],
                    "open_positions": len(account.positions),
                    "skipped": sum(stats["skips"].values()),
                    "status": account.halted or account.day_halted or self._report["run"]["status"],
                }
            )
            curve = row["equity_curve"]
            if not curve or stamp - curve[-1]["timestamp_ms"] >= 60_000:
                curve.append({"timestamp_ms": stamp, "equity": str(equity)})
                del curve[:-MAX_CURVE]
            elif curve[-1]["timestamp_ms"] == stamp:
                curve[-1]["equity"] = str(equity)
        self._report["run"]["updated_ms"] = stamp

    def _persist(self):
        report = self._report
        target = self.directory / f"{report['run']['id']}.json"
        existed = target.exists()
        _write_json(target, report)
        entry = {
            key: report["run"][key]
            for key in ("id", "status", "started_ms", "updated_ms", "symbols", "modes")
        }
        entries = [item for item in self._index if item["id"] != entry["id"]] + [entry]
        index_path = self.directory / "index.json"
        try:
            _write_json(index_path, {"version": 1, "runs": entries})
        except (OSError, ValueError):
            new_empty_start = (
                not existed
                and report["run"]["status"] == "starting"
                and all(
                    not row["positions"] and not row["trades"] and not row["events"]
                    for row in report["strategies"]
                )
            )
            if new_empty_start:
                try:
                    published = _read_json(index_path) if index_path.exists() else {"runs": []}
                    if not any(item.get("id") == entry["id"] for item in published["runs"]):
                        # This UUID did not exist before this write and no published index
                        # references it. Roll back only our uncommitted, empty startup report.
                        target.unlink(missing_ok=True)
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    self._failure = (
                        "Не удалось отменить незавершённый запуск Paper-лиги. "
                        "Нужна проверка индекса; прежние отчёты сохранены."
                    )
            raise
        self._index = entries
        self._last_checkpoint = self._tick_at if hasattr(self, "_tick_at") else self.clock_ms()

    def _fresh_quote(self, market, symbol, stamp):
        if market.get("connection_status") != "live" or market.get("stale") is not False:
            return None
        if not any(
            isinstance(row, dict) and row.get("symbol") == symbol and row.get("available") is True
            for row in market.get("catalog", [])
        ):
            return None
        ticker = market.get("tickers", {}).get(symbol)
        if not isinstance(ticker, dict):
            return None
        updated = ticker.get("updated_ms")
        max_age = min(engine.config.feed.max_quote_age_ms for engine in self._engines.values())
        if type(updated) is not int or not 0 <= stamp - updated <= max_age:
            return None
        try:
            mid = dec(ticker.get("price"))
            half = dec(self._report["run"]["spread_bps"]) / 20_000
            if mid <= 0:
                return None
            return Quote(symbol, updated, mid * (1 - half), mid * (1 + half))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _candles(symbol, raw, cutoff):
        if not isinstance(raw, list) or len(raw) > 1000:
            raise ValueError("Некорректная история Paper-лиги")
        records = {}
        for row in raw:
            if not isinstance(row, dict) or type(row.get("time")) is not int:
                raise ValueError("Некорректное время свечи Paper-лиги")
            start = row["time"] * 1000
            candle = Candle(
                symbol,
                "1m",
                start,
                start + 60_000,
                *(dec(row[key]) for key in ("open", "high", "low", "close", "volume")),
            )
            if candle.end_ms > cutoff:
                continue
            if start in records and records[start] != candle:
                raise ValueError("Противоречащие свечи Paper-лиги")
            records[start] = candle
        candles = [records[key] for key in sorted(records)]
        if any(
            left.end_ms != right.start_ms for left, right in zip(candles, candles[1:], strict=False)
        ):
            raise ValueError("Пропуск в истории Paper-лиги")
        if not candles:
            raise ValueError("Нет закрытых свечей Paper-лиги")
        return candles

    def _warmup_size(self):
        needed = max(
            max(
                engine.config.strategy.lookback + 2,
                engine.config.strategy.atr_period + 3,
                engine.config.strategy.ema_slow + 2,
                engine.config.advanced.rsi_period + 1,
            )
            for engine in self._engines.values()
        )
        return min(1000, max(180, (needed + 5) * 5))

    def _history(self, symbol, stamp):
        grace = max(engine.config.feed.candle_grace_ms for engine in self._engines.values())
        target = (stamp - grace) // 60_000 * 60_000
        previous = self._last_end.get(symbol)
        if previous is not None and previous >= target:
            return None
        if stamp < self._next_fetch.get(symbol, 0):
            return None
        self._next_fetch[symbol] = stamp + 5000
        raw = self.market.history(symbol, "1m", self._warmup_size(), select=False)
        return self._candles(symbol, raw, stamp - grace)

    def _apply_history(self, symbol, rows, quote, all_quotes_fresh, stamp, quotes):
        previous = self._last_end.get(symbol)
        warming = previous is None
        new = rows if warming else [bar for bar in rows if bar.end_ms > previous]
        if not new:
            return
        gap = not warming and new[0].start_ms != previous
        if gap:
            for engine in self._engines.values():
                engine.recovery_gap(stamp)
            self._issue(f"{symbol}: необратимый пропуск истории; новые входы остановлены")
            warming = True
        history = (self._histories.get(symbol, []) + new)[-1000:]
        if warming:
            history = rows
        five = {bar.end_ms: bar for bar in aggregate_5m(history)}
        run = self._report["run"]
        for candle in new:
            eligible = (
                not warming
                and candle.end_ms > run["started_ms"]
                and 0
                <= stamp - candle.end_ms
                <= min(engine.config.feed.max_signal_age_ms for engine in self._engines.values())
            )
            bars = ([five[candle.end_ms]] if candle.end_ms in five else []) + [candle]
            for engine in self._engines.values():
                engine.ready = all_quotes_fresh
                if quote is not None:
                    engine.quotes[symbol] = quote
                for bar in bars:
                    evaluate = eligible and bar.interval == run["interval"]
                    signal = engine.on_candle(bar, stamp, historical=not evaluate, defer_entry=True)
                    if signal is not None:
                        for current in quotes.values():
                            if current is not None:
                                engine.account.marks[current.symbol] = current.mid
                        engine.on_signal(
                            signal,
                            stamp,
                            blocked_reason=(
                                "feed_not_ready"
                                if not all_quotes_fresh
                                else "fresh_quote_after_signal_required"
                                if quote is None or quote.timestamp_ms < signal.end_ms
                                else ""
                            ),
                        )
        self._histories[symbol] = history
        self._last_end[symbol] = new[-1].end_ms

    def _issue(self, message):
        issues = self._report["issues"]
        if message not in issues:
            issues.append(message)
            del issues[:-20]

    def tick(self):
        if not self._tick_lock.acquire(blocking=False):
            return self.snapshot()
        try:
            with self._lock:
                if not self._report or self._report["run"]["status"] not in ACTIVE - {"stopping"}:
                    return self.snapshot()
                generation = self._generation
                stamp = self.clock_ms()
                if stamp < self._report["run"]["updated_ms"]:
                    self._issue("Часы переведены назад; цикл пропущен")
                    return self.snapshot()
                self._tick_at = stamp
                symbols = list(self._report["run"]["symbols"])
            market = self.market.snapshot()
            fetched = {}
            if market.get("connection_status") == "live" and market.get("stale") is False:
                for symbol in symbols:
                    if self._stop_event.is_set():
                        break
                    try:
                        fetched[symbol] = self._history(symbol, stamp)
                    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                        fetched[symbol] = "error"
            with self._lock:
                if generation != self._generation or self._stop_event.is_set():
                    return self.snapshot()
                actual_stamp = self.clock_ms()
                if actual_stamp < self._report["run"]["updated_ms"]:
                    self._issue("Часы переведены назад во время загрузки; цикл пропущен")
                    return self.snapshot()
                stamp = actual_stamp
                self._tick_at = stamp
                market = self.market.snapshot()
                quotes = {symbol: self._fresh_quote(market, symbol, stamp) for symbol in symbols}
                all_fresh = all(quotes.values())
                grace = max(engine.config.feed.candle_grace_ms for engine in self._engines.values())
                target = (stamp - grace) // 60_000 * 60_000
                histories_current = all(
                    (
                        fetched[symbol][-1].end_ms
                        if isinstance(fetched.get(symbol), list)
                        else self._last_end.get(symbol, 0)
                    )
                    >= target
                    for symbol in symbols
                )
                for symbol in symbols:
                    rows = fetched.get(symbol)
                    if rows == "error":
                        self._issue(
                            f"{symbol}: история временно недоступна; прошлые входы не повторяются"
                        )
                        continue
                    if rows is not None:
                        self._apply_history(
                            symbol,
                            rows,
                            quotes[symbol],
                            all_fresh and histories_current,
                            stamp,
                            quotes,
                        )
                # Closed-bar recovery is applied BEFORE the current quote, preserving SL-first
                # behavior if a prior full bar touched both levels while the client was delayed.
                for engine in self._engines.values():
                    engine.ready = all_fresh and histories_current
                    for quote in quotes.values():
                        if quote is not None:
                            if self._last_end.get(quote.symbol, 0) >= target:
                                engine.on_quote(quote, stamp)
                            else:
                                engine.account.marks[quote.symbol] = quote.mid
                    engine.heartbeat(stamp)
                warmed = all(symbol in self._last_end for symbol in symbols)
                self._report["run"]["status"] = "running" if warmed else "warming"
                current_history = all(self._last_end.get(symbol, 0) >= target for symbol in symbols)
                self._report["run"]["data_status"] = (
                    "waiting_quotes"
                    if not all_fresh
                    else "waiting_history"
                    if not current_history
                    else "fresh"
                )
                self._update_report(stamp)
                if stamp - self._last_checkpoint >= 5000:
                    self._persist()
                return self.snapshot()
        finally:
            self._tick_lock.release()

    def _run(self, generation):
        try:
            deadline = time.monotonic()
            while not self._stop_event.is_set():
                self.tick()
                deadline += 1
                current = time.monotonic()
                if deadline < current:
                    deadline = current + 1
                self._stop_event.wait(max(0, deadline - current))
        except Exception:
            with self._lock:
                if self._report:
                    self._report["run"]["status"] = "failed"
                    self._issue(
                        "Расчёт остановлен из-за локальной ошибки. Виртуальные позиции сохранены."
                    )
        finally:
            self._finish(generation)

    def _finish(self, generation):
        with self._lock:
            if generation != self._generation:
                return
            if self._report and self._report["run"]["status"] in ACTIVE:
                self._report["run"]["status"] = "stopped"
            try:
                if self._report:
                    self._update_report(max(self.clock_ms(), self._report["run"]["updated_ms"]))
                    self._persist()
            except (OSError, ValueError):
                self._failure = (
                    "Не удалось сохранить последнюю точку Paper-лиги. Автопродолжение запрещено."
                )
            finally:
                if self._process_lock is not None:
                    self._process_lock.close()
                    self._process_lock = None

    def stop(self):
        with self._lock:
            self._stop_event.set()
            if self._report and self._report["run"]["status"] in ACTIVE:
                self._report["run"]["status"] = "stopping"
                if self._thread is None or not self._thread.is_alive():
                    self._finish(self._generation)
            return self.snapshot()

    def snapshot(self):
        with self._lock:
            if self._report is None:
                return {
                    "status": "failed" if self._failure else "stopped",
                    "run_id": None,
                    "rows": [],
                    "symbols": [],
                    "modes": [],
                    "issues": [self._failure] if self._failure else [],
                    "runs": copy.deepcopy(self._index),
                    "message": self._failure or "Paper-лига не запущена",
                }
            run = self._report["run"]
            return copy.deepcopy(
                {
                    **{key: value for key, value in run.items() if key != "id"},
                    "run_id": run["id"],
                    "rows": [row["stats"] for row in self._report["strategies"]],
                    "issues": [
                        *self._report.get("issues", []),
                        *([self._failure] if self._failure else []),
                    ],
                    "runs": self._index,
                    "message": "Виртуальные счета с модельными издержками. Реальных заявок нет.",
                }
            )

    def detail(self, run_id=None):
        with self._lock:
            if run_id is None:
                if self._report is None:
                    return {
                        "run": None,
                        "strategies": [],
                        "issues": [self._failure] if self._failure else [],
                        "runs": copy.deepcopy(self._index),
                    }
                report = copy.deepcopy(self._report)
            elif self._report is not None and run_id == self._report["run"]["id"]:
                report = copy.deepcopy(self._report)
            else:
                if not any(item["id"] == run_id for item in self._index):
                    raise ValueError("Сохранённый запуск Paper-лиги не найден")
                report = self._load_report(run_id)
                if report["run"]["status"] in ACTIVE:
                    report["run"]["status"] = "interrupted"
                    for row in report["strategies"]:
                        if row["stats"].get("status") in ACTIVE:
                            row["stats"]["status"] = "interrupted"
            report["runs"] = copy.deepcopy(self._index)
            return report

    def shutdown(self):
        with self._lock:
            self._closed = True
        self.stop()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)
