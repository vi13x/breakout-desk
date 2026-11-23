"""Exchange UI service with synthetic quotes, paper controller and Walt transport."""

import copy
import json
import threading
from types import SimpleNamespace

import pytest
from test_live_exchange import ExchangeClient, put_position
from test_live_execution import TOKEN, writes

from walt_breakout.exchange_service import ExchangeService, millis
from walt_breakout.live_execution import LiveExecution
from walt_breakout.models import Position, Quote, dec


class Clock:
    def __init__(self):
        self.now = millis()

    def __call__(self):
        return self.now


class PaperController:
    def __init__(self, cfg):
        self.cfg = cfg
        self.previews, self.opens, self.position_previews, self.position_confirms = [], [], [], []
        self.position = Position(
            "SOL",
            "long",
            dec(".01"),
            dec("100.01"),
            dec(98),
            dec(106),
            dec("1.0001"),
            dec(".023"),
            1,
            1,
            dec(".00090009"),
            "synthetic-paper",
        )
        self.expected = {
            "side": "long",
            "opened_ms": 1,
            "signal_key": "synthetic-paper",
            "quantity": ".01",
            "stop": "98",
            "target": "106",
            "risk": ".023",
        }

    def get_snapshot(self):
        return {"profile": "isolated", "account": {"equity": "5"}, "health": {"connected": True}}

    def _config(self, profile):
        return self.cfg

    def preview_ticket(self, *args):
        self.previews.append(copy.deepcopy(args))
        return copy.deepcopy(self.position)

    def open_ticket(self, *args):
        self.opens.append(copy.deepcopy(args))
        return {"ok": True, "paper_open": True}

    def preview_position_action(self, action, symbol, quote, stop, target):
        self.position_previews.append((action, symbol, quote, stop, target))
        return {
            "kind": action,
            "symbol": symbol,
            "side": "long",
            "amount": "1",
            "quantity": ".01",
            "reference": "100",
            "stop": stop or "98",
            "target": target or "106",
            "estimated_risk": ".02",
            "expected_position": copy.deepcopy(self.expected),
        }

    def confirm_position_action(self, *args):
        self.position_confirms.append(copy.deepcopy(args))
        return {"ok": True, "action": args[0]}


