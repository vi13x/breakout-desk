from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import time
from pathlib import Path

from .analysis import AnalysisWorker
from .catalog_feed import CatalogPaperFeed
from .config import Config
from .engine import Engine
from .feed import HyperliquidFeed, now_ms
from .models import Account, jsonable
from .notify import TelegramNotifier
from .store import Store


def write_health(path: Path, payload: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(jsonable(payload)), encoding="utf-8")
    temporary.replace(path)


async def run_bot(
    cfg: Config,
    logger: logging.Logger,
    duration: float | None = None,
    *,
    on_event=None,
    on_status=None,
    on_engine=None,
    telegram_token: str | None = None,
    telegram_chat_id: str | None = None,
) -> None:
    initial = Account(cfg.initial_balance, cfg.initial_balance, cfg.initial_balance)
    store = Store(cfg.state_path, cfg.state_identity, initial)
    tasks: list[asyncio.Task] = []
    try:
        notifier = TelegramNotifier(
            cfg.telegram_enabled, logger, token=telegram_token, chat_id=telegram_chat_id
        )

        def emit(event: dict) -> None:
            logger.info(event.get("type", "event"), extra={"event": event})
            notifier.enqueue(event)
            if on_event is not None:
                on_event(jsonable(event))

        engine = Engine(cfg, store, emit)
        if on_engine is not None:
            on_engine(engine)
        analysis_worker = AnalysisWorker(cfg, engine.strategy)
        feed_type = CatalogPaperFeed if cfg.provider_symbols else HyperliquidFeed
        feed = feed_type(cfg, engine, emit)
        health_path = Path(str(cfg.state_path) + ".health.json")

        async def heartbeat() -> None:
            last_log, last_limit = 0.0, ""
            deadline = time.monotonic()
            while True:
                at = now_ms()
                limit = engine.heartbeat(at)
                if limit and limit != last_limit:
                    emit({"type": "risk_halt", "reason": limit})
                last_limit = limit
                feed_health = feed.health()
                feed_health["entries_paused"] = (cfg.kill_file.parent / "ENTRY_PAUSE").exists()
                feed_health["automatic_entries_paused"] = (
                    cfg.kill_file.parent / "AUTO_ENTRY_PAUSE"
                ).exists()
                # Freeze the display status before yielding. Feed/engine state
                # may progress while the isolated analysis lane computes it.
                snapshot_account = copy.deepcopy(engine.account)
                snapshot_quotes = dict(engine.quotes)
                analysis = await analysis_worker.snapshot_async(
                    at, snapshot_quotes, health=feed_health, account=snapshot_account
                )
                status = {
                    "timestamp_ms": at,
                    "pid": os.getpid(),
                    "profile": cfg.profile,
                    "mode": "paper",
                    "equity": snapshot_account.equity(),
                    "positions": len(snapshot_account.positions),
                    "risk_gate": limit,
                    "external_entry_block": cfg.external.block_new_entries,
                    **feed_health,
                    "analysis_summary": {
                        k: analysis[k]
                        for k in (
                            "updated_ms",
                            "universe_count",
                            "analyzed_count",
                            "ready_count",
                            "filters_enabled",
                        )
                    },
                    "analysis_processing": analysis["processing"],
                }
                write_health(health_path, status)
                if on_status is not None:
                    account = jsonable(snapshot_account)
                    account["equity"] = str(snapshot_account.equity())
                    account["reserved_margin"] = str(snapshot_account.reserved_margin)
                    on_status(
                        {
                            **status,
                            "account": account,
                            "prices": {s: str(q.mid) for s, q in snapshot_quotes.items()},
                            "analysis": analysis,
                        }
                    )
                if time.monotonic() - last_log >= 60:
                    emit({"type": "heartbeat", **status})
                    last_log = time.monotonic()
                # One sequential tick per second; no accumulated processing drift
                # and no catch-up bursts after a slow disk or callback.
                deadline += 1
                if deadline < time.monotonic():
                    deadline = time.monotonic() + 1
                await asyncio.sleep(max(0, deadline - time.monotonic()))

        emit(
            {
                "type": "startup",
                "mode": "paper",
                "profile": cfg.profile,
                "symbols": cfg.symbols,
                "initial_virtual_balance": cfg.initial_balance,
                "external_entry_block": cfg.external.block_new_entries,
            }
        )
        tasks = [
            asyncio.create_task(feed.run(), name="feed"),
            asyncio.create_task(heartbeat(), name="heartbeat"),
            asyncio.create_task(notifier.run(), name="telegram"),
        ]
        if duration is not None:
            timer = asyncio.create_task(asyncio.sleep(duration), name="duration")
            tasks.append(timer)
        finished, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in finished:
            task.result()  # Unexpected task failures stop the whole process.
    finally:
        try:
            try:
                if on_engine is not None:
                    on_engine(None)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if "analysis_worker" in locals():
                    await analysis_worker.aclose()
                if "engine" in locals():
                    store.commit(engine.account, now_ms(), [{"type": "shutdown", "mode": "paper"}])
                    logger.info("shutdown; paper positions preserved for recovery")
                    if on_event is not None:
                        on_event({"type": "shutdown", "mode": "paper"})
        finally:
            store.close()


def check_health(cfg: Config) -> bool:
    try:
        payload = json.loads(Path(str(cfg.state_path) + ".health.json").read_text(encoding="utf-8"))
        return (
            0 <= now_ms() - payload["timestamp_ms"] < 15_000
            and payload["connected"]
            and payload["entries_ready"]
            and payload["message_age_seconds"] is not None
            and payload["message_age_seconds"] < cfg.feed.silence_seconds
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False
