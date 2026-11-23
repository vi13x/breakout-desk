"""Offline demonstration of an automatic policy decision for VIRTUAL orders only.

There is no connector, model API, credential handling, confirmation-token handling,
or execution-adapter injection here. This is not a reproduction of Walt consent.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from .adapters.paper import PaperBroker
from .config import Config
from .models import Account, Quote, Signal, dec, jsonable
from .risk import roll_day, size_position, update_limits
from .store import Store

DEMO_TIME_MS = 1_767_225_600_000


def run_approval_demo(config: Config, state_path: Path) -> dict:
    if state_path.resolve() == config.state_path.resolve():
        raise ValueError("Use a separate demo ledger, not the configured paper account")
    if state_path.exists():
        raise ValueError("Demo ledger already exists; choose a new state path")
    if "SOL" not in config.symbols:
        raise ValueError("The synthetic demo requires SOL in the paper configuration")

    cfg = replace(config, state_path=state_path, telegram_enabled=False)
    account = Account(cfg.initial_balance, cfg.initial_balance, cfg.initial_balance)
    roll_day(account, DEMO_TIME_MS)
    quote = Quote("SOL", DEMO_TIME_MS, dec("99.995"), dec("100.005"))
    signal = Signal(
        "SOL",
        "long",
        "1m",
        DEMO_TIME_MS,
        dec("100"),
        dec("98"),
        dec("105"),
        dec("99"),
        dec("1.3"),
    )
    account.marks["SOL"] = quote.mid
    position, reason = size_position(account, cfg, signal, quote, DEMO_TIME_MS)
    events = [
        jsonable(
            {
                "type": "paper_preview",
                "mode": "paper",
                "synthetic_data": True,
                "signal": signal,
                "position": position,
                "risk_rejection": reason,
            }
        )
    ]

    # This is a local simulation decision, never a message attributed to the user.
    events.append(
        {
            "type": "paper_automatic_policy_decision",
            "approved": position is not None,
            "decision_source": "local_paper_risk_rules",
            "user_confirmation": False,
            "reason": reason or "within_virtual_account_limits",
        }
    )
    broker = PaperBroker(cfg)
    if position is not None:
        events.append(broker.open_position(account, position))
        exit_quote = Quote("SOL", DEMO_TIME_MS + 60_000, dec("105.50"), dec("105.51"))
        closed = broker.on_quote(account, exit_quote, DEMO_TIME_MS + 60_000)
        if closed is None:
            raise RuntimeError("Synthetic exit did not close the virtual position")
        events.append(closed)
        update_limits(account, cfg)

    store = Store(state_path, cfg.state_identity + ":offline-approval-demo", account)
    try:
        store.commit(account, DEMO_TIME_MS + 60_000, events, signal.key)
    finally:
        store.close()

    return jsonable(
        {
            "mode": "paper",
            "synthetic_data": True,
            "network_used": False,
            "real_orders": 0,
            "llm_used": False,
            "telegram_used": False,
            "initial_virtual_balance": cfg.initial_balance,
            "final_virtual_cash": account.cash,
            "approved": position is not None,
            "rejection_reason": reason,
            "virtual_opens": sum(e["type"] == "paper_open" for e in events),
            "virtual_closes": sum(e["type"] == "paper_close" for e in events),
            "remaining_virtual_positions": len(account.positions),
            "ledger": str(state_path),
            "events": events,
            "notice": "Offline paper demo; no Walt confirmation or real order routing.",
        }
    )
