"""Gross margin ROI conversion, frozen approvals and strict risk sizing."""

import copy
import json

import pytest
from test_live_exchange import put_position
from test_live_execution import TOKEN, Client, contract, writes

from walt_breakout.engine import Engine
from walt_breakout.exchange_service import ExchangeService
from walt_breakout.live_execution import LiveExecution, millis
from walt_breakout.models import Account, Quote, dec, jsonable
from walt_breakout.protection_math import (
    convert_margin_roi,
    plan_margin_roi_open,
    protection_intent,
    validate_frozen_roi_open,
)
from walt_breakout.store import Store


def intent(stop="2", target="6"):
    return {"mode": "margin_roi_percent", "stop_pct": stop, "target_pct": target}


def dto(mode="walt", action="open", **values):
    return {
        "mode": mode,
        "action": action,
        "symbol": "ETH" if mode == "walt" else "SOL",
        "side": "long",
        "amount": "1.00",
        "protection_mode": "margin_roi_percent",
        "stop_pct": "2",
        "target_pct": "6",
        **values,
    }


@pytest.fixture
def venue(cfg, tmp_path):
    client = Client()
    service = LiveExecution(client, tmp_path / "live", cfg)
    service.enable("ВКЛЮЧИТЬ WALT")
    yield service, client
    service.shutdown()


@pytest.mark.parametrize("side,stop,target", [("long", "90", "115"), ("short", "110", "85")])
def test_gross_pnl_percent_uses_margin_not_available_balance_or_price_percent(side, stop, target):
    result = convert_margin_roi(side, "100", ".2", "20", intent("10", "15"), quote_currency="USDT")
    assert result["stop_price"] == stop and result["target_price"] == target
    assert result["stop_gross_pnl"] == "-2" and result["target_gross_pnl"] == "3"
    assert result["basis"] == "gross_pnl_on_committed_quote_margin"
    result = convert_margin_roi(side, "100", ".2", "10", intent("10", "15"))
    assert result["stop_gross_pnl"] == "-1" and result["target_gross_pnl"] == "1.5"


def test_cost_estimates_are_separate_from_exact_requested_gross_money():
    result = convert_margin_roi(
        "long",
        100,
        ".01",
        1,
        intent(),
        fee_rate=".001",
        slippage=".01",
        funding_hourly=".0001",
        hold_minutes=60,
    )
    assert result["stop_gross_pnl"] == "-0.02"
    assert result["target_gross_pnl"] == "0.06"
    assert dec(result["estimated_net_pnl_at_stop"]) < dec("-.02")
    assert dec(result["estimated_net_pnl_at_target"]) < dec(".06")
    assert dec(result["estimated_costs_at_target"]) > 0


@pytest.mark.parametrize("value", ["0", "-2", "NaN", "Infinity", "1e2", True, False, 2, "10001"])
def test_roi_percent_rejects_zero_nonfinite_boolean_or_noncanonical_types(value):
    with pytest.raises(ValueError):
        protection_intent(
            {"protection_mode": "margin_roi_percent", "stop_pct": value, "target_pct": "6"}
        )


@pytest.mark.parametrize(
    "raw",
    [
        {"protection_mode": "price", "stop_pct": "2"},
        {"protection_mode": "margin_roi_percent", "stop_pct": "2", "target_pct": "6", "stop": "98"},
        {"protection_mode": {}},
        {"protection_mode": "percentage"},
        {"protection_mode": "margin_roi_percent", "stop_pct": "2"},
    ],
)
def test_ambiguous_or_mixed_units_are_rejected(raw):
    with pytest.raises(ValueError):
        protection_intent(raw)


def test_partial_roi_preserves_the_other_price_leg_and_canonicalizes():
    result = convert_margin_roi(
        "long", 100, ".01", 1, intent("01.00", None), existing_stop=98, existing_target=106
    )
    assert result["stop_pct"] == "1" and result["target_pct"] is None
    assert result["stop_price"] == "99" and result["target_price"] == "106"


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("requested", [None, "1.00"])
def test_analytical_auto_size_and_requested_size_respect_all_existing_limits(cfg, side, requested):
    result = plan_margin_roi_open(
        contract(),
        side,
        100,
        5,
        cfg.risk,
        intent(),
        requested_amount=requested,
        quote_currency="USDT",
    )
    assert dec(result["estimated_risk"]) <= dec(".025")
    assert dec(result["amount"]) <= 2
    assert dec(result["estimated_base"]) % dec(contract()["step_size"]) == 0
    assert dec(result["protection"]["stop_gross_target"]) == -dec(result["amount"]) * dec(".02")
    assert dec(result["protection"]["target_gross_target"]) == dec(result["amount"]) * dec(".06")
    assert abs(dec(result["protection"]["stop_price_rounding_pnl_difference"])) < dec("1e-20")
    assert (
        validate_frozen_roi_open(contract(), side, 100, 5, cfg.risk, result, quote_currency="USDT")[
            "amount"
        ]
        == result["amount"]
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"min_size_quote": "10"},
        {"step_size": "1", "min_size_base": "1"},
        {"taker_fee_pct": ".9"},
        {"price_slippage": ".5"},
        {"venue_status": "paused"},
    ],
)
def test_roi_never_rounds_up_a_minimum_or_ignores_costs(cfg, changes):
    with pytest.raises(ValueError):
        plan_margin_roi_open({**contract(), **changes}, "long", 100, 5, cfg.risk, intent())


