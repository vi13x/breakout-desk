"""Local closed-candle strategy studies with isolated accounts and bounded jobs."""

from __future__ import annotations

import copy
import csv
import io
import json
import random
import re
import threading
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from .adapters.paper import PaperBroker
from .analysis import ClosedBarAnalysis
from .models import ZERO, Account, Candle, Quote, dec, jsonable
from .replay import aggregate_5m
from .risk import roll_day, size_position, update_limits
from .simulation import (
    SimulationCancelled,
    bounded_integer,
    bounded_number,
    equity_statistics,
    finite_json,
    monte_carlo,
    summarize_trades,
)
from .strategy import BreakoutStrategy
from .strategy_catalog import STRATEGY_MODES

MODES = STRATEGY_MODES
DEFAULT_COMPARE_MODES = STRATEGY_MODES[:4]
MAX_BARS = 20_000
MAX_REPORTS = 20
SAFE_SYMBOL = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def validate_candles(symbol, rows):
    if not isinstance(symbol, str) or not SAFE_SYMBOL.fullmatch(symbol):
        raise ValueError("Укажите корректный символ рынка")
    if not isinstance(rows, list | tuple) or not 1 <= len(rows) <= MAX_BARS:
        raise ValueError(f"Нужны 1–{MAX_BARS} минутных свечей")
    output = []
    previous = None
    for row in rows:
        if isinstance(row, Candle):
            candle = row
        elif isinstance(row, dict):
            raw_symbol = row.get("symbol", symbol)
            if raw_symbol != symbol:
                raise ValueError("Набор содержит другой инструмент")
            stamp = row.get("start_ms")
            if stamp is None:
                stamp = row.get("time")
                if isinstance(stamp, bool) or not isinstance(stamp, int | float | str):
                    raise ValueError("Время свечи должно быть UTC timestamp")
                seconds = dec(stamp)
                if seconds != seconds.to_integral_value():
                    raise ValueError("Время свечи должно быть целым числом секунд")
                stamp = int(seconds) * 1000
            elif isinstance(stamp, bool) or dec(stamp) != dec(stamp).to_integral_value():
                raise ValueError("start_ms должен быть целым числом миллисекунд")
            try:
                start = int(stamp)
                candle = Candle(
                    symbol,
                    "1m",
                    start,
                    start + 60_000,
                    *(dec(row[key]) for key in ("open", "high", "low", "close", "volume")),
                )
            except (KeyError, TypeError, OverflowError):
                raise ValueError("В свече нужны время, open/high/low/close/volume") from None
        else:
            raise ValueError("Свеча должна быть объектом OHLCV")
        if candle.symbol != symbol or candle.interval != "1m":
            raise ValueError("Лаборатория принимает один инструмент и минутные свечи")
        if previous is not None and candle.start_ms != previous + 60_000:
            raise ValueError(
                "Нужны последовательные свечи без пропусков, перестановок и дубликатов"
            )
        previous = candle.start_ms
        output.append(candle)
    return output


def read_csv(text, symbol):
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 4_000_000:
        raise ValueError("Вставьте CSV не больше 4 МБ")
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not reader.fieldnames or not {"open", "high", "low", "close", "volume"} <= set(
        reader.fieldnames
    ):
        raise ValueError("CSV: нужны open,high,low,close,volume и start_ms либо time")
    if not {"start_ms", "time"} & set(reader.fieldnames):
        raise ValueError("CSV: нет столбца start_ms или time")
    rows = []
    for row in reader:
        if len(rows) >= MAX_BARS:
            raise ValueError(f"CSV содержит больше {MAX_BARS} строк")
        rows.append(row)
    return validate_candles(symbol, rows)


