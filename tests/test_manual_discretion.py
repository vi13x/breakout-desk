"""Explicit owner tickets may exceed strategy caps, but remain broker-bound approvals."""

import copy
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_live_execution import TOKEN, Client, writes
from test_live_portfolio import PortfolioClient, own_position

from walt_breakout.exchange_service import ExchangeService
from walt_breakout.live_execution import LiveBlocked, LiveExecution, millis
from walt_breakout.models import dec


def roi_intent():
    return {"mode": "margin_roi_percent", "stop_pct": "70", "target_pct": "10"}


def ticket(live, *, side="long", amount="1", **options):
    return live.prepare_open(
        "ETH",
        side,
        requested_amount=amount,
        manual_ticket=True,
        protection_intent=roi_intent(),
        signal_deadline_ms=millis() + 30_000,
        **options,
    )


def raw_ticket(**options):
    return {
        "mode": "walt",
        "action": "open",
        "symbol": "ETH",
        "side": "long",
        "amount": "1",
        "protection_mode": "margin_roi_percent",
        "stop_pct": "70",
        "target_pct": "10",
        **options,
    }


@pytest.fixture
def make_desk(cfg, tmp_path):
    services = []

    def make(*, client=None, manual_pct=".02", **risk):
        overrides = {
            "capital_limit": dec("5"),
            "per_trade_pct": dec(".02"),
            "manual_per_trade_pct": dec(manual_pct),
            "total_risk_pct": dec(".03"),
            **risk,
        }
        config = replace(cfg, risk=replace(cfg.risk, **overrides))
        client = client or Client()
        live = LiveExecution(client, tmp_path / f"isolated-{len(services)}", config)
        services.append(live)
        live.enable("ВКЛЮЧИТЬ WALT")
        exchange = ExchangeService(SimpleNamespace(), live)
        return SimpleNamespace(live=live, client=client, exchange=exchange)

    yield make
    for live in services:
        live.shutdown()


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("manual_pct", [".02", ".03"])
def test_explicit_one_quote_margin_accepts_70_sl_10_tp_without_changing_bot_config(
    make_desk,
    side,
    manual_pct,
):
    desk = make_desk(manual_pct=manual_pct)
    original = copy.deepcopy(desk.live.config)
    preview = ticket(desk.live, side=side)
    assert preview["manual_ticket"] and preview["manual_limits_override"] is True
    assert dec(preview["amount"]) == 1 and dec(preview["leverage"]) == 1
    assert dec(preview["estimated_risk"]) > dec(".65")
    assert dec(preview["estimated_risk"]) > 5 * dec(manual_pct)
    protection = preview["protection"]
    assert dec(protection["stop_gross_target"]) == dec("-.7")
    assert dec(protection["target_gross_target"]) == dec(".1")
    assert abs(dec(protection["stop_gross_pnl"]) - dec("-.7")) < dec("1e-20")
    assert abs(dec(protection["target_gross_pnl"]) - dec(".1")) < dec("1e-20")
    assert TOKEN not in json.dumps(preview) and not writes(desk.client)
    assert desk.live.execute(preview["id"], ticket_approval=True)["ok"]
    assert len(writes(desk.client)) == 1
    assert desk.live.config == original and not desk.live.snapshot()["automatic"]


def test_exchange_service_routes_the_explicit_owner_preview_and_single_use_confirmation(make_desk):
    desk = make_desk()
    preview = desk.exchange.preview(raw_ticket())
    assert dec(preview["amount"]) == 1 and preview["manual_limits_override"] is True
    assert dec(preview["protection"]["stop_gross_pnl"]) == dec("-.7")
    assert not writes(desk.client)
    assert desk.exchange.confirm(preview["id"])["ok"]
    with pytest.raises(ValueError):
        desk.exchange.confirm(preview["id"])
    assert len(writes(desk.client)) == 1


@pytest.mark.parametrize("lane", ["automatic", "automatic_explicit", "manual_auto_size", "idea"])
def test_only_explicit_terminal_ticket_overrides_strategy_risk_and_reward_ratio(make_desk, lane):
    desk = make_desk()
    options = {"protection_intent": roi_intent()}
    if lane != "manual_auto_size":
        options["requested_amount"] = "1"
    if lane == "manual_auto_size":
        options["manual_ticket"] = True
    elif lane == "idea":
        options.update(
            manual_only=True, manual_deadline_ms=millis() + 30_000, manual_validator=lambda: None
        )
    elif lane == "automatic":
        options.pop("requested_amount")
    with pytest.raises(ValueError):
        desk.live.prepare_open("ETH", "long", **options)
    assert not writes(desk.client)
    assert not any(name.startswith("perps_prepare_") for name, _ in desk.client.calls)


