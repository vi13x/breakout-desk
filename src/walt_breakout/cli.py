from __future__ import annotations

import argparse
import asyncio
import csv
import json
import signal
import sys
from pathlib import Path

from .approval_demo import run_approval_demo
from .config import load_config
from .logging_setup import setup_logging
from .models import jsonable
from .replay import make_demo, replay
from .runtime import check_health, run_bot
from .store import read_events, read_status


async def supervised(cfg, logger, duration) -> None:
    task = asyncio.create_task(run_bot(cfg, logger, duration))
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signum, task.cancel)
        except (NotImplementedError, RuntimeError):
            pass  # Windows: asyncio.run handles Ctrl+C.
    try:
        await task
    except asyncio.CancelledError:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Breakout paper bot. Live trading is disabled.")
    parser.add_argument("--config", default="config/paper.toml")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate", help="Validate configuration offline")
    run = sub.add_parser("run", help="Public WebSocket + paper ledger; no real orders")
    run.add_argument("--duration", type=float, help="Optional bounded run, seconds")
    sub.add_parser("status", help="Read paper account without starting the bot")
    sub.add_parser("health", help="Exit 0 if heartbeat and public data stream are recent")
    export = sub.add_parser("export", help="Export immutable ledger events as CSV")
    export.add_argument("--output", type=Path, required=True)
    demo = sub.add_parser("make-demo", help="Write synthetic 1m test data, no network")
    demo.add_argument("--output", type=Path, default=Path("data/demo.csv"))
    replay_cmd = sub.add_parser("replay", help="Offline replay of contiguous 1m OHLCV CSV")
    replay_cmd.add_argument("--csv", type=Path, required=True)
    replay_cmd.add_argument("--state", type=Path, required=True)
    approval_demo = sub.add_parser(
        "demo-approval", help="Offline automatic policy decision and virtual trade, no network"
    )
    approval_demo.add_argument("--state", type=Path, required=True)
    approval_demo.add_argument("--report", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "make-demo":
            if args.output.exists():
                raise ValueError("Demo file already exists; choose a new output")
            make_demo(args.output)
            print(f"Synthetic demo data: {args.output}")
            return
        cfg = load_config(args.config)
        if args.command == "validate":
            result = {
                "valid": True,
                "mode": "paper",
                "profile": cfg.profile,
                "virtual_balance": cfg.initial_balance,
                "live_execution": "unavailable",
                "external_entry_block": cfg.external.block_new_entries,
            }
        elif args.command == "health":
            sys.exit(0 if check_health(cfg) else 1)
        elif args.command == "status":
            result = read_status(cfg.state_path)
        elif args.command == "replay":
            result = replay(cfg, args.csv, args.state)
        elif args.command == "demo-approval":
            if args.report is not None and args.report.exists():
                raise ValueError("Report already exists; choose a new output path")
            if args.report is not None and args.report.resolve() in {
                args.state.resolve(),
                cfg.state_path.resolve(),
            }:
                raise ValueError("Report and account ledger paths must differ")
            result = run_approval_demo(cfg, args.state)
            if args.report is not None:
                args.report.parent.mkdir(parents=True, exist_ok=True)
                args.report.write_text(
                    json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"
                )
        elif args.command == "export":
            if args.output.exists():
                raise ValueError("Output exists; choose a new export path")
            events = read_events(cfg.state_path)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["timestamp_ms", "type", "event_json"])
                for stamp, event in events:
                    writer.writerow([stamp, event.get("type", ""), json.dumps(event)])
            result = {"events_exported": len(events), "output": str(args.output)}
        else:
            if args.duration is not None and not 0 < args.duration < 31_536_000:
                raise ValueError("duration must be positive and less than one year")
            asyncio.run(supervised(cfg, setup_logging(cfg.log_dir), args.duration))
            return
        print(json.dumps(jsonable(result), indent=2, ensure_ascii=False))
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        pass
