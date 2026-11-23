"""The analysis lane reads frozen batches and cannot delay or mutate the engine."""

import asyncio
import copy
import logging
import threading
import time
from dataclasses import replace

import pytest
from test_analysis import seeded

from walt_breakout.analysis import AnalysisWorker, ClosedBarAnalysis
from walt_breakout.models import Quote, dec
from walt_breakout.runtime import run_bot
from walt_breakout.strategy import BreakoutStrategy


def prepared(cfg):
    strategy = BreakoutStrategy(cfg.strategy)
    one, _ = seeded(strategy)
    at = one[-1].end_ms + cfg.feed.candle_grace_ms
    quotes = {"SOL": Quote("SOL", at, dec("103.595"), dec("103.605"))}
    return strategy, one, at, quotes


def test_worker_matches_exact_synchronous_analysis_and_keeps_its_own_cache(cfg, account):
    strategy, _, at, quotes = prepared(cfg)
    synchronous = ClosedBarAnalysis(cfg, strategy)
    expected = synchronous.snapshot(at, quotes, health={"connected": True}, account=account)

    async def scenario():
        worker = AnalysisWorker(cfg, strategy)
        try:
            first = await worker.snapshot_async(
                at, quotes, health={"connected": True}, account=account
            )
            timing = first.pop("processing")
            assert first == expected
            assert timing["workers"] == timing["max_pending_batches"] == 1
            assert timing["completed_batches"] == 1
            assert timing["duration_ms"] >= timing["compute_ms"] >= 0
            assert timing["overruns"] == 0
            computations = timing["indicator_calculations"]
            second = await worker.snapshot_async(
                at + 10_000, quotes, health={"connected": True}, account=account
            )
            assert second["processing"]["indicator_calculations"] == computations
            assert second["symbols"]["SOL"]["quote_status"] == "stale"
            assert second["processing"]["completed_batches"] == 2
            assert synchronous.compute_count == computations
        finally:
            await worker.aclose()

    asyncio.run(scenario())


def test_batch_isolated_from_later_history_quote_health_and_account_mutations(cfg, account):
    strategy, one, at, quotes = prepared(cfg)
    health = {"connected": True, "unavailable_symbols": {}}
    entered, release = threading.Event(), threading.Event()

    async def scenario():
        worker = AnalysisWorker(cfg, strategy)
        process = worker._process

        def paused(batch):
            entered.set()
            assert release.wait(3)
            return process(batch)

        worker._process = paused
        try:
            job = asyncio.create_task(
                worker.snapshot_async(at, quotes, health=health, account=account)
            )
            assert await asyncio.to_thread(entered.wait, 2)
            next_bar = replace(one[-1], start_ms=one[-1].end_ms, end_ms=one[-1].end_ms + 60_000)
            strategy.add(next_bar, evaluate=False)
            quotes.clear()
            health["connected"] = False
            health["unavailable_symbols"]["SOL"] = "history_gap"
            account.day_entries = cfg.risk.max_entries_per_day
            release.set()
            first = await job
            row = first["symbols"]["SOL"]
            assert row["timeframes"]["1m"]["bars"] == len(one)
            assert row["quote_status"] == "fresh"
            assert not {"feed_disconnected", "history_gap", "daily_entry_limit"} & set(
                row["blockers"]
            )
            second = await worker.snapshot_async(
                at + 60_000, quotes, health=health, account=account
            )
            row = second["symbols"]["SOL"]
            assert row["timeframes"]["1m"]["bars"] == len(one) + 1
            assert {"feed_disconnected", "history_gap", "daily_entry_limit"} <= set(row["blockers"])
            assert not account.positions  # Analysis never opens or mutates a position.
        finally:
            release.set()
            await worker.aclose()

    asyncio.run(scenario())