@pytest.mark.parametrize(
    "cap",
    [
        "daily_count",
        "daily_loss",
        "drawdown",
        "loss_streak",
        "cooldown",
        "notional",
        "reserve",
        "allocation",
        "total_risk",
    ],
)
def test_local_strategy_caps_do_not_block_manual_amount_at_preview_or_confirm(make_desk, cap):
    risk = {
        "notional": {"max_notional_pct": dec(".1")},
        "reserve": {"reserve_quote": dec("4.9")},
        "allocation": {"capital_limit": dec(".5")},
        "total_risk": {"total_risk_pct": dec(".0001")},
    }.get(cap, {})
    desk = make_desk(**risk)
    state = desk.live._limits(dec("5"))
    changes = {
        "daily_count": {"entries": desk.live.config.risk.max_entries_per_day},
        "daily_loss": {"day_start": "10"},
        "drawdown": {"peak": "10"},
        "loss_streak": {"losses": desk.live.config.risk.max_consecutive_losses},
        "cooldown": {"next_entry_ms": millis() + 60_000},
    }.get(cap, {})
    state.update(changes)
    with desk.live._db() as database:
        database.execute("UPDATE limits SET payload=? WHERE id=1", (json.dumps(state),))
    with pytest.raises(ValueError):
        desk.live.prepare_open("ETH", "long", "98", "106", requested_amount="1")
    with desk.live._db() as database:
        before_manual = json.loads(database.execute("SELECT payload FROM limits").fetchone()[0])
    preview = ticket(desk.live)
    assert dec(preview["amount"]) == 1 and not writes(desk.client)
    assert desk.live.execute(preview["id"], ticket_approval=True)["ok"]
    assert len(writes(desk.client)) == 1
    with desk.live._db() as database:
        after_manual = json.loads(database.execute("SELECT payload FROM limits").fetchone()[0])
    assert after_manual["entries"] == before_manual["entries"]
    assert after_manual["next_entry_ms"] == before_manual["next_entry_ms"]


@pytest.mark.parametrize("owned", [False, True])
def test_manual_ticket_may_exceed_bot_position_count_with_existing_wallet_exposure(
    make_desk, owned
):
    client = PortfolioClient()
    desk = make_desk(client=client, max_positions=1)
    own_position(desk.live, client, "SOL")
    if not owned:
        with desk.live._db() as database:
            database.execute("DELETE FROM actions")
    with pytest.raises(LiveBlocked):
        desk.live.prepare_open("ETH", "long", "98", "106")
    preview = ticket(desk.live)
    assert desk.live.execute(preview["id"], ticket_approval=True)["ok"]
    assert len(writes(client)) == 1


def test_manual_ticket_cannot_be_consumed_by_automatic_or_generic_execution(make_desk):
    desk = make_desk()
    preview = ticket(desk.live)
    desk.live._automatic = True  # Exercise admission only; no scheduler is started.
    for options in (
        {},
        {"manual_approval": True},
        {
            "automatic": True,
            "ticket_approval": True,
            "policy_generation": desk.live._generation,
        },
    ):
        with pytest.raises(LiveBlocked):
            desk.live.execute(preview["id"], **options)
        assert preview["id"] in desk.live._pending and not writes(desk.client)
    desk.live._automatic = False
    assert desk.live.execute(preview["id"], ticket_approval=True)["ok"]


def test_exchange_dto_cannot_supply_its_own_override_capability(make_desk):
    desk = make_desk()
    with pytest.raises(ValueError):
        desk.exchange.preview(raw_ticket(manual_limits_override=True))
    assert not writes(desk.client)


@pytest.mark.parametrize("constraint", ["balance", "minimum", "maximum", "inactive", "base_step"])
def test_manual_discretion_preserves_actual_funds_and_provider_contract_constraints(
    make_desk,
    constraint,
):
    desk = make_desk()
    if constraint == "balance":
        desk.client.balance = ".5"
    else:
        desk.live._contracts["ETH"].update(
            {
                "minimum": {"min_size_quote": "2"},
                "maximum": {"max_size_quote": ".5"},
                "inactive": {"is_active": False},
                "base_step": {"min_size_base": "1", "step_size": "1"},
            }[constraint]
        )
    with pytest.raises(ValueError):
        ticket(desk.live)
    assert not writes(desk.client)
    assert not any(name.startswith("perps_prepare_") for name, _ in desk.client.calls)


def test_actual_free_balance_is_checked_again_after_manual_preview(make_desk):
    desk = make_desk()
    preview = ticket(desk.live)
    desk.client.balance = ".5"
    with pytest.raises(ValueError):
        desk.live.execute(preview["id"], ticket_approval=True)
    assert not writes(desk.client)


def test_read_only_oauth_scope_cannot_prepare_an_explicit_manual_ticket(make_desk):
    desk = make_desk()
    desk.client.trade = False
    with pytest.raises(LiveBlocked):
        ticket(desk.live)
    assert not writes(desk.client)


