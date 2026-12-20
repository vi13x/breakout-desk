"""Synthetic multi-position portfolio limits; no network or credentials."""

import copy
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from walt_breakout.config import load_config
from walt_breakout.live_execution import LiveBlocked, LiveExecution, millis, plan_open
from walt_breakout.models import dec

ROOT = Path(__file__).resolve().parents[1]


def contract(symbol, ident):
    return {
        "base_asset": symbol,
        "contract_id": ident,
        "venue_status": "active",
        "is_active": True,
        "taker_fee_pct": "0.00001",
        "price_slippage": "0.00001",
        "funding_rate_hourly": "0.00001",
        "step_size": "0.000001",
        "min_size_base": "0.000001",
        "min_size_quote": "0.1",
        "max_size_quote": "25000",
    }


class PortfolioClient:
    def __init__(self):
        self.calls = []
        self.balance = "5"
        self.positions = []
        self.closed = []
        self.prices = {"ETH": "100", "SOL": "100", "BTC": "100"}
        self.contracts = [contract("ETH", 0), contract("SOL", 2), contract("BTC", 1)]
        self.execute_count = 0

    def snapshot(self):
        return {"connected": True, "trading_scope": True, "status": "connected"}

    def call(self, name, args=None):
        args = args or {}
        self.calls.append((name, copy.deepcopy(args)))
        if name == "balance_get":
            return {"accounts": [{"currency": "USDT", "balance_available": self.balance}]}
        if name == "perps_list_contracts":
            return {"contracts": copy.deepcopy(self.contracts)}
        if name == "perps_list_positions":
            rows = self.closed if args.get("statuses") == ["closed"] else self.positions
            return {
                "positions": [
                    copy.deepcopy(p)
                    for p in rows
                    if ("contractId" not in args or p["contract_id"] == args["contractId"])
                ]
            }
        if name == "perps_latest_rate":
            if "contractId" in args:
                symbol = next(
                    (
                        c["base_asset"]
                        for c in self.contracts
                        if c["contract_id"] == args["contractId"]
                    ),
                    "ETH",
                )
            else:
                symbol = args["marketId"].removesuffix("-USD-PERP")
            return {"rate": self.prices[symbol]}
        if name == "perps_list_orders":
            return {"orders": []}
        if name.startswith("perps_prepare_"):
            return {
                "ok": True,
                "confirmationToken": "synthetic-preview",
                "expiresAt": millis() + 80_000,
                "risk": {},
                "warnings": [],
            }
        if name == "perps_execute_operation":
            self.execute_count += 1
            return {"order_id": "synthetic-order-" + str(self.execute_count)}
        if name == "perps_get_order":
            return {"order": {"id": args["orderId"], "status": "filled"}}
        raise AssertionError(name)


@pytest.fixture
def portfolio(tmp_path):
    cfg = load_config(ROOT / "config/paper.toml")
    cfg = replace(cfg, risk=replace(cfg.risk, max_positions=2))
    client = PortfolioClient()
    service = LiveExecution(client, tmp_path, cfg)
    service.enable("ВКЛЮЧИТЬ WALT")
    yield service, client
    service.shutdown()


def own_position(service, client, symbol="ETH", *, quantity="0.002", stop="98", risk="0.005"):
    c = next(c for c in client.contracts if c["base_asset"] == symbol)
    created = datetime.fromtimestamp(millis() / 1000, UTC).isoformat()
    position = {
        "contract_id": c["contract_id"],
        "contract_base_asset": symbol,
        "side": "long",
        "leverage": 1,
        "created_at": created,
        "value_base": quantity,
        "avg_entry_price": "100",
        "margin_quote": str(dec(quantity) * 100),
        "auto_close": {
            "stop_loss": {"trigger_price_quote": stop},
            "take_profit": {"trigger_price_quote": "106"},
        },
    }
    service._record(
        "opened-" + symbol,
        "confirmed",
        {
            "kind": "open",
            "symbol": symbol,
            "side": "long",
            "contract_id": c["contract_id"],
            "estimated_risk": risk,
            "order_id": "previous-" + symbol,
        },
    )
    client.positions.append(position)
    client.balance = str(dec(client.balance) - dec(position["margin_quote"]))
    service.refresh()
    return position


def test_second_contract_fits_portfolio_without_treating_margin_as_drawdown(portfolio):
    service, client = portfolio
    own_position(service, client)
    available = service._portfolio("SOL", read_prices=True)
    assert available["capital"] == dec("5")
    assert available["notional_left"] == dec("1.8")
    assert available["risk_left"] == dec("0.045")
    preview = service.prepare_open("SOL", "long", "98", "106")
    assert dec(preview["amount"]) >= dec("0.1")
    assert dec(preview["estimated_risk"]) <= available["risk_left"]
    assert dec(preview["estimated_base"]) * dec("100.001") <= available["notional_left"]
    assert client.execute_count == 0


