"""Deterministic closed-bar diagnostics shared by the UI and opt-in paper filters.

No network, model calls or orders are performed here. A one-second snapshot
refreshes freshness and risk blockers; indicators are cached until closed bars change.
"""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from types import MappingProxyType

from .models import INTERVAL_MS, Candle, Quote, Signal
from .strategy import BreakoutStrategy, ema
from .strategy_catalog import EXTRA_STRATEGY_MODES


def _rounded(value: float | None, places: int = 6):
    return round(value, places) if value is not None else None


def _rsi(closes: list[float], period: int) -> float:
    # Cutler RSI: equal-weight rolling gains/losses, no hidden bootstrap seed.
    changes = [b - a for a, b in zip(closes[-period - 1 :], closes[-period:], strict=False)]
    gain = sum(max(v, 0) for v in changes)
    loss = sum(max(-v, 0) for v in changes)
    return 100 * gain / (gain + loss) if gain + loss else 50.0


def _score(metrics: dict, side: str) -> int:
    """A bounded setup-quality rubric, never a forecast or win probability."""
    direction = 1 if side == "long" else -1
    trend = metrics["ema_trend"] == ("up" if side == "long" else "down")
    rsi = metrics["rsi"]
    momentum = max(0, min(1, (rsi - 45) / 15 if direction == 1 else (55 - rsi) / 15))
    if (direction == 1 and rsi > 80) or (direction == -1 and rsi < 20):
        momentum *= 0.5
    distance = metrics["distance_long_pct" if side == "long" else "distance_short_pct"]
    proximity = max(0, 1 - abs(distance) / max(metrics["atr_pct"] * 3, 0.000001))
    return round(
        25 * min(metrics["relative_volume"] / 1.5, 1)
        + 25 * int(trend)
        + 20 * momentum
        + 20 * min(metrics["efficiency"] / 0.5, 1)
        + 10 * proximity
    )


