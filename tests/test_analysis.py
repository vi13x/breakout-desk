import asyncio
import hashlib
import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest
from test_strategy import series

from walt_breakout.analysis import ClosedBarAnalysis
from walt_breakout.config import AdvancedConfig, load_config, validate
from walt_breakout.engine import Engine
from walt_breakout.models import Quote, dec, jsonable
from walt_breakout.runtime import run_bot
from walt_breakout.store import Store, read_events
from walt_breakout.strategy import BreakoutStrategy

ROOT = Path(__file__).resolve().parents[1]


def seeded(strategy):
    five = series("5m")
    one = series("1m")
    shift = five[-1].end_ms - one[-1].end_ms
    one = [replace(c, start_ms=c.start_ms + shift, end_ms=c.end_ms + shift) for c in one]
    for candle in sorted(five + one, key=lambda c: (c.end_ms, c.interval != "5m")):
        strategy.add(candle, evaluate=False)
    return one, five


def test_analysis_uses_only_closed_bars_and_never_looks_ahead(cfg, account):
    strategy = BreakoutStrategy(cfg.strategy)
    analysis = ClosedBarAnalysis(cfg, strategy)
    one, five = seeded(strategy)
    at = one[-2].end_ms
    before = analysis.metrics("SOL", "1m", at)
    trend_before = analysis.metrics("SOL", "5m", at)
    # A future 5m bar cannot strengthen an earlier 1m snapshot/filter decision.
    future = replace(
        five[-1],
        start_ms=five[-1].start_ms + 300_000,
        end_ms=five[-1].end_ms + 300_000,
        open=dec("100"),
        high=dec("104"),
        low=dec("49"),
        close=dec("50"),
    )
    strategy.add(future, evaluate=False)
    assert analysis.metrics("SOL", "1m", at) == before
    assert analysis.metrics("SOL", "5m", at) == trend_before
    assert analysis.metrics("SOL", "5m", future.end_ms)["ema_trend"] == "down"
    assert trend_before["ema_trend"] == "up"
    assert before["last_closed_ms"] == at
    assert before["confirmation_closes"] < 2


def test_unclosed_candle_never_enters_engine_analysis(cfg, account):
    store = Store(cfg.state_path, cfg.state_identity, account)
    engine = Engine(cfg, store)
    candle = series("1m")[-1]
    try:
        engine.on_candle(candle, candle.end_ms + cfg.feed.candle_grace_ms - 1)
        assert engine.analysis.metrics("SOL", "1m", candle.end_ms)["bars"] == 0
        assert not engine.account.positions
    finally:
        store.close()


def test_one_second_ticks_cache_indicators_and_only_refresh_freshness(cfg, account):
    strategy = BreakoutStrategy(cfg.strategy)
    one, _ = seeded(strategy)
    analysis = ClosedBarAnalysis(cfg, strategy)
    at = one[-1].end_ms + cfg.feed.candle_grace_ms
    quotes = {"SOL": Quote("SOL", at, dec("103.595"), dec("103.605"))}
    first = analysis.snapshot(at, quotes, health={"connected": True}, account=account)
    computations = analysis.compute_count
    for n in range(1, 10):
        last = analysis.snapshot(at + n * 1000, quotes, health={"connected": True}, account=account)
    assert analysis.compute_count == computations
    assert first["symbols"]["SOL"]["quote_status"] == "fresh"
    assert last["symbols"]["SOL"]["quote_status"] == "stale"
    assert "fresh_quote_required" in last["symbols"]["SOL"]["blockers"]
    for interval in ("1m", "5m"):
        initial = {
            k: v
            for k, v in first["symbols"]["SOL"]["timeframes"][interval].items()
            if k != "bar_age_seconds"
        }
        final = {
            k: v
            for k, v in last["symbols"]["SOL"]["timeframes"][interval].items()
            if k != "bar_age_seconds"
        }
        assert initial == final
    assert first["score_kind"] == "setup_quality_not_probability"
    assert 0 <= last["symbols"]["SOL"]["score"] <= 100
    assert account.day_entries == 0 and not account.positions
    # The caller cannot alter the cached metric object.
    first["symbols"]["SOL"]["timeframes"]["1m"]["score"] = -1
    assert analysis.metrics("SOL", "1m", at)["score"] >= 0