def test_configured_count_rejects_third_but_does_not_change_protection(portfolio):
    service, client = portfolio
    own_position(service, client, quantity="0.001", risk="0.003")
    own_position(service, client, "SOL", quantity="0.001", risk="0.003")
    original = copy.deepcopy(client.positions)
    with pytest.raises(LiveBlocked, match="лимит открытых позиций"):
        service.prepare_open("BTC", "long", "98", "106")
    assert client.positions == original and client.execute_count == 0


def test_eth_zero_contract_id_cannot_be_opened_twice(portfolio):
    service, client = portfolio
    own_position(service, client)
    assert client.positions[0]["contract_id"] == 0
    with pytest.raises(LiveBlocked, match="этому контракту"):
        service.prepare_open("ETH", "short", "102", "94")
    assert client.execute_count == 0


@pytest.mark.parametrize("constraint", ["notional", "risk", "cash"])
def test_total_budget_is_shared_by_all_positions(portfolio, constraint):
    service, client = portfolio
    if constraint == "notional":
        own_position(service, client, quantity="0.021")
    elif constraint == "risk":
        own_position(service, client, quantity="0.005", stop="89", risk="0.005")
    else:
        own_position(service, client)
        client.balance = "0.4"
    before = sum(name == "perps_prepare_order_place" for name, _ in client.calls)
    with pytest.raises(LiveBlocked):
        service.prepare_open("SOL", "long", "98", "106")
    assert sum(name == "perps_prepare_order_place" for name, _ in client.calls) == before
    assert client.execute_count == 0


@pytest.mark.parametrize("drift", ["limit", "stop", "quantity", "free_balance"])
def test_portfolio_is_checked_again_immediately_before_execute(portfolio, drift):
    service, client = portfolio
    position = own_position(service, client)
    preview = service.prepare_open("SOL", "long", "98", "106")
    if drift == "limit":
        service.config = replace(service.config, risk=replace(service.config.risk, max_positions=1))
    elif drift == "stop":
        position["auto_close"]["stop_loss"]["trigger_price_quote"] = "70"
    elif drift == "quantity":
        position["value_base"] = "0.021"
    else:
        client.balance = "0.4"
    with pytest.raises(LiveBlocked):
        service.execute(preview["id"])
    assert client.execute_count == 0


@pytest.mark.parametrize("unknown", ["foreign", "unprotected", "leverage"])
def test_unverified_existing_exposure_prevents_new_order(portfolio, unknown):
    service, client = portfolio
    position = own_position(service, client)
    if unknown == "foreign":
        position["created_at"] = "2020-01-01T00:00:00+00:00"
    elif unknown == "unprotected":
        position["auto_close"] = {}
    else:
        position["leverage"] = 2
    with pytest.raises(LiveBlocked):
        service.prepare_open("SOL", "long", "98", "106")
    assert client.execute_count == 0


def test_filled_open_without_position_readback_keeps_reservation_after_cooldown(portfolio):
    service, client = portfolio
    preview = service.prepare_open("ETH", "long", "98", "106")
    assert service.execute(preview["id"])["ok"]
    assert service.snapshot()["history"][0]["state"] == "confirmed"
    with service._db() as db:
        state = json.loads(db.execute("SELECT payload FROM limits WHERE id=1").fetchone()[0])
        state["next_entry_ms"] = 0
        db.execute("UPDATE limits SET payload=? WHERE id=1", (json.dumps(state),))
    with pytest.raises(LiveBlocked, match="сверено"):
        service.prepare_open("SOL", "long", "98", "106")
    assert client.execute_count == 1
    assert any(
        name == "perps_list_positions" and args.get("statuses") == ["closed"]
        for name, args in client.calls
    )


def test_overlapping_closed_positions_are_counted_separately_once_and_persist(portfolio):
    service, client = portfolio
    own_position(service, client)
    own_position(service, client, "SOL")
    client.closed = copy.deepcopy(client.positions)
    client.positions = []
    client.balance = "5"
    service.refresh()
    service.refresh()
    with service._db() as db:
        state = json.loads(db.execute("SELECT payload FROM limits WHERE id=1").fetchone()[0])
    assert state["losses"] == 2 and state["unverified_closes"] == 2
    assert service._open_records() == []
    service.shutdown()
    restored = LiveExecution(client, service.path.parent, service.config)
    try:
        restored.enable("ВКЛЮЧИТЬ WALT")
        with pytest.raises(LiveBlocked, match="последовательных"):
            restored.prepare_open("BTC", "long", "98", "106")
        with restored._db() as db:
            saved = json.loads(db.execute("SELECT payload FROM limits WHERE id=1").fetchone()[0])
        assert saved["losses"] == 2 and saved["unverified_closes"] == 2
        assert client.execute_count == 0
    finally:
        restored.shutdown()


def test_default_one_position_limit_remains_enforced(portfolio):
    service, client = portfolio
    service.config = replace(service.config, risk=replace(service.config.risk, max_positions=1))
    own_position(service, client)
    with pytest.raises(LiveBlocked, match="лимит открытых позиций: 1"):
        service.prepare_open("SOL", "long", "98", "106")
    assert client.execute_count == 0