class ClosedBarAnalysis:
    def __init__(self, config, strategy):
        self.config, self.strategy = config, strategy
        self._cache = {}
        self._confirmation_cache = {}
        self._regime_cache = {}
        self.compute_count = 0

    def metrics(self, symbol: str, interval: str, closed_at_ms: int) -> dict:
        history = self.strategy.history.get((symbol, interval), ())
        # Engine stores only closed candles. The explicit cutoff also protects
        # historical signal evaluation from later 5m bars already in memory.
        rows = history
        if history and history[-1].end_ms > closed_at_ms:
            rows = [c for c in history if c.end_ms <= closed_at_ms]
        key = (symbol, interval)
        signature = (
            (self.strategy.revision.get(key, 0), len(rows), rows[0].start_ms, rows[-1].end_ms)
            if rows
            else (self.strategy.revision.get(key, 0), 0)
        )
        cached = self._cache.get(key)
        if cached is not None and cached[0] == signature:
            return dict(cached[1])
        result = self._calculate(list(rows), interval)
        self._cache[key] = (signature, result)
        self.compute_count += 1
        return dict(result)

    def _calculate(self, rows: list[Candle], interval: str) -> dict:
        cfg, advanced = self.config.strategy, self.config.advanced
        needed = max(
            cfg.lookback + 2, cfg.atr_period + 3, cfg.ema_slow + 2, advanced.rsi_period + 1
        )
        result = {
            "interval": interval,
            "ready": False,
            "bars": len(rows),
            "bars_required": needed,
            "last_closed_ms": rows[-1].end_ms if rows else None,
            "side": None,
            "score": None,
            "support": None,
            "resistance": None,
            "atr_pct": None,
            "relative_volume": None,
            "breakout_relative_volume": None,
            "ema_trend": None,
            "ema_fast": None,
            "ema_slow": None,
            "ema_separation_atr": None,
            "rsi": None,
            "efficiency": None,
            "range_width_atr": None,
            "breakout_body_fraction": None,
            "directional_closes": False,
            "distance_pct": None,
            "distance_long_pct": None,
            "distance_short_pct": None,
            "confirmation_closes": 0,
        }
        if len(rows) < needed:
            return result
        prior, breakout, confirm = rows[:-2], rows[-2], rows[-1]
        base = prior[-cfg.lookback :]
        ranges = [
            max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close))
            for p, c in zip(prior, prior[1:], strict=False)
        ]
        atr = float(sum(ranges[-cfg.atr_period :]) / cfg.atr_period)
        mean_volume = float(sum(c.volume for c in base) / len(base))
        if atr <= 0 or mean_volume <= 0:
            return result
        closes = [float(c.close) for c in rows]
        fast, slow = (
            float(ema([c.close for c in rows], cfg.ema_fast)),
            float(ema([c.close for c in rows], cfg.ema_slow)),
        )
        trend = "up" if fast > slow else "down" if fast < slow else "flat"
        support, resistance = float(min(c.low for c in base)), float(max(c.high for c in base))
        buffer = atr * float(cfg.buffer_atr)
        outside_long = float(confirm.close) > resistance + buffer
        outside_short = float(confirm.close) < support - buffer
        confirmed_long = outside_long and float(breakout.close) > resistance + buffer
        confirmed_short = outside_short and float(breakout.close) < support - buffer
        side = (
            "long"
            if outside_long
            else "short"
            if outside_short
            else ("long" if trend == "up" else "short" if trend == "down" else None)
        )
        recent = closes[-cfg.lookback :]
        path = sum(abs(b - a) for a, b in zip(recent, recent[1:], strict=False))
        result.update(
            ready=True,
            side=side,
            close=closes[-1],
            support=support,
            resistance=resistance,
            atr_pct=atr / closes[-1] * 100,
            relative_volume=float(confirm.volume) / mean_volume,
            breakout_relative_volume=float(breakout.volume) / mean_volume,
            ema_trend=trend,
            ema_fast=fast,
            ema_slow=slow,
            ema_separation_atr=abs(fast - slow) / atr,
            rsi=_rsi(closes, advanced.rsi_period),
            efficiency=abs(recent[-1] - recent[0]) / path if path else 0.0,
            range_width_atr=(resistance - support) / atr,
            breakout_body_fraction=float(
                abs(breakout.close - breakout.open) / (breakout.high - breakout.low)
            )
            if breakout.high > breakout.low
            else 0.0,
            directional_closes=(breakout.close > breakout.open and confirm.close > confirm.open)
            if side == "long"
            else (breakout.close < breakout.open and confirm.close < confirm.open),
            distance_long_pct=(resistance + buffer - closes[-1]) / closes[-1] * 100,
            distance_short_pct=(closes[-1] - support + buffer) / closes[-1] * 100,
            confirmation_closes=2
            if confirmed_long or confirmed_short
            else int(outside_long or outside_short),
        )
        result["score_long"], result["score_short"] = (
            _score(result, "long"),
            _score(result, "short"),
        )
        result["score"] = result[f"score_{side}"] if side else 0
        result["distance_pct"] = result[f"distance_{side}_pct"] if side else None
        return {k: _rounded(v) if isinstance(v, float) else v for k, v in result.items()}

    def entry_blockers(self, signal: Signal) -> list[str]:
        if signal.manual_only:
            return ["manual_only"]
        if signal.strategy != "breakout":
            return self._selected_filter_blockers(signal)
        return self._filter_blockers(signal.symbol, signal.interval, signal.side, signal.end_ms)

    def _decision(self, symbol: str, interval: str, end_ms: int) -> Signal | None:
        key = (symbol, interval)
        signature = (
            self.strategy.revision.get(key, 0),
            self.strategy.revision.get((symbol, "5m"), 0),
            end_ms,
        )
        cached = self._confirmation_cache.get(key)
        if cached is None or cached[0] != signature:
            decision = self.strategy.evaluate(symbol, interval, end_ms)
            self._confirmation_cache[key] = (signature, decision)
            return decision
        return cached[1]

    def _confirmed(self, symbol: str, interval: str, end_ms: int) -> bool:
        return self._decision(symbol, interval, end_ms) is not None

    def _regime(self, symbol, interval, end_ms):
        key = (symbol, interval)
        signature = (self.strategy.revision.get(key, 0), end_ms)
        cached = self._regime_cache.get(key)
        if cached is None or cached[0] != signature:
            self._regime_cache[key] = (signature, self.strategy.regime(symbol, interval, end_ms))
        return self._regime_cache[key][1]

    def _selected_filter_blockers(self, signal: Signal) -> list[str]:
        advanced = self.config.advanced
        if not advanced.enabled:
            return []
        metrics = self.metrics(signal.symbol, signal.interval, signal.end_ms)
        trend = self.metrics(signal.symbol, "5m", signal.end_ms)
        if not metrics["ready"] or not trend["ready"]:
            return ["advanced_history_not_ready"]
        if signal.strategy == "trend_pullback":
            blockers = self._filter_blockers(
                signal.symbol, signal.interval, signal.side, signal.end_ms
            )
            # A pullback can temporarily reduce local efficiency; the strict
            # prior trend/reclaim rules are its baseline directional check.
            blockers = [b for b in blockers if b != "advanced_chop"]
        elif signal.strategy == "range_reversal":
            blockers = []
            if metrics["efficiency"] > 0.45:
                blockers.append("range_became_directional")
            low, high = (20, 65) if signal.side == "long" else (35, 80)
            if not low <= metrics["rsi"] <= high:
                blockers.append("range_reversal_momentum")
        elif signal.strategy in EXTRA_STRATEGY_MODES:
            # Each extra strategy supplies its own closed-bar trend/range,
            # volume, body and ATR checks. Generic breakout RSI/chop filters
            # would contradict crossover and failed-breakout baselines.
            blockers = []
        else:
            blockers = ["unknown_strategy"]
        if signal.quality < advanced.min_score:
            blockers.append("advanced_quality")
        return list(dict.fromkeys(blockers))

    def _filter_blockers(self, symbol: str, interval: str, side: str, end_ms: int) -> list[str]:
        advanced = self.config.advanced
        if not advanced.enabled:
            return []
        metrics = self.metrics(symbol, interval, end_ms)
        trend = self.metrics(symbol, "5m", end_ms)
        if not metrics["ready"] or not trend["ready"]:
            return ["advanced_history_not_ready"]
        blockers = []
        direction = "up" if side == "long" else "down"
        if (
            metrics["ema_trend"] != direction
            or trend["ema_trend"] != direction
            or trend["ema_separation_atr"] < float(advanced.min_trend_atr)
        ):
            blockers.append("advanced_trend")
        low, high = (
            (advanced.rsi_long_min, advanced.rsi_long_max)
            if side == "long"
            else (advanced.rsi_short_min, advanced.rsi_short_max)
        )
        if not float(low) <= metrics["rsi"] <= float(high):
            blockers.append("advanced_momentum")
        if metrics["efficiency"] < float(advanced.min_efficiency):
            blockers.append("advanced_chop")
        if metrics[f"score_{side}"] < advanced.min_score:
            blockers.append("advanced_quality")
        return blockers

    def _setup_blockers(self, metrics: dict, trend: dict) -> list[str]:
        if not metrics["ready"] or not trend["ready"]:
            return ["history_warming"]
        cfg = self.config.strategy
        blockers = []
        if metrics["confirmation_closes"] < 2:
            blockers.append("awaiting_two_closes")
        if not float(cfg.min_atr_pct) * 100 <= metrics["atr_pct"] <= float(cfg.max_atr_pct) * 100:
            blockers.append("atr_outside_range")
        if metrics["breakout_relative_volume"] < float(cfg.volume_multiplier):
            blockers.append("breakout_volume")
        if metrics["relative_volume"] < 1:
            blockers.append("confirmation_volume")
        if metrics["breakout_body_fraction"] < float(cfg.min_body_fraction):
            blockers.append("breakout_body")
        if not metrics["directional_closes"]:
            blockers.append("candle_direction")
        direction = "up" if metrics["side"] == "long" else "down"
        if (
            trend["ema_trend"] != direction
            or (
                trend["close"] <= trend["ema_fast"]
                if direction == "up"
                else trend["close"] >= trend["ema_fast"]
            )
            or metrics["last_closed_ms"] - trend["last_closed_ms"] >= INTERVAL_MS["5m"]
        ):
            blockers.append("trend_alignment")
        return blockers

    def snapshot(self, at_ms: int, quotes: dict[str, Quote], *, health: dict, account) -> dict:
        rows = {}
        ready_count = analyzed_count = 0
        kill_switch = self.config.kill_file.exists()
        for symbol in self.config.symbols:
            timeframes = {
                i: self.metrics(symbol, i, at_ms - self.config.feed.candle_grace_ms)
                for i in INTERVAL_MS
            }
            row = {**timeframes["1m"], "symbol": symbol, "timeframes": timeframes}
            blockers = []
            if not all(m["ready"] for m in timeframes.values()):
                blockers.append("history_warming")
            else:
                analyzed_count += 1
                if any(
                    at_ms - m["last_closed_ms"]
                    > INTERVAL_MS[i]
                    + self.config.feed.candle_grace_ms
                    + self.config.feed.max_signal_age_ms
                    for i, m in timeframes.items()
                ):
                    blockers.append("stale_history")
            if symbol in health.get("unavailable_symbols", {}):
                blockers.append(health["unavailable_symbols"][symbol])
            if not health.get("connected", False):
                blockers.append("feed_disconnected")
            if health.get("entries_paused"):
                blockers.append("entries_paused")
            quote = quotes.get(symbol)
            age = at_ms - quote.timestamp_ms if quote is not None else None
            fresh = age is not None and (
                -self.config.feed.max_clock_skew_ms <= age <= self.config.feed.max_quote_age_ms
            )
            row["quote_age_seconds"] = round(age / 1000, 3) if age is not None else None
            row["quote_status"] = (
                "fresh"
                if fresh
                else "stale"
                if quote is not None
                else ("on_candidate" if self.config.provider_symbols else "missing")
            )
            if not fresh:
                blockers.append("fresh_quote_required")
            if self.config.external.block_new_entries:
                blockers.append("external_positions_guard")
            if account.halted or account.day_halted:
                blockers.append(account.halted or account.day_halted)
            if kill_switch:
                blockers.append("kill_switch")
            if symbol in account.positions:
                blockers.append("already_open")
            elif len(account.positions) >= self.config.risk.max_positions:
                blockers.append("position_limit")
            if (
                self.config.risk.max_entries_per_day > 0
                and account.day_entries >= self.config.risk.max_entries_per_day
            ):
                blockers.append("daily_entry_limit")
            if at_ms < account.next_entry_ms:
                blockers.append("cooldown")
            blockers = list(dict.fromkeys(blockers))
            for interval, frame in timeframes.items():
                trend = (
                    frame
                    if interval == "5m" or not frame["ready"]
                    else self.metrics(symbol, "5m", frame["last_closed_ms"] or 0)
                )
                mode = getattr(self.config.strategy, "mode", "breakout")
                baseline_blockers = (
                    self._setup_blockers(frame, trend)
                    if mode == "breakout"
                    else ["history_warming"]
                    if not frame["ready"] or not trend["ready"]
                    else ["awaiting_pullback_reclaim"]
                    if mode == "trend_pullback"
                    else ["awaiting_range_reversal"]
                    if mode == "range_reversal"
                    else ["awaiting_regime_setup"]
                )
                decision = self._decision(symbol, interval, frame["last_closed_ms"] or 0)
                confirmed = decision is not None
                frame["strategy_mode"] = mode
                frame["market_regime"] = self._regime(
                    symbol, interval, frame["last_closed_ms"] or 0
                )
                if decision is not None:
                    frame.update(
                        strategy=decision.strategy,
                        side=decision.side,
                        decision_quality=decision.quality,
                        decision_explanation=list(decision.explanation),
                        decision_level=float(decision.level),
                        decision_stop=float(decision.stop),
                        decision_target=float(decision.target),
                    )
                    if decision.strategy != "breakout":
                        frame.update(
                            score=decision.quality,
                            confirmation_closes=(
                                2
                                if decision.strategy
                                in {
                                    "trend_pullback",
                                    "range_reversal",
                                    "failed_breakout",
                                    "vwap_reclaim",
                                }
                                else 1
                            ),
                        )
                # The real strategy uses Decimal thresholds. Rounded display
                # metrics may differ at an exact boundary; never show a false signal.
                if confirmed:
                    baseline_blockers = []
                elif mode == "auto_adaptive":
                    adaptive = self.strategy.adaptive_decision(
                        symbol, interval, frame["last_closed_ms"] or 0
                    )
                    baseline_blockers = [adaptive.status]
                    frame["adaptive_status"] = adaptive.status
                    frame["adaptive_family_votes"] = [list(vote) for vote in adaptive.family_votes]
                elif not baseline_blockers:
                    baseline_blockers = ["baseline_not_confirmed"]
                filter_blockers = (
                    self.entry_blockers(decision)
                    if decision is not None
                    else self._filter_blockers(
                        symbol, interval, frame["side"], frame["last_closed_ms"]
                    )
                    if frame["ready"] and frame["side"]
                    else []
                )
                if mode != "breakout" and decision is None:
                    filter_blockers = []
                frame["baseline_blockers"] = baseline_blockers
                frame["filter_blockers"] = filter_blockers
                frame["setup_blockers"] = list(dict.fromkeys(baseline_blockers + filter_blockers))
                frame["signal_confirmed"] = confirmed
                frame["entry_setup_ready"] = not frame["setup_blockers"]
                frame["status"] = (
                    "warming"
                    if not frame["ready"]
                    else (
                        "position_open"
                        if symbol in account.positions
                        else (
                            "blocked"
                            if [b for b in blockers if b != "fresh_quote_required"]
                            or filter_blockers
                            else (
                                "confirmed"
                                if frame["signal_confirmed"]
                                else (
                                    "near_breakout"
                                    if frame["distance_pct"] is not None
                                    and abs(frame["distance_pct"]) <= (frame["atr_pct"] or 0)
                                    else "watching"
                                )
                            )
                        )
                    )
                )
                frame["bar_age_seconds"] = (
                    round((at_ms - frame["last_closed_ms"]) / 1000, 3)
                    if frame["last_closed_ms"] is not None
                    else None
                )
            row.update(timeframes["1m"])
            row.update(
                blockers=blockers,
                availability_blockers=blockers,
            )
            rows[symbol] = row
            ready_count += int(not blockers)
        return {
            "updated_ms": at_ms,
            "interval_seconds": 1,
            "score_kind": "setup_quality_not_probability",
            "rsi_kind": "cutler_rolling",
            "filters_enabled": self.config.advanced.enabled,
            "universe_count": len(rows),
            "analyzed_count": analyzed_count,
            "ready_count": ready_count,
            "symbols": rows,
        }


