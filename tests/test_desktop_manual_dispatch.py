"""Synthetic loop ownership and at-most-once manual dispatch; no market/network IO."""

import asyncio
import logging
import threading
from dataclasses import replace

import pytest

from walt_breakout.desktop_core import DesktopController
from walt_breakout.models import Position, dec
from walt_breakout.runtime import run_bot


class InertEngine:
    def __init__(self):
        self.calls = []
        self.entered = threading.Event()
        self.release = None
        self.error = None
        self.position = Position(
            "SOL",
            "long",
            dec(".01"),
            dec("100"),
            dec("98"),
            dec("105"),
            dec("1"),
            dec(".02"),
            123,
            123,
            dec(".001"),
            "synthetic",
        )

    def _record(self, name, signal, at, health):
        self.calls.append((name, signal, at, health, threading.get_ident()))
        self.entered.set()
        if self.release is not None:
            assert self.release.wait(2)
        if self.error is not None:
            raise self.error

    def validate_manual_source(self, signal, at, health=None):
        self._record("validate", signal, at, health)

    def preview_manual(self, signal, quote, at, health=None):
        self._record("preview", signal, at, health)
        return self.position

    def open_manual(self, signal, quote, at, request_id, maximum_quantity, health=None):
        self._record("open", signal, at, health)
        return {"ok": True, "request_id": request_id, "quantity": maximum_quantity}


@pytest.fixture
def lane(monkeypatch):
    loop = asyncio.new_event_loop()
    started = threading.Event()

    def worker():
        asyncio.set_event_loop(loop)
        loop.call_soon(started.set)
        loop.run_forever()

    thread = threading.Thread(target=worker)
    thread.start()
    assert started.wait(2)
    # Deliberately bypass the settings/ledger constructor: these tests have no account.
    controller = DesktopController.__new__(DesktopController)
    controller._lock = threading.RLock()
    controller._loop = loop
    controller._engine = InertEngine()
    controller._stop_requested = False
    controller._snapshot = {"running": True, "health": {"connected": True, "nested": [1]}}
    monkeypatch.setattr("walt_breakout.desktop_core.now_ms", lambda: 777)
    try:
        yield controller, thread
    finally:
        if controller._engine is not None and controller._engine.release is not None:
            controller._engine.release.set()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(2)
        assert not thread.is_alive()
        loop.close()


def test_all_manual_calls_run_on_engine_thread_with_copied_health(lane, signal, quote):
    controller, thread = lane
    signal = replace(signal, manual_only=True)
    assert controller.validate_manual_source(signal) is None
    position = controller.preview_manual(signal, quote)
    result = controller.open_manual(signal, quote, "one-owner-click", dec(".01"))
    assert position == controller._engine.position and position is not controller._engine.position
    assert result == {"ok": True, "request_id": "one-owner-click", "quantity": dec(".01")}
    calls = controller._engine.calls
    assert [row[0] for row in calls] == ["validate", "preview", "open"]
    assert all(row[2] == 777 and row[4] == thread.ident for row in calls)
    assert calls[0][1] == signal and calls[0][1] is not signal
    calls[0][3]["nested"].append(2)
    assert controller._snapshot["health"]["nested"] == [1]


@pytest.mark.parametrize("state", ["stopped", "stopping", "missing_engine", "missing_loop"])
def test_manual_dispatch_rejects_inactive_engine(lane, signal, quote, state):
    controller, _ = lane
    if state == "stopped":
        controller._snapshot["running"] = False
    elif state == "stopping":
        controller._stop_requested = True
    elif state == "missing_engine":
        controller._engine = None
    else:
        controller._loop = None
    with pytest.raises(ValueError, match="запустите"):
        controller.preview_manual(signal, quote)


