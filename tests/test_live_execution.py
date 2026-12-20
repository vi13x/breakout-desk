import copy
import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from walt_breakout.config import load_config
from walt_breakout.live_execution import LiveBlocked, LiveExecution, millis, plan_open
from walt_breakout.models import dec

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "private-server-confirmation-token"


def contract():
    return {
        "base_asset": "ETH",
        "contract_id": 0,
        "venue_status": "active",
        "is_active": True,
        "taker_fee_pct": "0.0001",
        "price_slippage": "0.0001",
        "step_size": "0.001",
        "min_size_base": "0.001",
        "min_size_quote": "1",
        "max_size_quote": "25000",
        "funding_rate_hourly": "0.00001",
    }


class Client:
    def __init__(self):
        self.calls = []
        self.balance = "5"
        self.positions = []
        self.price = "100"
        self.fail_execute = False
        self.trade = True
        self.orders = []

    def snapshot(self):
        return {"connected": True, "trading_scope": self.trade, "status": "connected"}

    def call(self, name, args=None):
        self.calls.append((name, copy.deepcopy(args)))
        if name == "balance_get":
            return {"accounts": [{"currency": "USDT", "balance_available": self.balance}]}
        if name == "perps_list_positions":
            return {"positions": self.positions}
        if name == "perps_list_contracts":
            return {"contracts": [contract()]}
        if name == "perps_latest_rate":
            return {"rate": self.price}
        if name == "perps_list_orders":
            return {"orders": self.orders}
        if name == "perps_readiness":
            return {"ok": True, "issues": []}
        if name.startswith("perps_prepare_"):
            return {
                "ok": True,
                "confirmationToken": TOKEN,
                "expiresAt": millis() + 80000,
                "warnings": ["echo " + TOKEN],
                "risk": {"confirmationToken": TOKEN},
            }
        if name == "perps_execute_operation":
            if self.fail_execute:
                raise OSError("ambiguous timeout " + TOKEN)
            return {"ok": True, "order": {"id": "order-1"}}
        if name == "perps_get_order":
            return {"order": {"id": "order-1", "status": "filled"}}
        raise AssertionError(name)


@pytest.fixture
def live(tmp_path):
    cfg = load_config(ROOT / "config/paper.toml")
    client = Client()
    service = LiveExecution(client, tmp_path, cfg)
    yield service, client
    service.shutdown()


def writes(client):
    return [c for c in client.calls if c[0] == "perps_execute_operation"]


def test_latest_rate_uses_numeric_contract_id(live):
    service, client = live
    service._contracts = {"ETH": contract()}
    assert service._latest_rate("ETH")["rate"] == client.price
    call = [c for c in client.calls if c[0] == "perps_latest_rate"][-1]
    assert call[1] == {"contractId": 0}


def test_manual_idea_cannot_be_executed_by_generic_or_automatic_lane(live):
    service, client = live
    service.enable("ВКЛЮЧИТЬ WALT")
    preview = service.prepare_open(
        "ETH",
        "long",
        "98",
        "106",
        manual_only=True,
        idea_id="idea",
        manual_deadline_ms=millis() + 15_000,
        manual_validator=lambda: None,
    )
    assert preview["manual_only"] and not writes(client)
    service._automatic = True  # No worker/thread/service is started by this test.
    for options in (
        {},
        {"automatic": True, "policy_generation": service._generation},
        {"automatic": True, "policy_generation": service._generation, "manual_approval": True},
    ):
        with pytest.raises(LiveBlocked, match="нажатию"):
            service.execute(preview["id"], **options)
        assert preview["id"] in service._pending and not writes(client)
    service._automatic = False
    assert service.execute(preview["id"], manual_approval=True)["ok"]
    with pytest.raises(LiveBlocked):
        service.execute(preview["id"], manual_approval=True)
    assert len(writes(client)) == 1