@pytest.mark.parametrize("state", ["executing", "submitted", "uncertain"])
def test_unknown_earlier_operation_cannot_be_bypassed_by_manual_amount(make_desk, state):
    desk = make_desk()
    desk.live._record(
        "unknown-operation",
        state,
        {
            "kind": "close",
            "symbol": "ETH",
            "contract_id": 0,
        },
    )
    with pytest.raises(LiveBlocked):
        ticket(desk.live)
    assert not writes(desk.client)


def test_manual_execution_timeout_keeps_single_write_and_blocks_retry(make_desk):
    desk = make_desk()
    preview = ticket(desk.live)
    desk.client.fail_execute = True
    with pytest.raises(LiveBlocked, match="неясен"):
        desk.live.execute(preview["id"], ticket_approval=True)
    with pytest.raises(LiveBlocked):
        desk.live.execute(preview["id"], ticket_approval=True)
    assert len(writes(desk.client)) == 1 and desk.live.snapshot()["uncertain"]


def test_slow_account_read_still_blocks_explicit_manual_entry(make_desk, monkeypatch):
    desk = make_desk()
    clock = [millis()]
    monkeypatch.setattr("walt_breakout.live_execution.millis", lambda: clock[0])
    original = desk.client.call

    def slow_balance(name, arguments=None):
        result = original(name, arguments)
        if name == "balance_get":
            clock[0] += 6000
        return result

    monkeypatch.setattr(desk.client, "call", slow_balance)
    with pytest.raises(LiveBlocked, match="устарели|задержано"):
        ticket(desk.live)
    assert not writes(desk.client)


@pytest.mark.parametrize("side,stop,target", [("long", "30", "110"), ("short", "170", "90")])
def test_explicit_price_ticket_also_preserves_owners_size_and_low_reward_ratio(
    make_desk,
    side,
    stop,
    target,
):
    desk = make_desk()
    with pytest.raises(LiveBlocked):
        desk.live.prepare_open("ETH", side, stop, target, requested_amount="1")
    preview = desk.live.prepare_open(
        "ETH",
        side,
        stop,
        target,
        requested_amount="1",
        manual_ticket=True,
    )
    assert preview["manual_limits_override"] is True and dec(preview["amount"]) == 1
    assert dec(preview["stop"]) == dec(stop) and dec(preview["target"]) == dec(target)
    assert desk.live.execute(preview["id"], ticket_approval=True)["ok"]
    assert len(writes(desk.client)) == 1


def test_owner_amount_does_not_override_actual_broker_preview_rejection(make_desk, monkeypatch):
    desk = make_desk()
    original = desk.client.call

    def rejected_preview(name, arguments=None):
        result = original(name, arguments)
        return {"ok": False} if name == "perps_prepare_order_place" else result

    monkeypatch.setattr(desk.client, "call", rejected_preview)
    with pytest.raises(LiveBlocked):
        ticket(desk.live)
    assert not desk.live._pending and not writes(desk.client)


@pytest.mark.parametrize("state", ["executing", "submitted", "uncertain"])
def test_operation_becoming_unknown_after_preview_still_blocks_manual_confirmation(
    make_desk, state
):
    desk = make_desk()
    preview = ticket(desk.live)
    desk.live._record(
        "unknown-during-preview",
        state,
        {
            "kind": "close",
            "symbol": "ETH",
            "contract_id": 0,
        },
    )
    with pytest.raises(LiveBlocked):
        desk.live.execute(preview["id"], ticket_approval=True)
    assert not writes(desk.client)


def test_final_quote_read_cannot_make_account_stale_before_manual_confirmation(
    make_desk, monkeypatch
):
    desk = make_desk()
    preview = ticket(desk.live)
    clock = [millis()]
    monkeypatch.setattr("walt_breakout.live_execution.millis", lambda: clock[0])
    original = desk.client.call

    def slow_quote(name, arguments=None):
        result = original(name, arguments)
        if name == "perps_latest_rate":
            clock[0] += 6000
        return result

    monkeypatch.setattr(desk.client, "call", slow_quote)
    with pytest.raises(LiveBlocked, match="устарели|задержано"):
        desk.live.execute(preview["id"], ticket_approval=True)
    assert not writes(desk.client)


def test_explicit_manual_amount_still_requires_valid_policy_store(make_desk):
    desk = make_desk()
    desk.live._policy_validator = lambda: False
    with pytest.raises(LiveBlocked):
        ticket(desk.live)
    assert not writes(desk.client)


def test_manual_confirmation_rejects_account_currency_change(make_desk, monkeypatch):
    desk = make_desk()
    preview = ticket(desk.live)
    original = desk.client.call

    def different_currency(name, arguments=None):
        result = original(name, arguments)
        if name == "balance_get":
            return {"accounts": [{"currency": "USDC", "balance_available": "5"}]}
        return result

    monkeypatch.setattr(desk.client, "call", different_currency)
    with pytest.raises(ValueError):
        desk.live.execute(preview["id"], ticket_approval=True)
    assert not writes(desk.client)