def demo_candles(symbol="SOL", count=1000, seed=42):
    count = bounded_integer(count, "Число демонстрационных свечей", 60, MAX_BARS)
    seed = bounded_integer(seed, "Seed", 0, 2**32 - 1)
    if not isinstance(symbol, str) or not SAFE_SYMBOL.fullmatch(symbol):
        raise ValueError("Укажите корректный инструмент")
    randomizer = random.Random(seed)
    start = 1_767_225_600_000
    price = dec(100)
    rows = []
    for index in range(count):
        segment = index // 120 % 4
        drift = dec(".055") if segment == 0 else dec("-.055") if segment == 1 else ZERO
        noise = dec(randomizer.randint(-30, 30)) / 1000
        step = drift + noise
        volume = dec(randomizer.randint(8, 15))
        if index % 120 in (100, 101):
            step += dec(".65") if segment % 2 == 0 else dec("-.65")
            volume *= 4
        close = max(dec(1), price + step)
        wick = dec(randomizer.randint(10, 25)) / 100
        rows.append(
            Candle(
                symbol,
                "1m",
                start + index * 60_000,
                start + (index + 1) * 60_000,
                price,
                max(price, close) + wick,
                max(dec(".01"), min(price, close) - wick),
                close,
                volume,
            )
        )
        price = close
    return rows


def _costs(config, costs):
    costs = {} if costs is None else costs
    if not isinstance(costs, dict) or costs.keys() - {
        "fee_rate",
        "slippage_bps",
        "funding_hourly",
        "spread_bps",
    }:
        raise ValueError("Неизвестный параметр издержек")
    return {
        "fee_rate": bounded_number(
            costs.get("fee_rate", config.risk.fee_rate), "Комиссия", 0, ".01"
        ),
        "slippage_bps": bounded_number(
            costs.get("slippage_bps", config.risk.slippage_bps), "Проскальзывание", 0, 1000
        ),
        "funding_hourly": bounded_number(
            costs.get("funding_hourly", config.risk.funding_hourly), "Funding", 0, ".01"
        ),
        "spread_bps": bounded_number(costs.get("spread_bps", 1), "Модельный спред", 0, 200),
    }


def _study_config(config, symbol, mode, balance, costs, parameters):
    if symbol not in config.markets:
        raise ValueError("Для инструмента нет проверенных ограничений paper-размера")
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError("Неизвестная стратегия исследования")
    parameters = {} if parameters is None else parameters
    if not isinstance(parameters, dict) or parameters.keys() - {
        "lookback",
        "volume_multiplier",
        "reward_risk",
    }:
        raise ValueError("Неизвестный параметр стратегии")
    settings = {}
    if "lookback" in parameters:
        settings["lookback"] = bounded_integer(parameters["lookback"], "Lookback", 5, 80)
    for key, lower, upper in (("volume_multiplier", ".5", 5), ("reward_risk", "1", 8)):
        if key in parameters:
            settings[key] = bounded_number(parameters[key], key, lower, upper)
    # A unique unused path prevents a real STOP/ENTRY_PAUSE file from influencing research.
    # No directory, live state, Store, logger, key or connection is opened here.
    isolated = Path("research-memory") / uuid4().hex
    return replace(
        config,
        profile="research",
        initial_balance=balance,
        state_path=isolated / "unused.sqlite3",
        kill_file=isolated / "STOP",
        log_dir=isolated / "unused-logs",
        ledger_identity=None,
        telegram_enabled=False,
        symbols=(symbol,),
        markets={symbol: config.markets[symbol]},
        provider_symbols={},
        external=replace(config.external, block_new_entries=False, known_open_symbols=()),
        strategy=replace(config.strategy, mode=mode, **settings),
        risk=replace(
            config.risk,
            capital_limit=balance,
            fee_rate=costs["fee_rate"],
            slippage_bps=costs["slippage_bps"],
            funding_hourly=costs["funding_hourly"],
        ),
    )


