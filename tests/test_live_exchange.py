"""Walt ticket checks with a synthetic client; no external account or transport."""

import copy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_live_execution import Client, contract, writes

from walt_breakout.config import load_config
from walt_breakout.live_execution import LiveBlocked, LiveExecution, millis, plan_open
from walt_breakout.models import dec

ROOT = Path(__file__).resolve().parents[1]


class ExchangeClient(Client):
    def __init__(self):
        super().__init__()
        self.protection = None

    def call(self, name, args=None):
        result = super().call(name, args)
        if name == "perps_prepare_auto_close_set":
            self.protection = copy.deepcopy(args)
        if name == "perps_execute_operation" and self.protection:
            for position in self.positions:
                for request, leg in (("stopLoss", "stop_loss"), ("takeProfit", "take_profit")):
                    if request in self.protection:
                        position["auto_close"][leg] = {
                            "trigger_price_quote": self.protection[request]["priceQuote"]
                        }
            return {"order_ids": ["synthetic-protection"], "cancelled_order_ids": []}
        return result


@pytest.fixture
def exchange(tmp_path):
    cfg = load_config(ROOT / "config/paper.toml")
    client = ExchangeClient()
    service = LiveExecution(client, tmp_path, cfg)
    service.enable("ВКЛЮЧИТЬ WALT")
    try:
        yield service, client
    finally:
        service.shutdown()


def put_position(client, *, side="long", stop="98", target="106"):
    position = {
        "contract_id": 0,
        "contract_base_asset": "ETH",
        "created_at": datetime.fromtimestamp(millis() / 1000, UTC).isoformat(),
        "side": side,
        "leverage": 1,
        "value_base": "0.01",
        "avg_entry_price": "100",
        "margin_quote": "1",
        "funding_paid_quote": "0",
        "liquidation_price": "1" if side == "long" else "199",
        "auto_close": {
            "stop_loss": {"trigger_price_quote": stop},
            "take_profit": {"trigger_price_quote": target},
        },
    }
    client.positions = [position]
    client.balance = "4"
    return position


def ticket(service, kind="open", **kwargs):
    common = {"manual_ticket": True, "signal_deadline_ms": millis() + 30_000}
    common.update(kwargs)
    if kind == "open":
        return service.prepare_open("ETH", "long", "98", "106", **common)
    if kind == "close":
        return service.prepare_close("ETH", **common)
    return service.prepare_protection("ETH", "99", **common)


def test_quote_margin_is_reduce_only_with_base_size_and_cost_risk(exchange):
    service, client = exchange
    maximum = plan_open(contract(), "long", "100", "98", "106", "5", service.config.risk)
    smaller = plan_open(
        contract(),
        "long",
        "100",
        "98",
        "106",
        "5",
        service.config.risk,
        requested_amount="1.00",
    )
    assert dec(smaller["amount"]) == 1 < dec(maximum["amount"])
    assert dec(smaller["estimated_base"]) < dec(maximum["estimated_base"])
    assert dec(smaller["estimated_risk"]) < dec(maximum["estimated_risk"])
    preview = service.prepare_open(
        "ETH",
        "long",
        "98",
        "106",
        "1.00",
        manual_ticket=True,
        signal_deadline_ms=millis() + 30_000,
    )
    args = next(args for name, args in client.calls if name == "perps_prepare_order_place")
    assert dec(args["amount"]) == 1 and args["leverage"] == 1
    assert preview["manual_ticket"] and not writes(client)


@pytest.mark.parametrize("amount", ["10", "0", "-1", ".99", "1.001", "NaN", True])
def test_requested_margin_cannot_bypass_maximum_minimum_or_cent_step(exchange, amount):
    service, client = exchange
    with pytest.raises(ValueError):
        service.prepare_open("ETH", "long", "98", "106", amount, manual_ticket=True)
    assert not any(name.startswith("perps_prepare_") for name, _ in client.calls)
    assert not writes(client)


