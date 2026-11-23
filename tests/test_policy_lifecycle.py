"""Concurrent UI lifecycle checks with inert venues and synthetic market data."""

import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import AT

from walt_breakout.executor_state import ExecutorState
from walt_breakout.live_execution import LiveBlocked
from walt_breakout.manual_execution import ManualExecution
from walt_breakout.models import Quote, dec, jsonable
from walt_breakout.terminal import TerminalApi
from walt_breakout.trading_settings import TradingSettingsStore


class Controller:
    def __init__(self, cfg):
        self.cfg = cfg
        self.running = False
        self.stopped = threading.Event()
        self.opens = []

    def get_snapshot(self):
        return {"running": self.running, "profile": "isolated"}

    def _config(self, profile):
        return self.cfg

    def stop(self):
        self.running = False
        self.stopped.set()
        return True

    def validate_manual_source(self, signal):
        if not self.running or self.stopped.is_set():
            raise ValueError("Сканер остановлен")

    def preview_manual(self, signal, quote):
        self.validate_manual_source(signal)
        return SimpleNamespace(
            margin=dec("1"),
            quantity=dec(".01"),
            entry=dec("100"),
            stop=signal.stop,
            target=signal.target,
            risk=dec(".02"),
        )

    def open_manual(self, *args, **kwargs):
        self.validate_manual_source(args[0])
        self.opens.append((args, kwargs))
        return {"ok": True}


class Venue:
    def __init__(self, cfg):
        self.config = cfg
        self.enabled = self.automatic = False
        self.disabled = threading.Event()
        self.enable_entered, self.enable_release = threading.Event(), threading.Event()
        self.enable_error = False
        self.generation = 0
        self.executes, self.previews, self.cancels = [], [], []

    def snapshot(self):
        return {"enabled": self.enabled, "automatic": self.automatic}

    def set_policy_context(self, context):
        self.policy_context = context

    def enable(self, acknowledgement):
        generation = self.generation
        self.enable_entered.set()
        assert self.enable_release.wait(2)
        if self.enable_error or self.generation != generation:
            raise LiveBlocked("Включение отменено")
        self.enabled = True
        return self.snapshot()

    def disable(self):
        self.enabled = self.automatic = False
        self.generation += 1
        self.disabled.set()
        return self.snapshot()

    def prepare_open(self, symbol, side, stop, target, **kwargs):
        if not self.enabled:
            raise LiveBlocked("Операции отключены")
        self.previews.append(symbol)
        return {
            "id": "inert-broker-preview",
            "amount": "1",
            "quantity": ".01",
            "reference": "100",
            "stop": stop,
            "target": target,
            "estimated_risk": ".02",
            "expires_ms": AT + 30_000,
            "warnings": [],
        }

    def execute(self, ident, **kwargs):
        self.executes.append((ident, kwargs))
        return {"ok": True}

    def cancel(self, ident):
        self.cancels.append(ident)


def inert_api(tmp_path, cfg, *, quote_provider=None):
    # No application constructor, account service, Telegram, OAuth or actual ledger.
    api = TerminalApi.__new__(TerminalApi)
    api._controller, api._live = Controller(cfg), Venue(cfg)
    api._trading_preferences = TradingSettingsStore(tmp_path / "preferences.json")
    api._controller.cfg = api._trading_preferences.apply(cfg)
    api._live.config = api._controller.cfg
    api._executor_state = ExecutorState(tmp_path / "executor-policy.json")
    api._start_approvals = {}
    api._active_grant = None
    api._closed = False
    api._autobot_lock = threading.Lock()
    api._lifecycle_lock = threading.Lock()
    api._autobot_cancel = threading.Event()
    api._autobot_state = {"status": "stopped"}
    api._walt = SimpleNamespace(
        snapshot=lambda: {
            "status": "connected",
            "authorization_binding": "inert-policy-lifecycle-verified-grant-0123456789",
        }
    )
    api._manual = ManualExecution(
        api._controller,
        api._live,
        clock_ms=lambda: AT + 2_000,
        quote_provider=quote_provider
        or (lambda *_: Quote("SOL", AT + 2_000, dec("100"), dec("100"))),
    )
    return api


@pytest.mark.parametrize("enable_error", [False, True])
def test_policy_save_is_blocked_during_manual_live_enable_and_lock_is_released(
    tmp_path, cfg, enable_error
):
    api = inert_api(tmp_path, cfg)
    api._live.enable_error = enable_error
    results = []
    worker = threading.Thread(
        target=lambda: results.append(api.live_action("enable", {"acknowledgement": "inert"}))
    )
    worker.start()
    try:
        assert api._live.enable_entered.wait(2)
        assert not api._live.enabled and not api._controller.running
        assert not api.trading_settings()["editable"]
        blocked = api.save_policy({"strategy_mode": "adaptive", "risk": {"max_positions": 4}})
        assert not blocked["ok"] and "Стоп" in blocked["message"]
        assert not api._trading_preferences.path.exists()
        assert api._live.config == api._controller.cfg
    finally:
        api._live.enable_release.set()
        worker.join(2)
    assert not worker.is_alive() and len(results) == 1
    assert results[0]["ok"] is not enable_error
    assert not api._autobot_lock.locked()
    if not enable_error:
        assert not api.save_policy({"strategy_mode": "adaptive"})["ok"]
        api.live_action("disable")
    saved = api.save_policy({"strategy_mode": "adaptive", "risk": {"max_positions": 4}})
    assert saved["ok"] and api._live.config.strategy.mode == "adaptive"
    assert api._live.config.risk.max_positions == 4
    assert not api._live.enabled and api._live.executes == []


@pytest.mark.parametrize("stop_method", ["stop_autobot", "stop_bot"])
@pytest.mark.parametrize("mode", ["paper", "walt"])
def test_stop_interrupts_before_waiting_for_slow_manual_preview(
    tmp_path, cfg, signal, stop_method, mode
):
    quote_entered, quote_release = threading.Event(), threading.Event()

    def slow_quote(*args):
        quote_entered.set()
        assert quote_release.wait(2)
        return Quote("SOL", AT + 2_000, dec("100"), dec("100"))

    api = inert_api(tmp_path, cfg, quote_provider=slow_quote)
    api._controller.running = True
    api._live.enabled = mode == "walt"
    signal = replace(signal, manual_only=True, quality=58)
    api._manual.offer_event(
        {"type": "manual_candidate", "source_ready": True, "signal": jsonable(signal)}
    )
    idea_id = api._manual.list()[0]["id"]
    preview_results, stop_results = [], []
    preview = threading.Thread(
        target=lambda: preview_results.append(api.manual_idea_preview(idea_id, mode))
    )
    stopper = threading.Thread(target=lambda: stop_results.append(getattr(api, stop_method)()))
    preview.start()
    try:
        assert quote_entered.wait(2)
        assert api._lifecycle_lock.locked()
        stopper.start()
        assert api._controller.stopped.wait(1)
        if stop_method == "stop_autobot":
            assert api._live.disabled.is_set()
            assert api._autobot_cancel.is_set()
        # The slow operation is still blocked; Stop has already published its
        # cancellation state rather than waiting to acquire the lifecycle lock.
        assert preview.is_alive() and stopper.is_alive()
    finally:
        quote_release.set()
        preview.join(2)
        if stopper.ident is not None:
            stopper.join(2)
    assert not preview.is_alive() and not stopper.is_alive()
    assert len(preview_results) == len(stop_results) == 1
    assert not preview_results[0]["ok"] and stop_results[0]["ok"]
    assert api._manual._pending == {} and api._manual.list() == []
    assert api._live.executes == [] and api._controller.opens == []