def test_manual_only_event_never_enters_live_queue(live):
    service, client = live
    service._automatic = True
    event = {
        "type": "signal",
        "source_ready": True,
        "filters_enabled": True,
        "setup_blockers": [],
        "signal": {"symbol": "ETH", "manual_only": True},
    }
    service.on_signal(event)
    service.on_signal({**event, "type": "manual_candidate"})
    assert service._signals.empty() and not client.calls


def decision_signal():
    return {
        "symbol": "ETH",
        "side": "long",
        "interval": "1m",
        "end_ms": millis(),
        "reference": "100",
        "stop": "98",
        "target": "106",
        "level": "99",
        "atr": "1",
        "strategy": "breakout",
        "manual_only": False,
    }


def test_automatic_queue_preserves_only_the_original_allowed_decision_context(live):
    service, client = live
    service._automatic = True
    signal = decision_signal()
    event = {
        "type": "signal",
        "setup_blockers": [],
        "filters_enabled": True,
        "source_ready": True,
        "signal": {**signal, "access_token": "hidden-secret"},
        "decision_context": {
            "schema_version": 1,
            "captured_ms": signal["end_ms"],
            "parameters": {"lookback": 37, "client_secret": "hidden-secret"},
            "quote": {"bid": "99.99", "ask": "100.01"},
            "authorization": "hidden-secret",
        },
    }
    service.on_signal(event)
    _, queued = service._signals.get_nowait()
    metadata = queued["_decision_metadata"]
    assert metadata["decision_context"]["parameters"]["lookback"] == 37
    assert "hidden-secret" not in json.dumps(metadata)
    event["decision_context"]["parameters"]["lookback"] = 12
    assert metadata["decision_context"]["parameters"]["lookback"] == 37
    assert not client.calls


def test_decision_metadata_changes_neither_prepared_order_arguments_nor_risk(live):
    service, client = live
    service.enable("ВКЛЮЧИТЬ WALT")
    baseline = service.prepare_open("ETH", "long", "98", "106")
    service.cancel(baseline["id"])
    captured = decision_signal()
    preview = service.prepare_open(
        "ETH",
        "long",
        "98",
        "106",
        decision_metadata={
            "signal": captured,
            "amount": "9999",
            "decision_context": {
                "schema_version": 1,
                "captured_ms": captured["end_ms"],
                "parameters": {"lookback": 37},
                "access_token": "hidden-secret",
            },
        },
    )
    calls = [args for name, args in client.calls if name == "perps_prepare_order_place"]
    assert len(calls) == 2 and calls[0] == calls[1]
    assert preview["amount"] == baseline["amount"]
    assert preview["signal_key"].startswith("ETH:1m:")
    assert preview["decision_context"]["parameters"]["lookback"] == 37
    assert "hidden-secret" not in json.dumps(preview)
    assert not writes(client)


@pytest.mark.parametrize("change", [{"symbol": "BTC"}, {"side": "short"}, {"stop": "97"}])
def test_unrelated_decision_metadata_is_not_linked_to_the_actual_order(live, change):
    service, client = live
    service.enable("ВКЛЮЧИТЬ WALT")
    preview = service.prepare_open(
        "ETH", "long", "98", "106", decision_metadata={"signal": {**decision_signal(), **change}}
    )
    assert "signal_key" not in preview and "decision_context" not in preview
    assert preview["symbol"] == "ETH" and preview["side"] == "long"
    assert not writes(client)


def test_automatic_signal_deadline_survives_slow_final_reads(live, monkeypatch):
    service, client = live
    clock = [millis()]
    monkeypatch.setattr("walt_breakout.live_execution.millis", lambda: clock[0])
    service.enable("ВКЛЮЧИТЬ WALT")
    deadline = clock[0] + 15_000
    preview = service.prepare_open("ETH", "long", "98", "106", signal_deadline_ms=deadline)
    assert preview["expires_ms"] == deadline
    original = client.call

    def slow_final_rate(name, args=None):
        if name == "perps_latest_rate":
            clock[0] = deadline + 1
        return original(name, args)

    client.call = slow_final_rate
    service._automatic = True
    with pytest.raises(LiveBlocked, match="истёк"):
        service.execute(preview["id"], automatic=True, policy_generation=service._generation)
    assert not writes(client)
    assert service.snapshot()["history"][0]["state"] == "expired"


