"""Bounded runtime dispatch and urgent owner stop, with no actual network."""

import copy
import threading
import time
from types import SimpleNamespace

import pytest
from test_telegram_exchange import Api, click, open_preview, say

from walt_breakout.telegram_control import TelegramControl


class DispatchApi(Api):
    def __init__(self):
        super().__init__([time.time()])
        self.block_preview = False
        self.block_state = False
        self.preview_entered, self.preview_release = threading.Event(), threading.Event()
        self.state_entered, self.state_release = threading.Event(), threading.Event()
        self.stopped, self.started = threading.Event(), threading.Event()
        self.previewed = threading.Event()
        self.paused = threading.Event()

    def exchange_preview(self, values):
        if self.block_preview:
            self.preview_entered.set()
            assert self.preview_release.wait(3)
        return super().exchange_preview(values)

    def get_state(self, after=0):
        if self.block_state and threading.current_thread().name == "telegram-commands":
            self.state_entered.set()
            assert self.state_release.wait(3)
        return super().get_state(after)

    def stop_autobot(self):
        self.stopped.set()
        return super().stop_autobot()

    def pause_entries(self, paused=True):
        self.calls.append(("pause", paused))
        self.paused.set()
        return {"ok": True, "message": "Новые входы приостановлены"}

    def autobot_preview(self):
        self.previewed.set()
        return super().autobot_preview()

    def start_autobot(self, preview_id):
        self.started.set()
        return super().start_autobot(preview_id)


@pytest.fixture
def desk(tmp_path):
    api = DispatchApi()
    control = TelegramControl(api, tmp_path)
    control._owner, control._token = 123, "fake-local-token"
    sent = []
    control._request = (
        lambda method, payload, **kwargs: sent.append((method, copy.deepcopy(payload))) or {}
    )
    fixture = SimpleNamespace(control=control, api=api, sent=sent, clock=[time.time()], ident=0)
    assert control._start_dispatcher()
    yield fixture
    control.shutdown()
    api.preview_release.set()
    api.state_release.set()
    for thread in control._dispatch_threads:
        thread.join(2)
    assert not any(thread.is_alive() for thread in control._dispatch_threads)


def update(desk, text, *, actor=123, age=0):
    desk.ident += 1
    return {
        "update_id": desk.ident,
        "message": {
            "date": int(time.time() - age),
            "chat": {"id": actor, "type": "private"},
            "from": {"id": actor, "is_bot": False},
            "text": text,
        },
    }


def callback_update(desk, action, *, actor=123, session=None):
    desk.ident += 1
    data = desk.control._button(action, action)["callback_data"]
    if session is not None:
        data = data.replace("d:" + desk.control._session + ":", "d:" + session + ":", 1)
    return {
        "update_id": desk.ident,
        "callback_query": {
            "id": "cb-" + str(desk.ident),
            "from": {"id": actor, "is_bot": False},
            "message": {"chat": {"id": actor, "type": "private"}},
            "data": data,
        },
    }


def wait_until(predicate, timeout=2):
    end = time.monotonic() + timeout
    tick = threading.Event()
    while not predicate() and time.monotonic() < end:
        tick.wait(0.01)
    assert predicate()


def blocked_preview(desk):
    say(desk, "/trade")
    click(desk, "Paper · виртуальные средства")
    say(desk, "SOL")
    click(desk, "Купить / Long")
    click(desk, "Рассчитать по риску")
    say(desk, "98")
    desk.api.block_preview = True
    assert desk.control._enqueue_update(update(desk, "105"))
    assert desk.api.preview_entered.wait(1)


@pytest.mark.parametrize("action,event", [("stop", "stopped"), ("pause", "paused")])
def test_urgent_owner_stop_bypasses_slow_preview_and_drops_queued_run(desk, action, event):
    blocked_preview(desk)
    assert desk.control._enqueue_update(update(desk, "/run"))
    old_session = desk.control._session
    assert desk.control._enqueue_update(update(desk, "/" + action))
    assert getattr(desk.api, event).wait(1)
    assert not desk.api.preview_release.is_set() and not desk.api.started.is_set()
    assert desk.control._session != old_session and desk.control._inbox.qsize() == 0
    desk.api.preview_release.set()
    wait_until(lambda: desk.control._urgent_done.is_set())
    assert not desk.api.started.is_set()
    assert not any(c[0] == "confirm" for c in desk.api.calls)
    assert ("cancel", "opaque-preview-handle") in desk.api.calls
    assert desk.control._draft is None


def test_foreign_stale_and_old_session_stop_cannot_interrupt_owner(desk):
    blocked_preview(desk)
    assert not desk.control._enqueue_update(update(desk, "/stop", actor=999))
    assert not desk.control._enqueue_update(update(desk, "/stop", age=121))
    assert not desk.control._enqueue_update(callback_update(desk, "stop", session="old"))
    assert not desk.api.stopped.is_set()


