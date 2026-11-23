"""Manual paper tickets and position controls, using an offline account and quotes."""

import copy
import threading
from dataclasses import replace

import pytest
import test_desktop_manual_dispatch as dispatch_tests
from conftest import AT

from walt_breakout.desktop_core import DesktopController
from walt_breakout.engine import Engine
from walt_breakout.models import Quote, dec
from walt_breakout.store import Store, read_events

HEALTH = {"connected": True}


@pytest.fixture
def lane(monkeypatch):
    yield from dispatch_tests.lane.__wrapped__(monkeypatch)


@pytest.fixture
def ticket(signal):
    return replace(signal, strategy="manual_ticket", manual_only=True)


@pytest.fixture
def engine(cfg, account):
    store = Store(cfg.state_path, cfg.state_identity, account)
    result = Engine(cfg, store)
    result.ready = True
    try:
        yield result
    finally:
        store.close()


def opened(engine, ticket, quote):
    position = engine.preview_ticket(ticket, quote, AT, health=HEALTH)
    engine.open_ticket(ticket, quote, AT, "open-one", position.quantity, health=HEALTH)
    return engine.account.positions[ticket.symbol]


def test_ticket_preview_is_read_only_without_history_or_ready(engine, ticket, quote):
    engine.ready = False
    before = copy.deepcopy(engine.account)
    position = engine.preview_ticket(ticket, quote, AT, health=HEALTH)
    assert position.quantity > 0 and position.risk <= dec(".025")
    assert engine.account == before and engine.store.load() == before
    assert read_events(engine.config.state_path) == []
    assert not engine.strategy.history


def test_ticket_open_is_atomic_once_and_restores_deduplication(engine, ticket, quote):
    position = engine.preview_ticket(ticket, quote, AT, health=HEALTH)
    result = engine.open_ticket(ticket, quote, AT, "owner-click", position.quantity, health=HEALTH)
    assert result["ok"] and result["manual_approved"]
    assert engine.account.day_entries == 1 and len(engine.account.positions) == 1
    assert engine.store.load() == engine.account
    events = read_events(engine.config.state_path)
    assert len(events) == 1 and events[0][1]["strategy"] == "manual_ticket"
    assert engine.store.seen("ticket-approved:owner-click")
    with pytest.raises(ValueError, match="использовано"):
        engine.open_ticket(ticket, quote, AT, "owner-click", position.quantity, health=HEALTH)
    assert read_events(engine.config.state_path) == events


@pytest.mark.parametrize("side", ["long", "short"])
def test_requested_margin_only_reduces_size_costs_and_risk(engine, ticket, quote, side):
    if side == "short":
        ticket = replace(ticket, side="short", stop=dec(102), target=dec(95))
    maximum = engine.preview_ticket(ticket, quote, AT, health=HEALTH)
    requested = maximum.margin / 2
    smaller = engine.preview_ticket(ticket, quote, AT, requested, health=HEALTH)
    assert 0 < smaller.quantity < maximum.quantity
    assert smaller.quantity % engine.config.markets["SOL"].qty_step == 0
    assert smaller.margin <= requested
    assert smaller.risk < maximum.risk and smaller.entry_fee < maximum.entry_fee
    assert smaller.entry_fee == smaller.entry * smaller.quantity * engine.config.risk.fee_rate
    assert not engine.account.positions
    result = engine.open_ticket(
        ticket, quote, AT, "smaller", smaller.quantity, requested, health=HEALTH
    )
    assert dec(result["position"]["quantity"]) == smaller.quantity


@pytest.mark.parametrize("amount", ["0", "-1", "10", "0.00001", "NaN", True])
def test_invalid_or_oversized_margin_never_rounds_up_or_opens(engine, ticket, quote, amount):
    with pytest.raises(ValueError):
        engine.preview_ticket(ticket, quote, AT, amount, health=HEALTH)
    assert not engine.account.positions and read_events(engine.config.state_path) == []


def test_confirm_cannot_grow_past_approved_quantity(engine, ticket, quote):
    maximum = engine.preview_ticket(ticket, quote, AT, health=HEALTH)
    with pytest.raises(ValueError, match="Размер вырос"):
        engine.open_ticket(ticket, quote, AT, "not-approved", maximum.quantity / 2, health=HEALTH)
    assert not engine.store.seen("ticket-approved:not-approved")
    assert not engine.account.positions


@pytest.mark.parametrize(
    "changes",
    [
        {"manual_only": False},
        {"strategy": "breakout"},
        {"side": "buy"},
        {"symbol": "UNKNOWN"},
        {"reference": "NaN"},
        {"stop": dec(101)},
        {"end_ms": AT - 30_001},
        {"end_ms": AT + 1},
    ],
)
def test_ticket_validation_is_independent_of_automatic_signals(engine, ticket, quote, changes):
    with pytest.raises(ValueError):
        engine.preview_ticket(replace(ticket, **changes), quote, AT, health=HEALTH)
    assert not engine.account.positions