def test_live_uses_saved_capital_and_separate_manual_risk(live):
    service, client = live
    r = replace(
        service.config.risk,
        capital_limit=dec("20"),
        max_notional_pct=dec(".95"),
        manual_per_trade_pct=dec(".01"),
        total_risk_pct=dec(".02"),
    )
    service.config = replace(service.config, risk=r)
    client.balance = "20"
    service.enable("ВКЛЮЧИТЬ WALT")
    automatic = service.prepare_open("ETH", "long", "98", "106")
    service.cancel(automatic["id"])
    manual = service.prepare_open(
        "ETH",
        "long",
        "98",
        "106",
        manual_only=True,
        manual_deadline_ms=millis() + 15_000,
        manual_validator=lambda: None,
    )
    assert dec(manual["estimated_risk"]) > dec(automatic["estimated_risk"])
    assert dec(manual["estimated_risk"]) <= dec(".2")
    assert dec(automatic["risk_budget"]) == dec(".1")
    assert dec(manual["risk_budget"]) == dec(".2")
    assert service.snapshot()["capital_limit"] == "20"
    assert not writes(client)


def test_connection_enable_preview_never_execute_and_token_never_public(live):
    service, client = live
    assert not client.calls
    service.enable("ВКЛЮЧИТЬ WALT")
    preview = service.prepare_open("ETH", "long", "98", "106")
    assert preview["amount"] and not writes(client)
    assert TOKEN not in json.dumps(preview)
    assert TOKEN not in json.dumps(service.snapshot())
    with service._db() as db:
        assert TOKEN not in str(list(db.execute("SELECT summary FROM actions")))
    assert (
        next(c[1] for c in client.calls if c[0] == "perps_prepare_order_place")["contractId"] == 0
    )


def test_execute_once_then_reconcile_filled_order(live):
    service, client = live
    service.enable("ВКЛЮЧИТЬ WALT")
    p = service.prepare_open("ETH", "long", "98", "106")
    assert service.execute(p["id"])["ok"]
    with pytest.raises(LiveBlocked):
        service.execute(p["id"])
    assert len(writes(client)) == 1
    assert service.snapshot()["history"][0]["state"] == "confirmed"


@pytest.mark.parametrize("response", ["order-1", 17, {"id": "order-1"}])
def test_direct_order_id_is_reconciled_after_execute(live, response):
    service, client = live
    original = client.call

    def execute_result(name, args=None):
        if name == "perps_execute_operation":
            client.calls.append((name, args))
            return response
        return original(name, args)

    client.call = execute_result
    service.enable("ВКЛЮЧИТЬ WALT")
    preview = service.prepare_open("ETH", "long", "98", "106")
    assert service.execute(preview["id"])["ok"]
    assert len(writes(client)) == 1
    assert service.snapshot()["history"][0]["state"] == "confirmed"


def test_timeout_halts_all_writes_and_survives_restart(live):
    service, client = live
    service.enable("ВКЛЮЧИТЬ WALT")
    p = service.prepare_open("ETH", "long", "98", "106")
    client.fail_execute = True
    with pytest.raises(LiveBlocked, match="неясен"):
        service.execute(p["id"])
    assert len(writes(client)) == 1
    assert service.snapshot()["uncertain"] and not service.snapshot()["enabled"]
    restored = LiveExecution(client, service.path.parent, service.config)
    with pytest.raises(LiveBlocked):
        restored.enable("ВКЛЮЧИТЬ WALT")
    assert len(writes(client)) == 1