def test_owner_event_loop_progresses_and_cancellation_does_not_queue_overlapping_batches(
    cfg, account
):
    strategy, _, at, quotes = prepared(cfg)
    entered, release = threading.Event(), threading.Event()
    concurrency = {"active": 0, "peak": 0, "calls": 0}

    async def scenario():
        worker = AnalysisWorker(cfg, strategy)
        process = worker._process

        def paused(batch):
            concurrency["calls"] += 1
            concurrency["active"] += 1
            concurrency["peak"] = max(concurrency["peak"], concurrency["active"])
            try:
                entered.set()
                assert release.wait(3)
                return process(batch)
            finally:
                concurrency["active"] -= 1

        worker._process = paused
        try:
            first = asyncio.create_task(
                worker.snapshot_async(at, quotes, health={}, account=account)
            )
            assert await asyncio.to_thread(entered.wait, 2)
            first.cancel()
            second = asyncio.create_task(
                worker.snapshot_async(at + 1000, quotes, health={}, account=account)
            )
            # This sleep completes while the analysis thread is still blocked.
            await asyncio.sleep(0.02)
            assert concurrency["calls"] == 1 and not first.done() and not second.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await first
            result = await second
            assert result["updated_ms"] == at + 1000
            assert concurrency["peak"] == 1 and concurrency["calls"] == 2
        finally:
            release.set()
            await worker.aclose()
        with pytest.raises(RuntimeError, match="closed"):
            await worker.snapshot_async(at, quotes, health={}, account=account)

    asyncio.run(scenario())


def test_worker_failure_propagates_and_shutdown_joins_its_threads(cfg, account):
    strategy, _, at, quotes = prepared(cfg)
    before = {
        thread.ident
        for thread in threading.enumerate()
        if thread.name.startswith("breakout-analysis")
    }

    async def scenario():
        worker = AnalysisWorker(cfg, strategy)

        def fail(_):
            raise ValueError("synthetic analysis failure")

        worker._process = fail
        try:
            with pytest.raises(ValueError, match="synthetic analysis failure"):
                await worker.snapshot_async(at, quotes, health={}, account=account)
        finally:
            await worker.aclose()

    asyncio.run(scenario())
    after = {
        thread.ident
        for thread in threading.enumerate()
        if thread.name.startswith("breakout-analysis")
    }
    assert after == before


def test_runtime_keeps_network_lane_responsive_during_analysis_and_exposes_timing(cfg, monkeypatch):
    statuses, pulses = [], []
    analysis_entered, feed_advanced, status_emitted = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    process = AnalysisWorker._process

    def slower_local_math(self, batch):
        analysis_entered.set()
        assert feed_advanced.wait(3), "feed cannot advance while analysis is blocked"
        time.sleep(0.08)
        return process(self, batch)

    def record_status(status):
        statuses.append(status)
        status_emitted.set()

    class LocalFeed:
        def __init__(self, config, engine, emit):
            self.engine = engine

        async def run(self):
            seeded(self.engine.strategy)
            while not status_emitted.is_set():
                if analysis_entered.is_set() and not feed_advanced.is_set():
                    pulses.append(time.monotonic())
                    if len(pulses) == 4:
                        feed_advanced.set()
                await asyncio.sleep(0.005)

        def health(self):
            return {"connected": True, "entries_ready": True, "message_age_seconds": 0}

    monkeypatch.setattr("walt_breakout.runtime.HyperliquidFeed", LocalFeed)
    monkeypatch.setattr(AnalysisWorker, "_process", slower_local_math)
    original = copy.deepcopy(cfg)
    asyncio.run(
        run_bot(
            cfg,
            logging.getLogger("test-parallel-analysis"),
            duration=3,
            on_status=record_status,
        )
    )
    assert statuses and statuses[0]["analysis_processing"]["workers"] == 1
    assert statuses[0]["analysis_processing"]["duration_ms"] >= 70
    assert statuses[0]["analysis"]["interval_seconds"] == 1
    assert feed_advanced.is_set() and len(pulses) == 4
    assert cfg == original