def test_confirmed_snapshot_matches_closed_strategy_and_low_volume_is_explained(cfg, account):
    strategy = BreakoutStrategy(cfg.strategy)
    one, _ = seeded(strategy)
    analysis = ClosedBarAnalysis(cfg, strategy)
    at = one[-1].end_ms + cfg.feed.candle_grace_ms
    row = analysis.snapshot(at, {}, health={"connected": True}, account=account)["symbols"]["SOL"]
    assert row["signal_confirmed"] and not row["setup_blockers"]
    assert row["confirmation_closes"] == 2
    # New closed bars with insufficient volume remain a pattern, not a confirmed signal.
    strategy.history[("SOL", "1m")].clear()
    for candle in one:
        strategy.add(replace(candle, volume=dec("10")), evaluate=False)
    row = analysis.snapshot(at, {}, health={"connected": True}, account=account)["symbols"]["SOL"]
    assert not row["signal_confirmed"]
    assert "breakout_volume" in row["setup_blockers"]
    assert row["status"] != "confirmed"


def test_catalog_quote_gate_and_unavailable_symbol_are_visible(cfg, account):
    cfg = replace(cfg, provider_symbols={s: s for s in cfg.symbols})
    analysis = ClosedBarAnalysis(cfg, BreakoutStrategy(cfg.strategy))
    one, _ = seeded(analysis.strategy)
    at = one[-1].end_ms + cfg.feed.candle_grace_ms
    row = analysis.snapshot(
        at,
        {},
        health={"connected": True, "unavailable_symbols": {"SOL": "history_gap"}},
        account=account,
    )["symbols"]["SOL"]
    assert row["quote_status"] == "on_candidate"
    assert "fresh_quote_required" in row["blockers"] and "history_gap" in row["blockers"]
    assert row["status"] == "blocked"


def test_rounded_display_cannot_turn_a_rejected_baseline_into_confirmed(cfg, account):
    strategy = BreakoutStrategy(cfg.strategy)
    one, _ = seeded(strategy)
    strategy.history[("SOL", "1m")].clear()
    for candle in one:
        if candle == one[-2]:
            candle = replace(candle, volume=dec("14.99999999"))
        strategy.add(candle, evaluate=False)
    at = one[-1].end_ms + cfg.feed.candle_grace_ms
    analysis = ClosedBarAnalysis(cfg, strategy)
    row = analysis.snapshot(at, {}, health={"connected": True}, account=account)["symbols"]["SOL"]
    assert row["breakout_relative_volume"] == 1.5  # Rounded for display only.
    assert strategy.evaluate("SOL", "1m", one[-1].end_ms) is None
    assert not row["signal_confirmed"] and "baseline_not_confirmed" in row["setup_blockers"]


@pytest.mark.parametrize("enabled", [False, True])
def test_actual_paper_entry_uses_opt_in_momentum_filter(cfg, account, enabled):
    cfg = replace(cfg, advanced=replace(cfg.advanced, enabled=enabled))
    store = Store(cfg.state_path, cfg.state_identity, account)
    engine = Engine(cfg, store)
    signal = None
    for candle in series("5m"):
        signal = engine.strategy.add(candle)
    assert signal is not None
    at = signal.end_ms + cfg.feed.candle_grace_ms
    engine.ready = True
    engine.on_quote(
        Quote("SOL", at, signal.reference - dec(".005"), signal.reference + dec(".005")), at
    )
    try:
        engine.on_signal(signal, at)
        events = [e for _, e in read_events(cfg.state_path)]
        if enabled:
            assert not engine.account.positions
            assert events[-1]["reason"] == "advanced_momentum"  # RSI=100, default upper bound=78.
        else:
            assert "SOL" in engine.account.positions
    finally:
        store.close()


def test_passing_advanced_filters_open_once_and_ticks_cannot_duplicate_entry(cfg, account):
    cfg = replace(cfg, advanced=replace(cfg.advanced, enabled=True, rsi_long_max=dec("100")))
    store = Store(cfg.state_path, cfg.state_identity, account)
    engine = Engine(cfg, store)
    signal = None
    for candle in series("5m"):
        signal = engine.strategy.add(candle)
    at = signal.end_ms + cfg.feed.candle_grace_ms
    engine.ready = True
    engine.on_quote(
        Quote("SOL", at, signal.reference - dec(".005"), signal.reference + dec(".005")), at
    )
    try:
        assert not engine.analysis.entry_blockers(signal)
        engine.on_signal(signal, at)
        assert "SOL" in engine.account.positions
        for n in range(10):
            engine.analysis.snapshot(
                at + 1000 * n, engine.quotes, health={"connected": True}, account=engine.account
            )
            engine.on_signal(signal, at + 1000 * n)
        events = [e for _, e in read_events(cfg.state_path)]
        assert sum(e["type"] == "paper_open" for e in events) == 1
        assert engine.account.day_entries == 1
    finally:
        store.close()