@pytest.mark.parametrize(
    "changes",
    [
        {"timestamp_ms": AT - 5001},
        {"timestamp_ms": AT + 3001},
        {"symbol": "ETH"},
        {"bid": dec(99), "ask": dec(101)},
        {"bid": dec(101), "ask": dec("101.01")},
    ],
)
def test_ticket_quote_age_symbol_spread_and_original_reference(engine, ticket, quote, changes):
    with pytest.raises(ValueError):
        engine.preview_ticket(ticket, replace(quote, **changes), AT, health=HEALTH)


def test_ticket_can_confirm_after_indicator_signal_window_with_fresh_quote(engine, ticket, quote):
    at = AT + 25_000
    position = engine.preview_ticket(ticket, replace(quote, timestamp_ms=at), at, health=HEALTH)
    assert position.quantity > 0
    with pytest.raises(ValueError, match="устарела"):
        engine.preview_ticket(
            ticket, replace(quote, timestamp_ms=AT + 30_001), AT + 30_001, health=HEALTH
        )


@pytest.mark.parametrize("gate", ["global_pause", "health_pause", "kill", "risk", "offline"])
def test_open_ticket_respects_account_and_entry_controls(engine, ticket, quote, gate):
    health = dict(HEALTH)
    if gate == "global_pause":
        (engine.config.kill_file.parent / "ENTRY_PAUSE").touch()
    elif gate == "health_pause":
        health["entries_paused"] = True
    elif gate == "kill":
        engine.config.kill_file.touch()
    elif gate == "risk":
        engine.account.halted = "max_drawdown"
    else:
        health["connected"] = False
    with pytest.raises(ValueError):
        engine.preview_ticket(ticket, quote, AT, health=health)
    assert not engine.account.positions


def test_analysis_only_suppresses_auto_fill_but_emits_live_signal_and_allows_ticket(
    engine, ticket, signal, quote
):
    events = []
    engine.emit = events.append
    (engine.config.kill_file.parent / "AUTO_ENTRY_PAUSE").touch()
    engine.on_quote(quote, AT)
    engine.on_signal(signal, AT)
    assert not engine.account.positions
    assert events[0]["type"] == "signal" and events[0]["source_ready"] is True
    assert events[1]["reason"] == "automatic_entries_paused"
    preview = engine.preview_ticket(ticket, quote, AT, health=HEALTH)
    engine.open_ticket(ticket, quote, AT, "analysis-only-ticket", preview.quantity, health=HEALTH)
    assert ticket.symbol in engine.account.positions


@pytest.mark.parametrize("state", ["paused", "halted", "not_ready", "feed_down", "kill"])
def test_close_preview_and_confirm_work_when_new_entries_are_blocked(engine, ticket, quote, state):
    opened(engine, ticket, quote)
    health = dict(HEALTH)
    if state == "paused":
        (engine.config.kill_file.parent / "ENTRY_PAUSE").touch()
        health["entries_paused"] = True
    elif state == "halted":
        engine.account.halted = "max_drawdown"
    elif state == "not_ready":
        engine.ready = False
    elif state == "feed_down":
        health["connected"] = False
    else:
        engine.config.kill_file.touch()
    before = copy.deepcopy(engine.account)
    preview = engine.preview_position_action("close", "SOL", quote, AT, health=health)
    assert engine.account == before and "SOL" in engine.store.load().positions
    assert "estimated_pnl" in preview and "expected_position" in preview
    result = engine.confirm_position_action(
        "close", "SOL", quote, AT, "close-one", preview["expected_position"], health=health
    )
    assert result["ok"] and not engine.account.positions
    assert engine.store.seen("ticket-approved:close-one")
    with pytest.raises(ValueError, match="использовано"):
        engine.confirm_position_action(
            "close", "SOL", quote, AT, "close-one", preview["expected_position"], health=health
        )


def test_close_allows_wide_current_spread_but_rejects_stale_quote(engine, ticket, quote):
    opened(engine, ticket, quote)
    with pytest.raises(ValueError, match="свежей"):
        engine.preview_position_action("close", "SOL", replace(quote, timestamp_ms=AT - 5001), AT)
    wide = replace(quote, bid=dec(99), ask=dec(101))
    preview = engine.preview_position_action("close", "SOL", wide, AT)
    assert dec(preview["estimated_exit"]) < wide.bid