@dataclass(frozen=True)
class _AnalysisAccount:
    """Only the immutable account facts needed by display/availability analysis."""

    positions: frozenset[str]
    halted: str
    day_halted: str
    day_entries: int
    next_entry_ms: int


@dataclass(frozen=True)
class _AnalysisBatch:
    at_ms: int
    histories: object
    revisions: object
    quotes: object
    health: object
    account: _AnalysisAccount


class AnalysisWorker:
    """One bounded analysis lane, separate from WebSocket/account mutation.

    Python/Decimal indicator math is GIL-bound and cached. A dedicated worker
    keeps a cold full-universe calculation off the market event loop; it does
    not pretend that adding CPU threads speeds up cached arithmetic. Candle
    and Quote are frozen dataclasses, and every mutable container is captured
    on the owner event loop before handing a batch to the isolated analyzer.
    """

    def __init__(self, config, strategy):
        self.config, self.strategy = config, strategy
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="breakout-analysis")
        self._lock = asyncio.Lock()
        self._inflight = None
        self._closed = False
        self._worker_strategy = BreakoutStrategy(config.strategy, config.feed.history_bars)
        self._worker_analysis = ClosedBarAnalysis(config, self._worker_strategy)
        self._completed = self._overruns = 0

    def _capture(self, at_ms, quotes, health, account):
        return _AnalysisBatch(
            at_ms=at_ms,
            histories=MappingProxyType({k: tuple(v) for k, v in self.strategy.history.items()}),
            revisions=MappingProxyType(dict(self.strategy.revision)),
            quotes=MappingProxyType(dict(quotes)),
            health=MappingProxyType(
                {
                    "connected": health.get("connected", False),
                    "entries_paused": health.get("entries_paused", False),
                    "unavailable_symbols": MappingProxyType(
                        dict(health.get("unavailable_symbols", {}))
                    ),
                }
            ),
            account=_AnalysisAccount(
                positions=frozenset(account.positions),
                halted=account.halted,
                day_halted=account.day_halted,
                day_entries=account.day_entries,
                next_entry_ms=account.next_entry_ms,
            ),
        )

    def _process(self, batch):
        started = time.perf_counter()
        self._worker_strategy.history = batch.histories
        self._worker_strategy.revision = batch.revisions
        result = self._worker_analysis.snapshot(
            batch.at_ms, batch.quotes, health=batch.health, account=batch.account
        )
        return result, (time.perf_counter() - started) * 1000, self._worker_analysis.compute_count

    async def snapshot_async(self, at_ms, quotes, *, health, account):
        # Only one submitted batch exists, including while a caller is being
        # cancelled. Extra callers wait before freezing or submitting work.
        async with self._lock:
            if self._closed:
                raise RuntimeError("Analysis worker is closed")
            if self._inflight is not None and not self._inflight.done():
                await asyncio.shield(self._inflight)
            started = time.perf_counter()
            batch = self._capture(at_ms, quotes, health, account)
            self._inflight = asyncio.get_running_loop().run_in_executor(
                self._executor, self._process, batch
            )
            try:
                result, compute_ms, calculations = await asyncio.shield(self._inflight)
            except asyncio.CancelledError:
                # A thread cannot be force-cancelled. Drain its read-only batch
                # before releasing this lane; runtime shutdown joins it as well.
                try:
                    await asyncio.shield(self._inflight)
                except Exception:
                    pass
                raise
            elapsed_ms = (time.perf_counter() - started) * 1000
            self._completed += 1
            self._overruns += int(elapsed_ms > 1000)
            result["processing"] = {
                "mode": "dedicated_worker",
                "workers": 1,
                "max_pending_batches": 1,
                "completed_batches": self._completed,
                "duration_ms": round(elapsed_ms, 3),
                "compute_ms": round(compute_ms, 3),
                "overruns": self._overruns,
                "indicator_calculations": calculations,
            }
            return result

    async def aclose(self):
        self._closed = True
        async with self._lock:
            await asyncio.to_thread(self._executor.shutdown, wait=True, cancel_futures=True)