@pytest.fixture
def desk(cfg, tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr("walt_breakout.live_execution.millis", clock)
    client = ExchangeClient()
    live = LiveExecution(client, tmp_path, cfg)
    live.enable("ВКЛЮЧИТЬ WALT")
    controller = PaperController(cfg)
    quotes = {"calls": [], "override": None, "before": lambda: None}

    def quote_provider(signal, config):
        quotes["calls"].append(signal.symbol)
        quotes["before"]()
        return quotes["override"] or Quote(signal.symbol, clock(), dec("99.995"), dec("100.005"))

    service = ExchangeService(controller, live, quote_provider=quote_provider, clock_ms=clock)
    try:
        yield SimpleNamespace(
            service=service,
            live=live,
            client=client,
            controller=controller,
            clock=clock,
            quotes=quotes,
        )
    finally:
        service.clear()
        live.shutdown()


def values(mode="paper", action="open", **patch):
    return {
        "mode": mode,
        "action": action,
        "symbol": "SOL" if mode == "paper" else "ETH",
        "side": "long",
        "stop": "98",
        "target": "106",
        **patch,
    }


@pytest.mark.parametrize("mode", ["paper", "walt"])
def test_preview_never_fills_and_confirm_is_explicit_single_use(desk, mode):
    preview = desk.service.preview(values(mode))
    assert preview["mode"] == mode and preview["kind"] == "open"
    assert not desk.controller.opens and not writes(desk.client)
    assert TOKEN not in json.dumps(preview)
    if mode == "walt":
        broker_id = next(iter(desk.live._pending))
        assert preview["id"] != broker_id
        assert broker_id not in json.dumps(preview)
    else:
        signal = desk.controller.previews[0][0]
        assert signal.manual_only and signal.strategy == "manual_ticket"
        assert preview["quantity"] == ".01" or dec(preview["quantity"]) == dec(".01")
    assert desk.service.confirm(preview["id"])["ok"]
    with pytest.raises(ValueError, match="использован"):
        desk.service.confirm(preview["id"])
    assert len(desk.controller.opens) == (mode == "paper")
    assert len(writes(desk.client)) == (mode == "walt")


def test_walt_confirmation_passes_the_private_ticket_approval_only(desk, monkeypatch):
    preview = desk.service.preview(values("walt"))
    broker_id = next(iter(desk.live._pending))
    calls = []
    monkeypatch.setattr(
        desk.live, "execute", lambda *args, **kwargs: calls.append((args, kwargs)) or {"ok": True}
    )
    assert desk.service.confirm(preview["id"])["ok"]
    assert calls == [((broker_id,), {"ticket_approval": True})]
    assert not desk.live._pending


@pytest.mark.parametrize("mode", ["paper", "walt"])
@pytest.mark.parametrize("action", ["close", "protect"])
def test_position_preview_normalizes_kind_and_preserves_private_fingerprint(desk, mode, action):
    if mode == "walt":
        put_position(desk.client)
    requested = values(mode, action, stop="99" if action == "protect" else "98")
    preview = desk.service.preview(requested)
    assert preview["mode"] == mode and preview["kind"] == action
    assert "expected_position" not in preview
    assert not desk.controller.position_confirms and not writes(desk.client)
    assert desk.service.confirm(preview["id"])["ok"]
    if mode == "paper":
        call = desk.controller.position_confirms[0]
        assert call[0] == action and call[1] == "SOL"
        assert call[4] == desk.controller.expected
    else:
        assert len(writes(desk.client)) == 1


def test_user_amount_and_decimal_comma_are_normalized_for_paper(desk):
    preview = desk.service.preview(values(amount="0,50", stop="98,1"))
    assert preview["mode"] == "paper"
    signal, quote, amount = desk.controller.previews[0]
    assert amount == "0.50" and signal.stop == dec("98.1")
    desk.service.confirm(preview["id"])
    assert desk.controller.opens[0][4] == "0.50"


@pytest.mark.parametrize(
    "patch",
    [
        {"mode": "spot"},
        {"action": "limit"},
        {"symbol": "ETH/USDT"},
        {"symbol": ""},
        {"side": "buy"},
        {"amount": True},
        {"amount": "-1"},
        {"stop": "NaN"},
        {"target": "1e3"},
        {"amount": "0"},
        {"amount": "1;delete"},
        {"leverage": 100},
    ],
)
def test_invalid_ticket_shape_never_reaches_an_executor(desk, patch):
    before = len(desk.client.calls)
    with pytest.raises(ValueError):
        desk.service.preview(values(**patch))
    assert len(desk.client.calls) == before and not desk.controller.previews
    assert not desk.controller.opens


def test_unconfigured_paper_symbol_and_wrong_quote_are_rejected(desk):
    with pytest.raises(ValueError, match="Для этого рынка"):
        desk.service.preview(values(symbol="UNKNOWN"))
    desk.quotes["override"] = Quote("ETH", desk.clock(), dec(100), dec(100))
    with pytest.raises(ValueError, match="не соответствует"):
        desk.service.preview(values())


@pytest.mark.parametrize("delta", [-5001, 3001])
def test_stale_or_future_paper_quote_cannot_preview(desk, delta):
    desk.quotes["override"] = Quote("SOL", desk.clock() + delta, dec(100), dec(100))
    with pytest.raises(ValueError, match="устарела"):
        desk.service.preview(values())
    assert not desk.controller.previews


@pytest.mark.parametrize("mode", ["paper", "walt"])
@pytest.mark.parametrize("reason", ["cancel", "expire", "clear"])
def test_cancel_expiry_and_generation_clear_invalidate_one_time_handles(desk, mode, reason):
    preview = desk.service.preview(values(mode))
    if reason == "cancel":
        assert desk.service.cancel(preview["id"])["ok"]
    elif reason == "expire":
        desk.clock.now = preview["expires_ms"] + 1
    else:
        desk.service.clear()
    with pytest.raises(ValueError):
        desk.service.confirm(preview["id"])
    assert not desk.controller.opens and not writes(desk.client)
    assert not desk.live._pending


def test_one_pending_ticket_blocks_another_until_cancelled(desk):
    first = desk.service.preview(values())
    with pytest.raises(ValueError, match="предыдущую"):
        desk.service.preview(values("walt"))
    desk.service.cancel(first["id"])
    assert desk.service.preview(values("walt"))["mode"] == "walt"


def test_paper_cannot_preview_or_confirm_after_walt_auto_mode_change(desk):
    desk.live._automatic = True
    with pytest.raises(ValueError, match="остановите"):
        desk.service.preview(values())
    desk.live._automatic = False
    preview = desk.service.preview(values())
    desk.live._automatic = True
    with pytest.raises(ValueError, match="Режим исполнения изменился"):
        desk.service.confirm(preview["id"])
    assert not desk.controller.opens


def test_slow_confirm_quote_does_not_extend_preview_deadline(desk):
    preview = desk.service.preview(values())
    desk.quotes["before"] = lambda: setattr(desk.clock, "now", preview["expires_ms"] + 1)
    with pytest.raises(ValueError, match="истёк"):
        desk.service.confirm(preview["id"])
    assert not desk.controller.opens
    with pytest.raises(ValueError, match="использован"):
        desk.service.confirm(preview["id"])


def test_slow_preview_quote_does_not_mint_a_late_handle(desk):
    desk.quotes["before"] = lambda: setattr(desk.clock, "now", desk.clock() + 30_001)
    with pytest.raises(ValueError, match="истёк"):
        desk.service.preview(values())
    assert not desk.service._pending and not desk.controller.opens


def test_clear_during_slow_walt_preview_cancels_broker_token(desk, monkeypatch):
    original = desk.live.prepare_open

    def cleared(*args, **kwargs):
        prepared = original(*args, **kwargs)
        desk.service.clear()
        return prepared

    monkeypatch.setattr(desk.live, "prepare_open", cleared)
    with pytest.raises(ValueError, match="отменена"):
        desk.service.preview(values("walt"))
    assert not desk.service._pending and not desk.live._pending
    assert not writes(desk.client)


def test_snapshot_and_clear_do_not_wait_for_network_operation_lock(desk):
    entered, release = threading.Event(), threading.Event()

    def blocked():
        entered.set()
        assert release.wait(3)

    desk.quotes["before"] = blocked
    outcomes = []

    def preview():
        try:
            desk.service.preview(values())
        except ValueError as exc:
            outcomes.append(str(exc))

    thread = threading.Thread(target=preview)
    thread.start()
    assert entered.wait(2)
    try:
        assert desk.service.snapshot({}, {}, {})["busy"] is True
        before = len(desk.client.calls)
        with pytest.raises(ValueError, match="выполняется"):
            desk.service.preview(values("walt"))
        assert len(desk.client.calls) == before
        desk.service.clear()
        assert not desk.service._pending
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and len(outcomes) == 1
    assert not desk.service._pending and not desk.controller.opens


def test_clear_during_paper_confirm_quote_prevents_queued_mutation(desk):
    preview = desk.service.preview(values())
    desk.quotes["before"] = desk.service.clear
    with pytest.raises(ValueError, match="отменена"):
        desk.service.confirm(preview["id"])
    assert not desk.controller.opens


def test_snapshot_is_read_only_and_indicative_pnl_names_the_source(desk):
    bot = {
        "account": {
            "positions": {
                "SOL": {
                    "symbol": "SOL",
                    "side": "long",
                    "entry": "100",
                    "quantity": ".1",
                    "margin": "10",
                    "stop": "98",
                    "target": "106",
                }
            }
        },
        "health": {"automatic_entries_paused": True},
    }
    live = {
        "account": {
            "positions": [
                {
                    "contract_base_asset": "ETH",
                    "side": "short",
                    "avg_entry_price": "100",
                    "value_base": ".2",
                    "margin_quote": "20",
                    "leverage": 1,
                    "auto_close": {
                        "stop_loss": {"trigger_price_quote": "102"},
                        "take_profit": {"trigger_price_quote": "95"},
                    },
                }
            ]
        }
    }
    market = {
        "tickers": {
            symbol: {"price": "101", "updated_ms": desk.clock()} for symbol in ("SOL", "ETH")
        }
    }
    before = copy.deepcopy((bot, live, market))
    calls = len(desk.client.calls)
    result = desk.service.snapshot(bot, live, market)
    assert (bot, live, market) == before and len(desk.client.calls) == calls
    assert result["positions"]["paper"][0]["pnl_estimate"] == ".1" or dec(
        result["positions"]["paper"][0]["pnl_estimate"]
    ) == dec(".1")
    assert dec(result["positions"]["walt"][0]["pnl_estimate"]) == dec("-.2")
    assert result["positions"]["walt"][0]["pnl_source"] == "Hyperliquid"
    assert result["analysis_only"] is True
    assert result["capabilities"] == {"market_orders": True, "limit_orders": False, "leverage": 1}


@pytest.mark.parametrize(
    "ticker,stale",
    [
        ({}, False),
        ({"price": "100", "updated_ms": -1}, False),
        ({"price": "NaN", "updated_ms": "now"}, False),
        ({"price": "100", "updated_ms": "future"}, False),
        ({"price": "100", "updated_ms": "now"}, True),
    ],
)
def test_missing_stale_future_or_invalid_pnl_stays_unknown(desk, ticker, stale):
    ticker = dict(ticker)
    if ticker.get("updated_ms") == "now":
        ticker["updated_ms"] = desk.clock()
    elif ticker.get("updated_ms") == "future":
        ticker["updated_ms"] = desk.clock() + 1
    bot = {
        "account": {
            "positions": {
                "SOL": {"symbol": "SOL", "side": "long", "entry": "100", "quantity": ".1"}
            }
        }
    }
    result = desk.service.snapshot(bot, {}, {"tickers": {"SOL": ticker}, "stale": stale})
    assert result["positions"]["paper"][0]["pnl_estimate"] is None
    assert result["positions"]["paper"][0]["pnl_source"] is None


def test_orders_accept_contract_zero_cache_and_filter_private_fields(desk):
    desk.client.orders = [
        {
            "id": "order-1",
            "status": "filled",
            "contract_id": 0,
            "confirmationToken": "private",
            "access_token": "private",
        }
    ]
    first = desk.service.orders("ETH")
    call = [args for name, args in desk.client.calls if name == "perps_list_orders"][-1]
    assert call == {"contractId": 0, "limit": 50}
    assert first["orders"] == [{"id": "order-1", "status": "filled", "contract_id": 0}]
    calls = len(desk.client.calls)
    cached = desk.service.orders("ETH")
    assert cached == first and len(desk.client.calls) == calls
    cached["orders"][0]["id"] = "changed"
    assert desk.service.snapshot({}, {}, {})["orders"]["ETH"]["rows"][0]["id"] == "order-1"
    desk.clock.now += 2_001
    desk.service.orders("ETH")
    assert len(desk.client.calls) == calls + 1


def test_order_rows_and_symbol_cache_are_bounded(desk):
    desk.client.orders = [{"id": str(i), "status": "filled"} for i in range(80)]
    for i in range(17):
        symbol = "T" + str(i)
        desk.live._contracts[symbol] = {"contract_id": i}
        rows = desk.service.orders(symbol)["orders"]
        assert len(rows) == 50
        desk.clock.now += 1
    snapshot = desk.service.snapshot({}, {}, {})
    assert len(snapshot["orders"]) == 16 and "T0" not in snapshot["orders"]
    assert "T16" in snapshot["orders"]


@pytest.mark.parametrize(
    "patch",
    [{"side": "buy"}, {"quantity": "0"}, {"quantity": "-1"}, {"entry": "0"}, {"entry": "NaN"}],
)
def test_malformed_position_values_never_produce_a_profit_estimate(desk, patch):
    row = {"symbol": "SOL", "side": "long", "entry": "100", "quantity": ".1", **patch}
    result = desk.service.snapshot(
        {"account": {"positions": {"SOL": row}}},
        {},
        {"tickers": {"SOL": {"price": "101", "updated_ms": desk.clock()}}},
    )
    assert result["positions"]["paper"][0]["pnl_estimate"] is None
    assert result["positions"]["paper"][0]["pnl_source"] is None


def test_order_fields_do_not_embed_nested_secrets_or_invalid_scalars(desk):
    desk.client.orders = [
        {
            "id": "order",
            "price": {"confirmationToken": "secret"},
            "error_code": [{"access_token": "secret"}],
            "leverage": True,
            "value_base": float("nan"),
            "status": "x" * 301,
        }
    ]
    result = desk.service.orders("ETH")
    assert result["orders"] == [{"id": "order"}]
    assert "secret" not in json.dumps(desk.service.snapshot({}, {}, {}))


def test_failed_preview_releases_busy_and_allows_a_new_owner_request(desk):
    def offline():
        raise OSError("synthetic transport failure")

    desk.quotes["before"] = offline
    with pytest.raises(OSError):
        desk.service.preview(values())
    assert desk.service.snapshot({}, {}, {})["busy"] is False
    desk.quotes["before"] = lambda: None
    assert desk.service.preview(values())["mode"] == "paper"


def test_uncertain_paper_confirmation_is_consumed_without_retry(desk, monkeypatch):
    preview = desk.service.preview(values())
    attempts = []

    def unknown(*args):
        attempts.append(args)
        raise OSError("synthetic ambiguous reply")

    monkeypatch.setattr(desk.controller, "open_ticket", unknown)
    with pytest.raises(OSError):
        desk.service.confirm(preview["id"])
    with pytest.raises(ValueError, match="использован"):
        desk.service.confirm(preview["id"])
    assert len(attempts) == 1 and desk.service.snapshot({}, {}, {})["busy"] is False


def test_uncertain_walt_execution_halts_and_consumes_the_wrapper_handle(desk):
    preview = desk.service.preview(values("walt"))
    desk.client.fail_execute = True
    with pytest.raises(ValueError, match="неясен") as caught:
        desk.service.confirm(preview["id"])
    assert TOKEN not in str(caught.value)
    assert desk.live.snapshot()["uncertain"] and not desk.live.snapshot()["enabled"]
    with pytest.raises(ValueError, match="использован"):
        desk.service.confirm(preview["id"])
    assert len(writes(desk.client)) == 1


@pytest.mark.parametrize("field", ["mode", "action", "side"])
@pytest.mark.parametrize("value", [[], {}, False, None])
def test_structured_invalid_inputs_return_validation_error_before_any_io(desk, field, value):
    before = copy.deepcopy(desk.client.calls)
    with pytest.raises(ValueError):
        desk.service.preview(values(**{field: value}))
    assert desk.client.calls == before and not desk.quotes["calls"]
    assert not desk.service._pending and not desk.controller.previews


@pytest.mark.parametrize("auto", [None, {"stop_loss": None, "take_profit": None}])
def test_snapshot_keeps_unprotected_positions_visible_when_legs_are_null(desk, auto):
    position = {
        "contract_base_asset": "ETH",
        "side": "long",
        "value_base": ".01",
        "avg_entry_price": "100",
        "margin_quote": "1",
        "auto_close": auto,
    }
    snapshot = desk.service.snapshot({}, {"account": {"positions": [position]}}, {})
    row = snapshot["positions"]["walt"][0]
    assert row["symbol"] == "ETH" and row["stop"] is row["target"] is None
    assert row["pnl_estimate"] is None