@pytest.mark.parametrize("changed", ["side", "opened_ms", "signal_key", "quantity", "stop"])
def test_close_confirm_never_targets_a_replaced_or_changed_position(engine, ticket, quote, changed):
    position = opened(engine, ticket, quote)
    preview = engine.preview_position_action("close", "SOL", quote, AT)
    values = {
        "side": "short",
        "opened_ms": AT + 1,
        "signal_key": "different",
        "quantity": position.quantity / 2,
        "stop": dec(99),
    }
    setattr(position, changed, values[changed])
    with pytest.raises(ValueError, match="Позиция изменилась"):
        engine.confirm_position_action(
            "close", "SOL", quote, AT, "stale-close", preview["expected_position"]
        )
    assert not engine.store.seen("ticket-approved:stale-close")
    assert "SOL" in engine.account.positions


def test_protection_tightens_risk_read_only_then_commits_once(engine, ticket, quote):
    old = opened(engine, ticket, quote)
    before = copy.deepcopy(engine.account)
    preview = engine.preview_position_action("protect", "SOL", quote, AT, stop="99")
    assert dec(preview["estimated_risk"]) < old.risk
    assert engine.account == before and engine.store.load() == before
    (engine.config.kill_file.parent / "ENTRY_PAUSE").touch()
    result = engine.confirm_position_action(
        "protect", "SOL", quote, AT, "protection", preview["expected_position"], stop="99"
    )
    assert result["ok"] and engine.account.positions["SOL"].stop == dec(99)
    assert engine.account.positions["SOL"].target == old.target
    assert engine.account.day_entries == 1
    with pytest.raises(ValueError, match="использовано"):
        engine.confirm_position_action(
            "protect", "SOL", quote, AT, "protection", preview["expected_position"], stop="99"
        )


@pytest.mark.parametrize(
    "levels", [{}, {"stop": "97"}, {"stop": "101"}, {"stop": "0"}, {"target": "100.01"}]
)
def test_protection_cannot_remove_sl_increase_risk_or_make_invalid_levels(
    engine, ticket, quote, levels
):
    opened(engine, ticket, quote)
    before = copy.deepcopy(engine.account)
    with pytest.raises(ValueError):
        engine.preview_position_action("protect", "SOL", quote, AT, **levels)
    assert engine.account == before


def test_short_protection_and_profit_lock_use_correct_side(engine, ticket, quote):
    ticket = replace(ticket, side="short", stop=dec(102), target=dec(95))
    opened(engine, ticket, quote)
    preview = engine.preview_position_action("protect", "SOL", quote, AT, stop="101")
    assert dec(preview["estimated_risk"]) < engine.account.positions["SOL"].risk
    profitable = Quote("SOL", AT, dec("97.995"), dec("98.005"))
    locked = engine.preview_position_action("protect", "SOL", profitable, AT, stop="99")
    assert dec(locked["estimated_risk"]) == 0


@pytest.mark.parametrize("action", ["open", "withdraw", ""])
def test_unknown_position_actions_do_not_mutate(engine, ticket, quote, action):
    opened(engine, ticket, quote)
    with pytest.raises(ValueError):
        engine.preview_position_action(action, "SOL", quote, AT)
    assert "SOL" in engine.account.positions


@pytest.mark.parametrize(
    ("method", "arguments", "expected_time_index"),
    [
        ("preview_ticket", ("signal", "quote", "0.5"), 2),
        ("open_ticket", ("signal", "quote", "click", "0.01", "0.5"), 2),
        ("preview_position_action", ("close", "SOL", "quote", None, None), 3),
        ("confirm_position_action", ("protect", "SOL", "quote", "click", {}, "99", "105"), 3),
    ],
)
def test_controller_ticket_and_position_controls_use_owning_loop_and_copied_health(
    lane,
    method,
    arguments,
    expected_time_index,
):
    controller, thread = lane
    calls = []

    def record(*args, **kwargs):
        calls.append((args, kwargs, threading.get_ident()))
        return {"ok": True}

    setattr(controller._engine, method, record)
    assert getattr(controller, method)(*arguments) == {"ok": True}
    args, kwargs, ident = calls[0]
    assert ident == thread.ident and args[expected_time_index] == 777
    assert kwargs["health"] == controller._snapshot["health"]
    kwargs["health"]["nested"].append(2)
    assert controller._snapshot["health"]["nested"] == [1]


def test_controller_automatic_pause_marker_is_separate_from_all_entries(tmp_path):
    controller = DesktopController.__new__(DesktopController)
    controller.data_dir = tmp_path
    events = []
    controller._event = events.append
    assert controller.set_auto_entries_paused(True) is True
    assert (tmp_path / "AUTO_ENTRY_PAUSE").exists()
    assert not (tmp_path / "ENTRY_PAUSE").exists()
    assert events[-1]["type"] == "automatic_entries_paused"
    assert controller.set_auto_entries_paused(False) is False
    assert not (tmp_path / "AUTO_ENTRY_PAUSE").exists()