def run_backtest(
    config,
    rows,
    *,
    mode="breakout",
    costs=None,
    initial_balance=None,
    parameters=None,
    progress=None,
    cancelled=None,
    warmup_rows=None,
):
    if not rows:
        raise ValueError("Нет свечей для исследования")
    symbol = rows[0].symbol if isinstance(rows[0], Candle) else config.symbols[0]
    candles = validate_candles(symbol, rows)
    balance = bounded_number(
        initial_balance if initial_balance is not None else config.initial_balance,
        "Начальный капитал",
        ".5",
        "1000000",
    )
    charges = _costs(config, costs)
    cfg = _study_config(config, symbol, mode, balance, charges, parameters)
    account = Account(balance, balance, balance)
    strategy = BreakoutStrategy(cfg.strategy, cfg.feed.history_bars)
    analysis = ClosedBarAnalysis(cfg, strategy)
    broker = PaperBroker(cfg)
    half_spread = charges["spread_bps"] / 20_000
    pending = []
    trades, equity_curve = [], []
    skips = Counter()
    opening = {}
    signals = warmup_bars = 0
    all_five = {row.end_ms: row for row in aggregate_5m(candles)}
    if warmup_rows:
        history = validate_candles(symbol, warmup_rows)
        if history[-1].end_ms != candles[0].start_ms:
            raise ValueError("Прогрев должен непосредственно предшествовать тестовому периоду")
        for candle in history[-cfg.feed.history_bars * 5 :]:
            strategy.add(candle, evaluate=False)
        for candle in aggregate_5m(history)[-cfg.feed.history_bars :]:
            strategy.add(candle, evaluate=False)
        # A time split can occur inside a 5m bucket. Carry its already-known
        # minute prefix across the split, and publish the bar only at its close.
        # Otherwise the first validation 5m bar is missing and the next one
        # would wrongly reset the entire warmed-up 5m history as a gap.
        all_five = {
            row.end_ms: row
            for row in aggregate_5m(history[-4:] + candles)
            if row.end_ms > candles[0].start_ms
        }

    def quote(reference, timestamp):
        return Quote(
            symbol, timestamp, reference * (1 - half_spread), reference * (1 + half_spread)
        )

    def record_close(event):
        if event:
            metadata = opening.pop(event["symbol"], {})
            trades.append(jsonable({**event, **metadata, "id": f"study-{len(trades) + 1}"}))

    for index, candle in enumerate(candles):
        if cancelled and cancelled():
            raise SimulationCancelled("Исследование отменено")
        roll_day(account, candle.start_ms)
        open_quote = quote(candle.open, candle.start_ms)
        record_close(broker.on_quote(account, open_quote, candle.start_ms))
        limit = update_limits(account, cfg)
        if symbol in account.positions and limit:
            record_close(broker.close_position(account, symbol, open_quote, candle.start_ms, limit))
        for signal, blockers in pending:
            signals += 1
            if blockers:
                skips.update(blockers)
                continue
            position, reason = size_position(account, cfg, signal, open_quote, candle.start_ms)
            if position is None:
                skips[reason] += 1
            else:
                broker.open_position(account, position)
                opening[symbol] = {"strategy": signal.strategy, "signal_end_ms": signal.end_ms}
        pending = []
        roll_day(account, candle.end_ms)
        # The entry is at this bar's opening quote, so its subsequent OHLC can be used.
        # Quote-side scaling is a declared model, never represented as real bid/ask data.
        position = account.positions.get(symbol)
        factor = 1 - half_spread if position and position.side == "long" else 1 + half_spread
        executable = replace(
            candle,
            open=candle.open * factor,
            high=candle.high * factor,
            low=candle.low * factor,
            close=candle.close * factor,
        )
        record_close(broker.on_bar(account, executable))
        end_quote = quote(candle.close, candle.end_ms)
        record_close(broker.on_quote(account, end_quote, candle.end_ms))
        limit = update_limits(account, cfg)
        if symbol in account.positions and limit:
            record_close(broker.close_position(account, symbol, end_quote, candle.end_ms, limit))
        if len(strategy.history.get((symbol, "5m"), ())) < cfg.strategy.ema_slow:
            warmup_bars += 1
        # Only after all intrabar execution has completed do this bar's values enter indicators.
        for closed in ([all_five[candle.end_ms]] if candle.end_ms in all_five else []) + [candle]:
            signal = strategy.add(closed)
            if signal is not None:
                pending.append((signal, analysis.entry_blockers(signal)))
        equity_curve.append(
            {
                "time_ms": candle.end_ms,
                "equity": str(account.equity()),
                "cash": str(account.cash),
                "positions": len(account.positions),
            }
        )
        if progress and (index % 25 == 0 or index == len(candles) - 1):
            progress((index + 1) / len(candles))
    if symbol in account.positions:
        record_close(
            broker.close_position(
                account,
                symbol,
                quote(candles[-1].close, candles[-1].end_ms),
                candles[-1].end_ms,
                "research_end",
            )
        )
        equity_curve[-1].update(equity=str(account.equity()), cash=str(account.cash), positions=0)
    metrics = {
        **equity_statistics(balance, [row["equity"] for row in equity_curve]),
        **summarize_trades(trades),
    }
    return finite_json(
        jsonable(
            {
                "mode": mode,
                "symbol": symbol,
                "bars": len(candles),
                "start_ms": candles[0].start_ms,
                "end_ms": candles[-1].end_ms,
                "initial_balance": balance,
                "metrics": metrics,
                "trades": trades,
                "equity_curve": equity_curve,
                "skip_reasons": dict(skips),
                "evaluated_signals": signals,
                "pending_signals_at_end": len(pending),
                "warmup_bars": warmup_bars,
                "costs": charges,
                "parameters": jsonable(cfg.strategy),
                "assumptions": [
                    "Закрытый сигнал исполняется на следующем open; без следующей свечи входа нет.",
                    "Котировки OHLCV и спреда — модель, не исполнение Walt.",
                    "В одной свече SL раньше TP. Задержка данных не моделируется.",
                    "Funding неблагоприятен обеим сторонам; гэп может превысить план.",
                    "Дневные лимиты и минимумы Paper могут исключить все входы.",
                ],
            }
        )
    )