@pytest.mark.parametrize(
    ("change", "blocker"),
    [
        ({"min_efficiency": dec(".9999")}, "advanced_chop"),
        ({"min_trend_atr": dec("10")}, "advanced_trend"),
        ({"min_score": 100}, "advanced_quality"),
    ],
)
def test_quality_thresholds_are_actual_entry_blockers(cfg, change, blocker):
    cfg = replace(
        cfg, advanced=replace(cfg.advanced, enabled=True, rsi_long_max=dec("100"), **change)
    )
    strategy = BreakoutStrategy(cfg.strategy)
    rows = series("5m")
    # Add a small alternating component to the earlier range: efficiency <1.
    rows[30] = replace(rows[30], close=rows[30].close - dec(".2"))
    signal = None
    for candle in rows:
        signal = strategy.add(candle)
    assert signal is not None
    assert blocker in ClosedBarAnalysis(cfg, strategy).entry_blockers(signal)


@pytest.mark.parametrize("profile", ["paper.toml", "paper-isolated.toml", "paper-catalog.toml"])
def test_disabled_filters_preserve_preexisting_ledger_identity(profile):
    cfg = load_config(ROOT / "config" / profile)
    old_payload = jsonable(
        {
            "profile": cfg.profile,
            "balance": cfg.initial_balance,
            "symbols": cfg.symbols,
            "strategy": cfg.strategy,
            "risk": cfg.risk,
            "external": cfg.external,
            "markets": cfg.markets,
        }
    )
    old_payload["risk"].pop("capital_limit")
    old_payload["risk"].pop("manual_per_trade_pct")
    old_payload["strategy"].pop("mode")
    if cfg.provider_symbols:
        old_payload["provider_symbols"] = cfg.provider_symbols
    old_identity = hashlib.sha256(json.dumps(old_payload, sort_keys=True).encode()).hexdigest()
    assert cfg.state_identity == old_identity
    assert replace(cfg, advanced=AdvancedConfig(min_score=99)).state_identity == old_identity
    assert replace(cfg, advanced=AdvancedConfig(enabled=True)).state_identity != old_identity


def test_pro_profile_is_paper_only_strict_and_advanced():
    cfg = load_config(ROOT / "config/paper-pro.toml")
    assert cfg.advanced.enabled and cfg.initial_balance == 5
    assert len(cfg.symbols) > 4 and cfg.provider_symbols
    assert cfg.risk.leverage == cfg.risk.max_positions == 1
    assert cfg.risk.per_trade_pct == dec(".005")
    with pytest.raises(ValueError, match="advanced"):
        validate(replace(cfg, advanced=replace(cfg.advanced, rsi_long_min=dec("90"))))


def test_runtime_emits_cached_analysis_each_second_without_network(cfg, monkeypatch):
    statuses = []

    class LocalFeed:
        def __init__(self, config, engine, emit):
            self.engine = engine

        async def run(self):
            seeded(self.engine.strategy)
            await asyncio.Event().wait()

        def health(self):
            return {"connected": True, "entries_ready": True, "message_age_seconds": 0}

    monkeypatch.setattr("walt_breakout.runtime.HyperliquidFeed", LocalFeed)
    asyncio.run(
        run_bot(cfg, logging.getLogger("test-analysis"), duration=2.1, on_status=statuses.append)
    )
    assert len(statuses) == 3
    assert all("analysis" in s and s["analysis"]["interval_seconds"] == 1 for s in statuses)
    assert all(
        750 <= b["timestamp_ms"] - a["timestamp_ms"] <= 1500
        for a, b in zip(statuses, statuses[1:], strict=False)
    )
    health = json.loads(Path(str(cfg.state_path) + ".health.json").read_text())
    assert "analysis_summary" in health and "analysis" not in health