def test_ticket_uses_manual_risk_but_keeps_total_allocation(exchange):
    service, client = exchange
    service.config = replace(
        service.config,
        risk=replace(
            service.config.risk,
            capital_limit=dec(20),
            max_notional_pct=dec(".95"),
            per_trade_pct=dec(".0025"),
            manual_per_trade_pct=dec(".01"),
        ),
    )
    client.balance = "20"
    automatic = service.prepare_open("ETH", "long", "98", "106")
    service.cancel(automatic["id"])
    manual = ticket(service)
    assert dec(manual["risk_budget"]) == dec(".2")
    assert dec(automatic["risk_budget"]) == dec(".05")
    assert dec(manual["estimated_risk"]) > dec(automatic["estimated_risk"])
    assert dec(manual["estimated_risk"]) <= 20 * service.config.risk.total_risk_pct
    assert not writes(client)


@pytest.mark.parametrize("kind", ["open", "close", "protect"])
def test_generic_and_automatic_execute_cannot_consume_manual_ticket(exchange, kind):
    service, client = exchange
    if kind != "open":
        put_position(client)
    preview = ticket(service, kind)
    service._automatic = True
    attempts = [
        {},
        {"manual_approval": True},
        {"automatic": True, "policy_generation": service._generation},
        {"automatic": True, "policy_generation": service._generation, "ticket_approval": True},
    ]
    for options in attempts:
        with pytest.raises(LiveBlocked, match="отдельном предпросмотре"):
            service.execute(preview["id"], **options)
        assert preview["id"] in service._pending
        assert not writes(client)
    service._automatic = False
    assert service.execute(preview["id"], ticket_approval=True)["ok"]
    with pytest.raises(LiveBlocked):
        service.execute(preview["id"], ticket_approval=True)
    assert len(writes(client)) == 1


@pytest.mark.parametrize("kind", ["open", "close", "protect"])
def test_stop_after_preview_cancels_ticket_without_execute(exchange, kind):
    service, client = exchange
    if kind != "open":
        put_position(client)
    preview = ticket(service, kind)
    service.disable()
    with pytest.raises(LiveBlocked):
        service.execute(preview["id"], ticket_approval=True)
    assert not writes(client)


@pytest.mark.parametrize("event", ["stop", "expiry"])
def test_final_read_cannot_outlive_ticket_permission(exchange, monkeypatch, event):
    service, client = exchange
    clock = [millis()]
    monkeypatch.setattr("walt_breakout.live_execution.millis", lambda: clock[0])
    deadline = clock[0] + 30_000
    preview = ticket(service, signal_deadline_ms=deadline)
    assert preview["expires_ms"] == deadline
    original = client.call

    def interrupt(name, args=None):
        result = original(name, args)
        if name == "perps_latest_rate":
            if event == "stop":
                service.disable()
            else:
                clock[0] = deadline + 1
        return result

    client.call = interrupt
    with pytest.raises(LiveBlocked):
        service.execute(preview["id"], ticket_approval=True)
    assert not writes(client)


@pytest.mark.parametrize("side", ["long", "short"])
def test_protection_tightens_risk_and_preserves_omitted_leg(exchange, side):
    service, client = exchange
    old_stop, target, new_stop = ("98", "106", "99") if side == "long" else ("102", "94", "101")
    position = put_position(client, side=side, stop=old_stop, target=target)
    preview = service.prepare_protection("ETH", new_stop, manual_ticket=True)
    args = next(args for name, args in client.calls if name == "perps_prepare_auto_close_set")
    assert "takeProfit" not in args
    assert args["stopLoss"] == {"action": "set", "priceQuote": new_stop}
    assert dec(preview["estimated_risk"]) < dec(preview["risk_budget"])
    assert preview["target"] == target
    assert position["auto_close"]["stop_loss"]["trigger_price_quote"] == old_stop
    assert not writes(client)
    service.execute(preview["id"], ticket_approval=True)
    assert position["auto_close"]["stop_loss"]["trigger_price_quote"] == new_stop
    assert position["auto_close"]["take_profit"]["trigger_price_quote"] == target
    assert service.snapshot()["history"][0]["state"] == "confirmed"