def test_sizing_never_uses_another_positions_reserved_budget(portfolio):
    service, client = portfolio
    own_position(service, client)
    book = service._portfolio("SOL", read_prices=True)
    book.update(risk_left=dec("0.004"), notional_left=dec("0.5"))
    plan = plan_open(
        client.contracts[1],
        "long",
        "100",
        "98",
        "106",
        "4.8",
        replace(service.config.risk, min_position_quote=dec("0")),
        **book,
    )
    assert dec(plan["estimated_risk"]) <= book["risk_left"]
    assert dec(plan["estimated_base"]) * dec("100.001") <= book["notional_left"]


def test_risk_of_two_existing_positions_is_added_before_a_third_plan(portfolio):
    service, client = portfolio
    service.config = replace(service.config, risk=replace(service.config.risk, max_positions=3))
    own_position(service, client, quantity="0.001", risk="0.0249")
    own_position(service, client, "SOL", quantity="0.001", risk="0.0249")
    book = service._portfolio("BTC", read_prices=True)
    assert book["risk_left"] == dec("0.0002")
    assert book["notional_left"] > 0
    with pytest.raises(LiveBlocked, match="Минимум"):
        service.prepare_open("BTC", "long", "98", "106")
    assert client.execute_count == 0


@pytest.mark.parametrize("mark,expected", [("101", "3"), ("99", "2.998")])
def test_unrealized_profit_is_not_credited_but_loss_reduces_capital(portfolio, mark, expected):
    service, client = portfolio
    own_position(service, client)
    client.balance = "2.8"
    client.prices["ETH"] = mark
    service.refresh()
    assert service._portfolio("SOL", read_prices=True)["capital"] == dec(expected)


def test_second_entry_uses_only_remaining_daily_loss_budget(portfolio):
    service, client = portfolio
    service._limits(dec("5"))
    own_position(service, client)
    client.balance = "4.71"  # Plus existing margin0.2 => capital4.91, daily cutoff4.90.
    service.refresh()
    book = service._portfolio("SOL", read_prices=True)
    assert book["capital"] == dec("4.91")
    assert book["risk_left"] == dec("0.005")  # Remaining0.01 less existing risk0.005.
    service.config = replace(
        service.config, risk=replace(service.config.risk, min_position_quote=dec("0"))
    )
    preview = service.prepare_open("SOL", "long", "98", "106")
    assert dec("0") < dec(preview["estimated_risk"]) <= dec("0.005")
    assert dec(preview["estimated_risk"]) + dec("0.005") <= dec("0.01")
    assert client.execute_count == 0


def test_lowering_count_limit_preserves_positions_and_allows_manual_protective_close(portfolio):
    service, client = portfolio
    own_position(service, client)
    own_position(service, client, "SOL")
    original = copy.deepcopy(client.positions)
    service.config = replace(service.config, risk=replace(service.config.risk, max_positions=1))
    snapshot = service.snapshot()
    assert snapshot["account"]["positions"] == original
    assert len(snapshot["account"]["positions"]) == 2
    assert "лимит открытых позиций: 1" in snapshot["entry_blocker"]
    with pytest.raises(LiveBlocked, match="лимит открытых позиций: 1"):
        service.prepare_open("BTC", "long", "98", "106")
    preview = service.prepare_close("ETH")
    assert preview["kind"] == "close"
    assert client.positions == original and client.execute_count == 0
    assert ("perps_prepare_position_close", {"contractId": 0}) in client.calls


def test_balance_above_five_uses_consistent_account_equity_and_capped_trade_budget(portfolio):
    service, client = portfolio
    client.balance = "8"
    service.refresh()
    service._limits(dec("8"))
    book = service._portfolio("SOL", read_prices=True)
    assert book["capital"] == dec("8")
    assert book["notional_left"] == dec("2")
    service._open_limits(book["capital"])
    preview = service.prepare_open("SOL", "long", "98", "106")
    assert dec(preview["amount"]) <= dec("2")
    assert dec(preview["estimated_risk"]) <= dec("0.025")
    assert client.execute_count == 0


def test_stale_free_balance_cannot_credit_margin_or_create_false_peak(portfolio):
    service, client = portfolio
    service._limits(dec("5"))
    own_position(service, client)
    client.balance = "5"  # Balance endpoint has not yet deducted the observed margin0.2.
    service.refresh()
    book = service._portfolio("SOL", read_prices=True)
    assert book["capital"] == dec("5")
    service._open_limits(book["capital"])
    with service._db() as db:
        state = json.loads(db.execute("SELECT payload FROM limits WHERE id=1").fetchone()[0])
    assert dec(state["peak"]) == dec("5")


def test_missing_filled_position_does_not_count_reserved_margin_as_realized_loss(portfolio):
    service, client = portfolio
    p = service.prepare_open("ETH", "long", "98", "106")
    service.execute(p["id"])
    client.balance = "4.8"
    service.refresh()
    state = service._limits(dec("4.8"))
    assert state.get("losses", 0) == 0
    assert dec(state["last_flat_balance"]) == dec("5")