@pytest.mark.parametrize("kind", ["cancel", "expire", "price", "balance", "position", "stop"])
def test_changes_after_preview_block_execution(live, kind):
    service, client = live
    service.enable("ВКЛЮЧИТЬ WALT")
    p = service.prepare_open("ETH", "long", "98", "106")
    if kind == "cancel":
        service.cancel(p["id"])
    elif kind == "expire":
        service._pending[p["id"]]["public"]["expires_ms"] = 0
    elif kind == "price":
        client.price = "110"
    elif kind == "balance":
        client.balance = "0.1"
    elif kind == "position":
        client.positions = [{"contract_id": 2}]
    else:
        service.disable()
    with pytest.raises(LiveBlocked):
        service.execute(p["id"])
    assert not writes(client)


def test_two_usdt_cannot_round_up_to_minimum(live):
    service, client = live
    client.balance = "2"
    service.enable("ВКЛЮЧИТЬ WALT")
    with pytest.raises(LiveBlocked, match="Минимум"):
        service.prepare_open("ETH", "long", "98", "106")
    assert not any(name.startswith("perps_prepare_") for name, _ in client.calls)
    assert not writes(client)
    assert "0.8" in service.snapshot()["entry_blocker"]


def test_second_copy_cannot_arm_the_same_ledger(live):
    service, client = live
    service.enable("ВКЛЮЧИТЬ WALT")
    second = LiveExecution(client, service.path.parent, service.config)
    with pytest.raises(LiveBlocked, match="другая копия"):
        second.enable("ВКЛЮЧИТЬ WALT")
    assert not writes(client)


def test_stop_during_arming_cannot_reenable_after_refresh(live):
    service, client = live
    original = client.call

    def cancel_during_read(name, args=None):
        if name == "balance_get":
            service.disable()
        return original(name, args)

    client.call = cancel_during_read
    with pytest.raises(LiveBlocked, match="отменено"):
        service.enable("ВКЛЮЧИТЬ WALT")
    assert not service.snapshot()["enabled"] and not writes(client)


def test_real_loss_streak_is_persistent_and_blocks_next_entry(live):
    service, client = live
    service.enable("ВКЛЮЧИТЬ WALT")
    state = service._limits(dec("5"))
    for entries, balance in [(1, "4.99"), (2, "4.98")]:
        state["entries"] = entries
        with service._db() as db:
            db.execute("UPDATE limits SET payload=? WHERE id=1", (json.dumps(state),))
        client.balance = balance
        service.refresh()
        state = service._limits(dec(balance))
    assert state["losses"] == 2
    with pytest.raises(LiveBlocked, match="последовательных"):
        service.prepare_open("ETH", "long", "98", "106")
    assert not writes(client)


@pytest.mark.parametrize("kind", ["time", "unprotected", "foreign", "late_manual"])
def test_time_exit_and_protection_only_apply_to_owned_positions(live, monkeypatch, kind):
    service, client = live
    monkeypatch.setattr(service, "start_monitor", lambda: None)
    service.enable_automatic()
    old = millis() - 61 * 60_000
    service._record(
        "owned",
        "confirmed",
        {
            "kind": "open",
            "symbol": "ETH",
            "contract_id": 0,
            "side": "long",
            "estimated_risk": "0.005",
        },
    )
    with service._db() as db:
        db.execute("UPDATE actions SET created_ms=? WHERE id='owned'", (old,))
    position = {
        "contract_id": 3 if kind == "foreign" else 0,
        "contract_base_asset": "ETH",
        "side": "long",
        "value_base": "0.01",
        "margin_quote": "1",
        "created_at": datetime.fromtimestamp(
            (millis() if kind == "late_manual" else old) / 1000, UTC
        ).isoformat(),
        "auto_close": {}
        if kind == "unprotected"
        else {
            "stop_loss": {"trigger_price_quote": "98"},
            "take_profit": {"trigger_price_quote": "106"},
        },
    }
    client.positions = [position]
    service.refresh()
    service._manage_positions()
    if kind == "time":
        assert len(writes(client)) == 1
        assert any(n == "perps_prepare_position_close" for n, _ in client.calls)
        service._manage_positions()
        assert len(writes(client)) == 1  # Do not resubmit while position readback lags.
    elif kind == "unprotected":
        assert not service.snapshot()["automatic"] and not writes(client)
    else:
        assert service.snapshot()["automatic"] and not writes(client)