def _parameters(config, optimize):
    if not optimize:
        return [{}]
    lookback = config.strategy.lookback
    return [
        {"lookback": window, "volume_multiplier": str(volume), "reward_risk": str(reward)}
        for window, volume, reward in (
            (max(5, lookback - 5), "1.2", "2"),
            (max(5, lookback - 5), "1.5", "2.5"),
            (lookback, "1.2", "2.5"),
            (lookback, str(config.strategy.volume_multiplier), str(config.strategy.reward_risk)),
            (lookback, "1.8", "3"),
            (min(80, lookback + 5), "1.2", "2"),
            (min(80, lookback + 5), "1.5", "2.5"),
        )
    ]


def _specification(spec):
    if not isinstance(spec, dict) or spec.keys() - {
        "symbol",
        "mode",
        "source",
        "bars",
        "initial_balance",
        "train_fraction",
        "optimize",
        "costs",
        "fee_rate",
        "slippage_bps",
        "funding_hourly",
        "spread_bps",
        "walk_forward_folds",
        "stress",
        "seed",
        "compare_modes",
    }:
        raise ValueError("Неизвестный параметр лаборатории")
    symbol, mode, source = (
        spec.get("symbol"),
        spec.get("mode", "compare"),
        spec.get("source", "public"),
    )
    if not isinstance(symbol, str) or not SAFE_SYMBOL.fullmatch(symbol):
        raise ValueError("Выберите инструмент")
    if not isinstance(mode, str) or mode not in (*MODES, "compare"):
        raise ValueError("Выберите стратегию или сравнение")
    if not isinstance(source, str) or source not in {"public", "demo", "csv"}:
        raise ValueError("Выберите public, demo или csv")
    optimize = spec.get("optimize", False)
    if type(optimize) is not bool:
        raise ValueError("Оптимизация задаётся переключателем")
    if mode == "compare" and optimize:
        raise ValueError("Для подбора параметров выберите одну стратегию")
    comparison = spec.get("compare_modes", list(DEFAULT_COMPARE_MODES))
    if (
        not isinstance(comparison, list | tuple)
        or not 1 <= len(comparison) <= 4
        or any(not isinstance(item, str) or item not in MODES for item in comparison)
        or len(set(comparison)) != len(comparison)
    ):
        raise ValueError("Для сравнения выберите 1–4 разные стратегии")
    if "bars" in spec:
        bounded_integer(spec["bars"], "Число свечей", 60, MAX_BARS)
    fraction = bounded_number(spec.get("train_fraction", ".7"), "Доля обучения", ".5", ".9")
    balance = bounded_number(spec.get("initial_balance", 5), "Начальный капитал", ".5", "1000000")
    folds = bounded_integer(spec.get("walk_forward_folds", 0), "Walk-forward", 0, 4)
    if folds == 1:
        raise ValueError("Для walk-forward нужны 2–4 окна либо 0 для отключения")
    if type(spec.get("stress", False)) is not bool:
        raise ValueError("Стресс-тест задаётся переключателем")
    costs = dict(spec.get("costs", {})) if isinstance(spec.get("costs", {}), dict) else None
    if costs is None:
        raise ValueError("Издержки должны быть объектом")
    for key in ("fee_rate", "slippage_bps", "funding_hourly", "spread_bps"):
        if key in spec:
            if key in costs and dec(costs[key]) != dec(spec[key]):
                raise ValueError("Параметры издержек противоречат друг другу")
            costs[key] = spec[key]
    return {
        "symbol": symbol,
        "mode": mode,
        "source": source,
        "optimize": optimize,
        "train_fraction": fraction,
        "initial_balance": balance,
        "costs": costs,
        "walk_forward_folds": folds,
        "stress": spec.get("stress", False),
        "seed": bounded_integer(spec.get("seed", 42), "Seed", 0, 2**32 - 1),
        "compare_modes": tuple(comparison),
    }