@pytest.mark.parametrize(
    ("stop", "target"), [("97", None), ("101", None), (None, "100.01"), ("0", None), (None, None)]
)
def test_protection_rejects_wider_stop_wrong_side_or_bad_reward(exchange, stop, target):
    service, client = exchange
    put_position(client)
    with pytest.raises(ValueError):
        service.prepare_protection("ETH", stop, target, manual_ticket=True)
    assert not any(name == "perps_prepare_auto_close_set" for name, _ in client.calls)
    assert not writes(client)


def test_target_only_change_preserves_current_stop(exchange):
    service, client = exchange
    put_position(client)
    preview = service.prepare_protection("ETH", target="108", manual_ticket=True)
    args = next(args for name, args in client.calls if name == "perps_prepare_auto_close_set")
    assert "stopLoss" not in args and preview["stop"] == "98"
    assert args["takeProfit"] == {"action": "set", "priceQuote": "108"}


@pytest.mark.parametrize("changed", ["created_at", "side", "value_base", "stop", "target"])
def test_protection_confirm_rechecks_position_and_both_existing_legs(exchange, changed):
    service, client = exchange
    position = put_position(client)
    preview = ticket(service, "protect")
    if changed == "created_at":
        position[changed] = datetime.fromtimestamp((millis() + 1_000) / 1000, UTC).isoformat()
    elif changed == "side":
        position[changed] = "short"
    elif changed == "value_base":
        position[changed] = ".005"
    else:
        leg = "stop_loss" if changed == "stop" else "take_profit"
        position["auto_close"][leg]["trigger_price_quote"] = "99" if changed == "stop" else "108"
    with pytest.raises(LiveBlocked, match="изменил"):
        service.execute(preview["id"], ticket_approval=True)
    assert not writes(client)


def test_protection_rechecks_price_at_confirm(exchange):
    service, client = exchange
    put_position(client)
    preview = ticket(service, "protect")
    client.price = "98"
    with pytest.raises(LiveBlocked, match="сторон"):
        service.execute(preview["id"], ticket_approval=True)
    assert not writes(client)


def test_ticket_close_rejects_a_changed_quantity(exchange):
    service, client = exchange
    position = put_position(client)
    preview = ticket(service, "close")
    position["value_base"] = ".005"
    with pytest.raises(LiveBlocked, match="изменилась"):
        service.execute(preview["id"], ticket_approval=True)
    assert not writes(client)


@pytest.mark.parametrize("kind", ["open", "close", "protect"])
def test_stop_then_rearm_during_preview_cannot_revive_its_old_generation(exchange, kind):
    service, client = exchange
    if kind != "open":
        put_position(client)
    original = client.call
    interrupted = False

    def rearm(name, args=None):
        nonlocal interrupted
        result = original(name, args)
        if name.startswith("perps_prepare_") and not interrupted:
            interrupted = True
            service.disable()
            service.enable("ВКЛЮЧИТЬ WALT")
        return result

    client.call = rearm
    with pytest.raises(LiveBlocked):
        ticket(service, kind)
    assert not service._pending and not writes(client)
    assert service.snapshot()["enabled"] is True


def test_stop_then_rearm_during_confirm_cannot_revive_consumed_ticket(exchange):
    service, client = exchange
    preview = ticket(service)
    original = client.call
    interrupted = False

    def rearm(name, args=None):
        nonlocal interrupted
        result = original(name, args)
        if name == "perps_latest_rate" and not interrupted:
            interrupted = True
            service.disable()
            service.enable("ВКЛЮЧИТЬ WALT")
        return result

    client.call = rearm
    with pytest.raises(LiveBlocked, match="отключены"):
        service.execute(preview["id"], ticket_approval=True)
    assert not writes(client) and service.snapshot()["enabled"] is True


def test_manual_ticket_flag_is_rejected_before_the_automatic_queue(exchange):
    service, client = exchange
    service._automatic = True
    service.on_signal(
        {
            "type": "signal",
            "source_ready": True,
            "filters_enabled": True,
            "setup_blockers": [],
            "signal": {"symbol": "ETH", "manual_ticket": True, "manual_only": False},
        }
    )
    assert service._signals.empty() and not writes(client)