def test_plan_open_enforces_minimum_position_quote(live):
    service, _ = live
    risk = replace(service.config.risk, min_position_quote=dec("1.2"))
    plan = plan_open(contract(), "long", "100", "98", "106", "5", risk)
    assert dec(plan["amount"]) >= dec("1.2")


def test_actual_slippage_fees_and_side_are_applied_conservatively(live):
    service, _ = live
    c = contract()
    c["price_slippage"] = "0.01"
    with pytest.raises(LiveBlocked):
        plan_open(c, "long", "100", "98", "106", "5", service.config.risk)
    with pytest.raises(LiveBlocked):
        plan_open(c, "short", "100", "98", "106", "5", service.config.risk)


def test_crv_short_screenshot_explains_target_crossed_by_slippage_without_preview(live):
    service, client = live
    c = {**contract(), "base_asset": "CRV", "price_slippage": "0.01"}
    with pytest.raises(LiveBlocked) as caught:
        plan_open(c, "short", ".20179", ".2024821", ".2000596", "5", service.config.risk)
    reason = str(caught.value)
    assert "проскальзывание в расчёте 1%" in reason
    assert "расчётный вход 0.1997721" in reason
    assert "TP 0.2000596" in reason and "TP < вход < SL" in reason
    assert "подтверждение недоступно" in reason
    assert not client.calls


def test_pending_order_and_readonly_scope_block_before_preview(live):
    service, client = live
    client.trade = False
    with pytest.raises(LiveBlocked):
        service.enable("ВКЛЮЧИТЬ WALT")
    client.trade = True
    service.enable("ВКЛЮЧИТЬ WALT")
    client.orders = [{"status": "processing"}]
    with pytest.raises(LiveBlocked):
        service.prepare_open("ETH", "long", "98", "106")
    assert not writes(client)


def test_daily_count_and_cooldown_are_persistent(live):
    service, client = live
    service.enable("ВКЛЮЧИТЬ WALT")
    p = service.prepare_open("ETH", "long", "98", "106")
    service.execute(p["id"])
    service.disable()
    service.enable("ВКЛЮЧИТЬ WALT")
    with pytest.raises(LiveBlocked, match="Пауза"):
        service.prepare_open("ETH", "long", "98", "106")
    assert len(writes(client)) == 1


def test_automatic_requires_valid_filtered_fresh_source_and_stop(live):
    service, client = live
    service.enable_automatic()
    event = {
        "type": "signal",
        "setup_blockers": [],
        "filters_enabled": True,
        "source_ready": True,
        "signal": {
            "symbol": "ETH",
            "side": "long",
            "interval": "5m",
            "end_ms": millis(),
            "reference": "100",
            "stop": "98",
            "target": "106",
        },
    }
    for field, bad in [
        ("filters_enabled", False),
        ("source_ready", False),
        ("setup_blockers", ["advanced_chop"]),
    ]:
        rejected = {**event, field: bad}
        service.on_signal(rejected)
    assert service._signals.empty()
    service.on_signal(event)
    service.on_signal(event)
    deadline = time.monotonic() + 3
    while not writes(client) and time.monotonic() < deadline:
        time.sleep(0.02)
    service.shutdown()
    assert len(writes(client)) == 1


def test_daily_loss_and_drawdown_cannot_be_cleared_by_rearming(live):
    service, client = live
    service.enable("ВКЛЮЧИТЬ WALT")
    service._limits(dec("5"))
    client.balance = "4.8"
    service.disable()
    service.enable("ВКЛЮЧИТЬ WALT")
    with pytest.raises(LiveBlocked, match="лимит"):
        service.prepare_open("ETH", "long", "98", "106")
    assert not writes(client)