def run_research(config, spec, rows, *, progress=None, cancelled=None):
    settings = _specification(spec)
    candles = validate_candles(settings["symbol"], rows)
    if settings["source"] == "public":
        now = time.time_ns() // 1_000_000
        candles = [row for row in candles if row.end_ms <= now]
    if len(candles) < 60:
        raise ValueError("После отбора закрытых свечей нужно не меньше 60 минут истории")
    split = int(len(candles) * settings["train_fraction"])
    train, validation = candles[:split], candles[split:]
    modes = settings["compare_modes"] if settings["mode"] == "compare" else (settings["mode"],)
    grid = _parameters(config, settings["optimize"])
    folds = settings["walk_forward_folds"]
    estimate = len(modes) * (len(grid) + 1) * (folds + 1)
    completed = 0

    def study(mode, section, *, warmup=None, parameters=None):
        nonlocal completed
        if cancelled and cancelled():
            raise SimulationCancelled("Исследование отменено")

        def report(fraction):
            if progress:
                progress(min(0.99, (completed + fraction) / max(1, estimate)))

        result = run_backtest(
            config,
            section,
            mode=mode,
            costs=settings["costs"],
            initial_balance=settings["initial_balance"],
            parameters=parameters,
            progress=report,
            cancelled=cancelled,
            warmup_rows=warmup,
        )
        completed += 1
        return result

    runs, rankings = [], []
    for mode in modes:
        trials = []
        for parameters in grid:
            training = study(mode, train, parameters=parameters)
            trials.append((parameters, training))
        # Zero-trade candidates cannot outrank candidates merely by avoiding drawdown.
        trials.sort(
            key=lambda item: (
                item[1]["metrics"]["trades"] > 0,
                dec(item[1]["metrics"]["net_pnl"]),
                -dec(item[1]["metrics"]["max_drawdown_fraction"]),
            ),
            reverse=True,
        )
        parameters, training = trials[0]
        tested = study(mode, validation, parameters=parameters, warmup=train)
        run = {
            "mode": mode,
            "selected_parameters": parameters,
            "training": training,
            "validation": tested,
        }
        if settings["optimize"]:
            rankings = [
                {"parameters": values, "training_metrics": report["metrics"]}
                for values, report in trials
            ]
        if folds:
            # Expanding train windows, disjoint next validation blocks; no future-dependent ranking.
            windows = []
            minimum_train = max(40, len(candles) // 3)
            width = (len(candles) - minimum_train) // folds
            if width < 20:
                raise ValueError("Недостаточно истории для выбранного числа walk-forward окон")
            for index in range(folds):
                boundary = minimum_train + index * width
                end = len(candles) if index == folds - 1 else boundary + width
                prior = candles[:boundary]
                segment = candles[boundary:end]
                # Refit only on each window's own past. Cap the grid×fold work globally.
                candidates = [
                    (candidate, study(mode, prior, parameters=candidate)) for candidate in grid
                ]
                candidates.sort(
                    key=lambda item: (
                        item[1]["metrics"]["trades"] > 0,
                        dec(item[1]["metrics"]["net_pnl"]),
                        -dec(item[1]["metrics"]["max_drawdown_fraction"]),
                    ),
                    reverse=True,
                )
                chosen, fitted = candidates[0]
                future = study(mode, segment, parameters=chosen, warmup=prior)
                windows.append(
                    {
                        "index": index + 1,
                        "train_end_ms": prior[-1].end_ms,
                        "validation_start_ms": segment[0].start_ms,
                        "validation_end_ms": segment[-1].end_ms,
                        "selected_parameters": chosen,
                        "training_metrics": fitted["metrics"],
                        "validation": future,
                    }
                )
            run["walk_forward"] = windows
        if settings["stress"] and tested["trades"]:
            run["stress"] = monte_carlo(
                [row["net_pnl"] for row in tested["trades"]],
                {
                    "initial_balance": str(settings["initial_balance"]),
                    "seed": settings["seed"],
                    "runs": 300,
                    "horizon": min(len(tested["trades"]), 1000),
                },
                cancelled=cancelled,
            )
        runs.append(run)
    if progress:
        progress(1)
    return finite_json(
        jsonable(
            {
                "symbol": settings["symbol"],
                "source": settings["source"],
                "synthetic_data": settings["source"] == "demo",
                "mode": settings["mode"],
                "split": {
                    "train_bars": len(train),
                    "validation_bars": len(validation),
                    "train_fraction": settings["train_fraction"],
                    "train_end_ms": train[-1].end_ms,
                    "validation_start_ms": validation[0].start_ms,
                },
                "runs": runs,
                "optimization": {"ranked_training": rankings, "ranking_basis": "training_only"}
                if settings["optimize"]
                else None,
                "warnings": [
                    "Исследование не подключается к Walt и не меняет реальные настройки.",
                    "Параметры выбираются на обучении, без ранжирования по validation.",
                    "Короткая история и подбор параметров не подтверждают будущую доходность.",
                    "Издержки и ограничения Paper могут отличаться от Walt.",
                ],
            }
        )
    )


class ResearchLab:
    def __init__(self, config, directory=None):
        self.config = config
        self.directory = Path(directory).resolve() if directory is not None else None
        self._lock = threading.RLock()
        self._jobs = {}
        self._active = None
        self._thread = None
        self._closed = False
        self._restore()

    def _restore(self):
        if self.directory is None or not self.directory.is_dir():
            return
        files = sorted(
            (
                path
                for path in self.directory.glob("*.json")
                if re.fullmatch(r"[0-9a-f]{32}\.json", path.name)
            ),
            key=lambda path: path.stat().st_mtime_ns,
        )[-MAX_REPORTS:]
        for path in files:
            try:
                if path.is_symlink() or path.stat().st_size > 20_000_000:
                    continue

                def invalid_number(_):
                    raise ValueError("Invalid JSON number")

                result = json.loads(path.read_text(encoding="utf-8"), parse_constant=invalid_number)
                if (
                    not isinstance(result, dict)
                    or not isinstance(result.get("runs"), list)
                    or not isinstance(result.get("symbol"), str)
                    or not SAFE_SYMBOL.fullmatch(result["symbol"])
                    or result.get("mode") not in (*MODES, "compare")
                ):
                    continue
                finite_json(result)
                stamp = path.stat().st_mtime_ns // 1_000_000
                self._jobs[path.stem] = {
                    "id": path.stem,
                    "status": "completed",
                    "progress": 1,
                    "created_ms": stamp,
                    "finished_ms": stamp,
                    "result": result,
                    "error": "",
                    "cancel": threading.Event(),
                    "symbol": result["symbol"],
                    "mode": result["mode"],
                }
            except (OSError, ValueError, TypeError, RecursionError):
                continue

    def submit(self, spec, candles):
        settings = _specification(spec)
        rows = tuple(validate_candles(settings["symbol"], candles))
        if settings["symbol"] not in self.config.markets:
            raise ValueError("Инструмент отсутствует в конфигурации Paper")
        # CPU bound including grid and walk-forward combinations.
        modes = len(settings["compare_modes"]) if settings["mode"] == "compare" else 1
        trials = len(_parameters(self.config, settings["optimize"]))
        if len(rows) * modes * (trials + 1) * (settings["walk_forward_folds"] + 1) > 1_000_000:
            raise ValueError("Слишком большой расчёт: сократите историю, сетку или walk-forward")
        _costs(self.config, settings["costs"])
        with self._lock:
            if self._closed:
                raise ValueError("Лаборатория остановлена")
            if self._active is not None:
                raise ValueError(
                    "Исследование уже выполняется. Дождитесь окончания или отмените его"
                )
            ident = uuid4().hex
            while len(self._jobs) >= MAX_REPORTS:
                oldest = min(self._jobs, key=lambda key: self._jobs[key]["created_ms"])
                self._jobs.pop(oldest)
            event = threading.Event()
            self._jobs[ident] = {
                "id": ident,
                "status": "queued",
                "progress": 0,
                "created_ms": time.time_ns() // 1_000_000,
                "finished_ms": None,
                "result": None,
                "error": "",
                "symbol": settings["symbol"],
                "mode": settings["mode"],
                "cancel": event,
            }
            self._active = ident
            self._thread = threading.Thread(
                target=self._run,
                args=(ident, copy.deepcopy(spec), rows, event),
                daemon=True,
                name="strategy-research",
            )
            self._thread.start()
            return ident

    def _run(self, ident, spec, rows, event):
        def progress(value):
            with self._lock:
                self._jobs[ident]["progress"] = round(max(0, min(1, value)), 5)

        with self._lock:
            self._jobs[ident]["status"] = "running"
        try:
            result = run_research(
                self.config, spec, rows, progress=progress, cancelled=event.is_set
            )
            if event.is_set():
                raise SimulationCancelled("Исследование отменено")
            if self.directory is not None:
                self._persist(ident, result)
            with self._lock:
                if event.is_set():
                    raise SimulationCancelled("Исследование отменено")
                self._jobs[ident].update(status="completed", progress=1, result=result)
        except SimulationCancelled:
            with self._lock:
                self._jobs[ident].update(status="cancelled", error="Исследование отменено")
        except ValueError as exc:
            with self._lock:
                self._jobs[ident].update(status="failed", error=str(exc))
        except Exception:
            with self._lock:
                self._jobs[ident].update(
                    status="failed", error="Не удалось завершить локальное исследование"
                )
        finally:
            with self._lock:
                self._jobs[ident]["finished_ms"] = time.time_ns() // 1_000_000
                self._active = None

    def _persist(self, ident, result):
        self.directory.mkdir(parents=True, exist_ok=True)
        target = self.directory / f"{ident}.json"
        temporary = self.directory / f"{ident}.tmp"
        try:
            temporary.write_text(
                json.dumps(result, ensure_ascii=False, allow_nan=False), encoding="utf-8"
            )
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        reports = sorted(
            (
                path
                for path in self.directory.glob("*.json")
                if re.fullmatch(r"[0-9a-f]{32}\.json", path.name)
            ),
            key=lambda path: path.stat().st_mtime_ns,
        )
        for report in reports[:-MAX_REPORTS]:
            if report.resolve().parent == self.directory:
                report.unlink()

    def snapshot(self, ident=None):
        with self._lock:
            if ident is None:
                ident = self._active or next(reversed(self._jobs), None)
            if ident is None:
                return {"id": None, "status": "idle", "progress": 0, "result": None, "error": ""}
            if not isinstance(ident, str) or ident not in self._jobs:
                raise ValueError("Исследование не найдено")
            return copy.deepcopy(
                {key: value for key, value in self._jobs[ident].items() if key != "cancel"}
            )

    def status(self):
        with self._lock:
            ident = self._active or next(reversed(self._jobs), None)
            if ident is None:
                return {"id": None, "status": "idle", "progress": 0, "error": ""}
            return copy.deepcopy(
                {
                    key: value
                    for key, value in self._jobs[ident].items()
                    if key not in {"cancel", "result"}
                }
            )

    def reports(self):
        with self._lock:
            return [
                copy.deepcopy(
                    {key: value for key, value in job.items() if key not in {"cancel", "result"}}
                )
                for job in reversed(self._jobs.values())
            ]

    def cancel(self, ident):
        with self._lock:
            if not isinstance(ident, str) or ident not in self._jobs:
                raise ValueError("Исследование не найдено")
            job = self._jobs[ident]
            if job["status"] in {"queued", "running"}:
                job["cancel"].set()
                job["status"] = "cancelling"
            return {"ok": True, "id": ident, "status": job["status"]}

    def shutdown(self):
        with self._lock:
            self._closed = True
            for job in self._jobs.values():
                if job["status"] in {"queued", "running", "cancelling"}:
                    job["cancel"].set()