def test_stop_callback_runs_before_ack_even_if_telegram_ack_fails(desk):
    observations = []

    def failed_ack(method, payload, **kwargs):
        if method == "answerCallbackQuery":
            observations.append(desk.api.stopped.is_set())
            raise OSError("Telegram unavailable")
        return {}

    desk.control._request = failed_ack
    assert desk.control._enqueue_update(callback_update(desk, "stop"))
    assert desk.api.stopped.wait(1)
    wait_until(lambda: bool(observations))
    assert observations == [True]


def test_normal_callback_is_acknowledged_once_before_dispatch(desk):
    message = callback_update(desk, "run")
    assert desk.control._enqueue_update(message)
    assert desk.api.previewed.wait(1) and not desk.api.started.is_set()
    assert len([entry for entry in desk.sent if entry[0] == "answerCallbackQuery"]) == 1
    assert not desk.control._enqueue_update(message)
    assert len([entry for entry in desk.api.calls if entry[0] == "autobot_preview"]) == 1


def test_failed_normal_ack_does_not_admit_trade_or_start(desk):
    def failed_ack(method, payload, **kwargs):
        raise OSError("No acknowledgement")

    desk.control._request = failed_ack
    assert not desk.control._enqueue_update(callback_update(desk, "run"))
    assert not desk.api.started.is_set() and desk.control._inbox.empty()


def test_inbox_is_bounded_and_normal_commands_never_spawn_more_workers(desk):
    blocked_preview(desk)
    accepted = [desk.control._enqueue_update(update(desk, "/status")) for _ in range(20)]
    assert sum(accepted) == 16 and desk.control._inbox.qsize() == 16
    assert not desk.control._start_dispatcher()
    assert len(desk.control._dispatch_threads) == 2
    assert all(t.daemon and t.is_alive() for t in desk.control._dispatch_threads)
    assert desk.control._enqueue_update(update(desk, "/stop"))
    assert desk.api.stopped.wait(1)
    assert desk.control._inbox.empty()


def test_new_explicit_start_after_stop_waits_for_cleanup_then_runs_once(desk):
    blocked_preview(desk)
    assert desk.control._enqueue_update(update(desk, "/run"))
    assert desk.control._enqueue_update(update(desk, "/stop"))
    assert desk.api.stopped.wait(1)
    assert desk.control._enqueue_update(update(desk, "/run"))
    assert not desk.api.started.is_set()
    desk.api.preview_release.set()
    assert desk.api.previewed.wait(1) and not desk.api.started.is_set()
    wait_until(lambda: desk.control._run_preview is not None)
    assert desk.control._enqueue_update(
        callback_update(desk, "run-confirm:" + desk.control._run_preview["id"])
    )
    assert desk.api.started.wait(1)
    assert len([c for c in desk.api.calls if c[0] == "run"]) == 1


def test_queued_confirmation_before_stop_is_discarded(desk):
    open_preview(desk)
    draft = desk.control._draft["id"]
    desk.api.block_state = True
    assert desk.control._enqueue_update(update(desk, "/status"))
    assert desk.api.state_entered.wait(1)
    assert desk.control._enqueue_update(callback_update(desk, f"w:{draft}:confirm"))
    assert desk.control._enqueue_update(update(desk, "/stop"))
    assert desk.api.stopped.wait(1)
    desk.api.state_release.set()
    wait_until(lambda: desk.control._urgent_done.is_set())
    assert not any(c[0] == "confirm" for c in desk.api.calls)


def test_shutdown_does_not_wait_for_preview_and_suppresses_late_messages(desk):
    blocked_preview(desk)
    assert desk.control._enqueue_update(update(desk, "/run"))
    before = len(desk.sent)
    started = time.monotonic()
    desk.control.shutdown()
    assert time.monotonic() - started < 0.2
    assert desk.control._inbox.empty() and not desk.control._start_dispatcher()
    desk.api.preview_release.set()
    for thread in desk.control._dispatch_threads:
        thread.join(1)
    assert len(desk.sent) == before and not desk.api.started.is_set()
    assert ("cancel", "opaque-preview-handle") in desk.api.calls
    assert not desk.control._enqueue_update(update(desk, "/run"))
    assert desk.control._start_dispatcher()
    assert desk.control._enqueue_update(update(desk, "/run"))
    assert desk.api.previewed.wait(1) and not desk.api.started.is_set()
    wait_until(lambda: desk.control._run_preview is not None)
    assert desk.control._enqueue_update(
        callback_update(desk, "run-confirm:" + desk.control._run_preview["id"])
    )
    assert desk.api.started.wait(1)


def test_slow_notification_send_does_not_block_urgent_stop(desk):
    entered, release = threading.Event(), threading.Event()
    desk.control._state["running"] = True

    def slow_notification(method, payload, **kwargs):
        if method == "sendMessage" and "Позиция открыта" in payload.get("text", ""):
            entered.set()
            assert release.wait(2)
        return {}

    desk.control._request = slow_notification
    desk.control.notify({"type": "paper_open", "symbol": "SOL"})
    try:
        assert entered.wait(1)
        assert desk.control._enqueue_update(update(desk, "/stop"))
        assert desk.api.stopped.wait(1)
        assert not release.is_set()
    finally:
        release.set()