def test_tiny_capital_and_nonpositive_derived_prices_are_blocked(cfg):
    with pytest.raises(ValueError):
        plan_margin_roi_open(contract(), "long", 100, ".5", cfg.risk, intent())
    for side in ("long", "short"):
        with pytest.raises(ValueError, match="неположительной"):
            convert_margin_roi(side, 100, ".01", 1, intent("110", "110"))
    result = plan_margin_roi_open(contract(), "long", 100, 1000, cfg.risk, intent())
    assert dec(result["estimated_risk"]) <= dec(".025")  # Capital allocation remains five.


@pytest.mark.parametrize("side", ["long", "short"])
def test_walt_roi_preview_only_sends_frozen_price_levels_and_confirm_is_once(venue, side):
    service, client = venue
    desk = ExchangeService(None, service)
    preview = desk.preview(dto(side=side))
    assert preview["protection"]["margin"] == "1"
    assert preview["protection"]["estimated"] is True
    prepared = next(args for name, args in client.calls if name == "perps_prepare_order_place")
    assert prepared["autoClose"]["stopLoss"]["priceQuote"] == preview["stop"]
    assert prepared["autoClose"]["takeProfit"]["priceQuote"] == preview["target"]
    assert TOKEN not in json.dumps(preview)
    assert not writes(client)
    frozen = copy.deepcopy(preview["protection"])
    assert desk.confirm(preview["id"])["ok"]
    with pytest.raises(ValueError):
        desk.confirm(preview["id"])
    assert len(writes(client)) == 1
    assert preview["protection"] == frozen


def test_roi_quantity_drift_requires_new_preview_without_rebasing(venue):
    service, client = venue
    desk = ExchangeService(None, service)
    preview = desk.preview(dto(side="short"))
    client.price = "100.03"  # Within price-deviation allowance, across a qty-step boundary.
    with pytest.raises(ValueError, match="количество"):
        desk.confirm(preview["id"])
    assert not writes(client)


def test_walt_partial_roi_protection_uses_actual_position_and_preserves_other_leg(venue):
    service, client = venue
    put_position(client)
    desk = ExchangeService(None, service)
    preview = desk.preview(dto(action="protect", stop_pct="1", target_pct=None))
    conversion = preview["protection"]
    assert conversion["entry"] == "100" and conversion["quantity"] == "0.01"
    assert conversion["margin"] == "1" and conversion["estimated"] is False
    assert preview["stop"] == "99" and preview["target"] == "106"
    prepared = next(args for name, args in client.calls if name == "perps_prepare_auto_close_set")
    assert "stopLoss" in prepared and "takeProfit" not in prepared
    client.positions[0]["margin_quote"] = "1.1"
    with pytest.raises(ValueError, match="предпросмотр"):
        desk.confirm(preview["id"])
    assert not writes(client)


class PaperController:
    def __init__(self, engine, clock):
        self.engine, self.clock = engine, clock

    def _config(self, profile):
        return self.engine.config

    def get_snapshot(self):
        return {
            "profile": "isolated",
            "account": {
                **jsonable(self.engine.account),
                "equity": str(self.engine.account.equity()),
            },
        }

    def preview_ticket(self, signal, quote, amount=None):
        return self.engine.preview_ticket(signal, quote, self.clock(), amount, {"connected": True})

    def open_ticket(self, signal, quote, request_id, quantity, amount=None):
        return self.engine.open_ticket(
            signal, quote, self.clock(), request_id, quantity, amount, {"connected": True}
        )


@pytest.mark.parametrize("side", ["long", "short"])
def test_paper_roi_uses_the_actual_paper_margin_and_shared_risk_engine(venue, cfg, tmp_path, side):
    live, client = venue
    stamp = millis()
    account = Account(dec(5), dec(5), dec(5))
    store = Store(tmp_path / "paper.sqlite3", cfg.state_identity, account)
    try:
        engine = Engine(cfg, store)
        engine.ready = True
        controller = PaperController(engine, lambda: stamp)
        quote = Quote("SOL", stamp, dec("99.995"), dec("100.005"))
        desk = ExchangeService(
            controller, live, clock_ms=lambda: stamp, quote_provider=lambda signal, config: quote
        )
        preview = desk.preview(dto("paper", side=side, amount=None))
        assert not engine.account.positions
        roi = preview["protection"]
        assert dec(roi["stop_gross_pnl"]) == -dec(roi["margin"]) * dec(".02")
        assert dec(roi["target_gross_pnl"]) == dec(roi["margin"]) * dec(".06")
        desk.confirm(preview["id"])
        position = engine.account.positions["SOL"]
        assert position.stop == dec(preview["stop"])
        assert position.target == dec(preview["target"])
        assert position.quantity == dec(roi["quantity"])
        assert not writes(client)
    finally:
        store.close()