def test_dispatch_rechecks_health_when_queued_callback_runs(lane, signal, quote):
    controller, _ = lane
    blocker_entered, release = threading.Event(), threading.Event()

    def blocker():
        blocker_entered.set()
        assert release.wait(2)

    controller._loop.call_soon_threadsafe(blocker)
    assert blocker_entered.wait(2)
    result = []
    caller = threading.Thread(
        target=lambda: result.append(controller.preview_manual(signal, quote))
    )
    caller.start()
    with controller._lock:
        controller._snapshot["health"] = {"connected": False, "entries_paused": True}
    release.set()
    caller.join(2)
    assert not caller.is_alive() and len(result) == 1
    assert controller._engine.calls[0][3] == {"connected": False, "entries_paused": True}


def test_queued_timeout_cancels_call_before_it_can_execute(lane, signal, quote, monkeypatch):
    controller, _ = lane
    entered, release = threading.Event(), threading.Event()

    def blocker():
        entered.set()
        assert release.wait(2)

    controller._loop.call_soon_threadsafe(blocker)
    assert entered.wait(2)
    monkeypatch.setattr("walt_breakout.desktop_core.MANUAL_DISPATCH_TIMEOUT_SECONDS", 0.02)
    try:
        with pytest.raises(ValueError, match="отменена до запуска"):
            controller.open_manual(signal, quote, "only-once", dec(".01"))
    finally:
        release.set()
    flushed = threading.Event()
    controller._loop.call_soon_threadsafe(flushed.set)
    assert flushed.wait(2)
    assert controller._engine.calls == []


def test_running_timeout_is_uncertain_and_is_never_retried(lane, signal, quote, monkeypatch):
    controller, _ = lane
    engine = controller._engine
    engine.release = threading.Event()
    monkeypatch.setattr("walt_breakout.desktop_core.MANUAL_DISPATCH_TIMEOUT_SECONDS", 0.02)
    try:
        with pytest.raises(ValueError, match="не повторяйте"):
            controller.open_manual(signal, quote, "only-once", dec(".01"))
        assert engine.entered.is_set() and len(engine.calls) == 1
    finally:
        engine.release.set()
    flushed = threading.Event()
    controller._loop.call_soon_threadsafe(flushed.set)
    assert flushed.wait(2)
    assert len(engine.calls) == 1


def test_engine_value_error_is_preserved_and_other_errors_are_sanitized(lane, signal, quote):
    controller, _ = lane
    controller._engine.error = ValueError("Лимит риска")
    with pytest.raises(ValueError, match="Лимит риска"):
        controller.preview_manual(signal, quote)
    controller._engine.error = RuntimeError("private diagnostic")
    with pytest.raises(ValueError, match="Не удалось проверить") as caught:
        controller.preview_manual(signal, quote)
    assert "private diagnostic" not in str(caught.value)


def test_manual_call_from_same_loop_does_not_deadlock(lane, signal, quote):
    controller, _ = lane

    async def check():
        return controller.preview_manual(signal, quote)

    result = asyncio.run_coroutine_threadsafe(check(), controller._loop).result(2)
    assert result == controller._engine.position


@pytest.mark.parametrize("callback_failure", [False, True])
def test_runtime_handoff_is_cleared_before_store_close(cfg, monkeypatch, callback_failure):
    operations = []

    class OfflineFeed:
        def __init__(self, *args):
            pass

        async def run(self):
            await asyncio.Future()

        def health(self):
            return {"connected": False, "entries_ready": False, "message_age_seconds": None}

    from walt_breakout.store import Store

    original_close = Store.close

    def close(store):
        operations.append("close")
        original_close(store)

    def on_engine(engine):
        operations.append("clear" if engine is None else "publish")
        if engine is not None:
            assert operations == ["publish"]
            if callback_failure:
                raise ValueError("synthetic callback failure")

    monkeypatch.setattr("walt_breakout.runtime.HyperliquidFeed", OfflineFeed)
    monkeypatch.setattr(Store, "close", close)
    if callback_failure:
        with pytest.raises(ValueError, match="synthetic callback"):
            asyncio.run(
                run_bot(cfg, logging.getLogger("manual-test"), duration=0.01, on_engine=on_engine)
            )
    else:
        asyncio.run(
            run_bot(cfg, logging.getLogger("manual-test"), duration=0.01, on_engine=on_engine)
        )
    assert operations == ["publish", "clear", "close"]
