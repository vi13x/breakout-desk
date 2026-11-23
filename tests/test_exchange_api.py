"""Terminal exchange integration, isolated configs and inert venue/market clients."""

import copy
import json
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_live_execution import TOKEN, Client, writes
from test_terminal_api import FakeMarket

from walt_breakout.desktop_core import DesktopController
from walt_breakout.live_execution import LiveExecution
from walt_breakout.terminal import TerminalApi

ROOT = Path(__file__).resolve().parents[1]


class LocalClient(Client):
    def __init__(self):
        super().__init__()
        self.connection_calls = []
        self._thread = None

    def snapshot(self):
        return {
            **super().snapshot(),
            "authorization_binding": "inert-exchange-api-verified-grant-0123456789",
        }

    def connect(self, trading=False):
        self.connection_calls.append(("connect", trading))
        return {"ok": True}

    def disconnect(self):
        self.connection_calls.append(("disconnect",))


@pytest.fixture
def api(tmp_path, monkeypatch):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    controller = DesktopController(tmp_path)
    client, market = LocalClient(), FakeMarket()
    live = LiveExecution(client, controller.data_dir, controller._config("guarded"))
    api = TerminalApi(controller=controller, market=market, walt=client, live=live)
    lifecycle = []

    def start(profile="guarded", telegram_enabled=False, token="", chat_id=""):
        lifecycle.append(("start", profile, telegram_enabled, token, chat_id))
        controller._snapshot.update(running=True, profile=profile, status="Данные подключены")
        return True

    def stop():
        lifecycle.append(("stop",))
        controller._snapshot.update(running=False, status="Остановлен")
        return True

    monkeypatch.setattr(controller, "start", start)
    monkeypatch.setattr(controller, "stop", stop)
    monkeypatch.setattr(live, "start_monitor", lambda: lifecycle.append(("monitor",)))
    api._test_client, api._test_lifecycle = client, lifecycle
    yield api
    api._shutdown()


def test_exchange_state_and_bootstrap_are_local_reads_without_venue_calls(api):
    state = api.get_state()
    assert state["exchange"]["capabilities"] == {
        "market_orders": True,
        "limit_orders": False,
        "leverage": 1,
    }
    assert state["exchange"]["positions"] == {"paper": [], "walt": []}
    assert state["exchange"]["orders"] == {}
    assert api.bootstrap()["state"]["exchange"]["funding_url"] == "https://t.me/walt"
    assert not api._test_client.calls and not api._test_client.connection_calls
    assert not api._market.calls and not api._test_lifecycle


def test_exchange_routes_delegate_without_implicit_followup_execution(api):
    calls = []
    api._exchange = SimpleNamespace(
        preview=lambda values: calls.append(("preview", copy.deepcopy(values)))
        or {
            "id": "local-handle",
            "mode": "paper",
            "kind": "open",
        },
        confirm=lambda ident: calls.append(("confirm", ident)) or {"ok": True},
        cancel=lambda ident: calls.append(("cancel", ident)) or {"ok": True},
        orders=lambda symbol: calls.append(("orders", symbol)) or {"symbol": symbol, "orders": []},
        clear=lambda: None,
    )
    values = {"mode": "paper", "action": "open", "symbol": "SOL", "side": "long"}
    preview = api.exchange_preview(values)
    assert preview["ok"] and preview["preview"]["id"] == "local-handle"
    assert calls == [("preview", values)]
    assert api.exchange_confirm("local-handle")["ok"]
    assert api.exchange_cancel("second-handle")["ok"]
    assert api.exchange_orders("ETH")["orders"] == []
    assert calls[1:] == [
        ("confirm", "local-handle"),
        ("cancel", "second-handle"),
        ("orders", "ETH"),
    ]
    assert not api._test_client.calls


@pytest.mark.parametrize(
    "method,arg,member",
    [
        ("exchange_preview", {}, "preview"),
        ("exchange_confirm", "id", "confirm"),
        ("exchange_cancel", "id", "cancel"),
        ("exchange_orders", "ETH", "orders"),
    ],
)
@pytest.mark.parametrize("error", [OSError, RuntimeError])
def test_transport_errors_are_safe_ui_messages(api, method, arg, member, error):
    def failed(_):
        raise error("private connection details and sensitive payload")

    api._exchange = SimpleNamespace(**{member: failed}, clear=lambda: None)
    result = getattr(api, method)(arg)
    assert result["ok"] is False
    assert "private connection" not in json.dumps(result)
    assert not api._test_client.calls


@pytest.mark.parametrize(
    "method,arg,member",
    [
        ("exchange_preview", {}, "preview"),
        ("exchange_confirm", "id", "confirm"),
    ],
)
def test_validation_errors_keep_actionable_reason_without_execution(api, method, arg, member):
    def failed(_):
        raise ValueError("Недостаточно доступного капитала")

    api._exchange = SimpleNamespace(**{member: failed}, clear=lambda: None)
    result = getattr(api, method)(arg)
    assert not result["ok"] and "капитала" in result["message"]
    assert not api._test_client.calls


def test_exchange_connect_only_requests_trade_oauth_and_read_monitor(api):
    api._test_client.trade = False
    response = api.exchange_connect()
    assert response["ok"]
    assert api._test_client.connection_calls == [("connect", True)]
    assert api._test_lifecycle == [("monitor",)]
    assert not api._live.snapshot()["enabled"] and not api._live.snapshot()["automatic"]
    assert not api._test_client.calls


def wait_for(predicate, timeout=2):
    end = time.monotonic() + timeout
    tick = threading.Event()
    while not predicate() and time.monotonic() < end:
        tick.wait(0.01)
    assert predicate()


def test_connected_trade_oauth_is_not_recreated(api):
    assert api.exchange_connect()["ok"]
    assert not api._test_client.connection_calls and not api._test_lifecycle
    assert not api._test_client.calls


@pytest.mark.parametrize("stop_during_upgrade", [False, True])
def test_readonly_oauth_handoff_is_serial_and_stop_cancels_trade_reconnect(
    api, stop_during_upgrade
):
    joined, release = threading.Event(), threading.Event()

    class ExistingReadOnly:
        alive = True

        def is_alive(self):
            return self.alive

        def join(self, timeout=None):
            joined.set()
            assert release.wait(2)
            self.alive = False

    api._test_client.trade = False
    api._test_client._thread = ExistingReadOnly()
    try:
        result = api.exchange_connect()
        assert result["ok"] and joined.wait(1)
        assert api._test_client.connection_calls == [("disconnect",)]
        assert api._autobot_lock.locked()
        assert not api._live.snapshot()["enabled"]
        if stop_during_upgrade:
            assert api.stop_autobot()["ok"]
    finally:
        release.set()
        wait_for(lambda: not api._autobot_lock.locked())
    expected = [("disconnect",)] if stop_during_upgrade else [("disconnect",), ("connect", True)]
    assert api._test_client.connection_calls == expected
    assert api._test_lifecycle.count(("monitor",)) == (0 if stop_during_upgrade else 1)
    assert not api._test_client.calls and not writes(api._test_client)


def test_funding_opens_official_walt_only_after_explicit_action(api, monkeypatch):
    opened = []
    monkeypatch.setattr(
        "walt_breakout.terminal.webbrowser.open", lambda url: opened.append(url) or True
    )
    api.get_state()
    api.bootstrap()
    assert not opened
    response = api.exchange_funding()
    assert opened == ["https://t.me/walt"]
    assert response["ok"] and response["url"] == opened[0]
    assert not api._test_client.calls


@pytest.mark.parametrize("raises", [False, True])
def test_funding_browser_failure_returns_link_and_safe_failure(api, monkeypatch, raises):
    def unavailable(url):
        if raises:
            raise OSError("private browser launch details")
        return False

    monkeypatch.setattr("walt_breakout.terminal.webbrowser.open", unavailable)
    result = api.exchange_funding()
    assert not result["ok"] and result["url"] == "https://t.me/walt"
    assert "private browser" not in json.dumps(result)
    assert not api._test_client.calls


def test_exchange_enable_walt_checks_readiness_and_arms_manual_only(api):
    response = api.exchange_enable("walt")
    assert response["ok"]
    names = [name for name, _ in api._test_client.calls]
    assert names[0] == "perps_readiness" and "balance_get" in names
    state = api._live.snapshot()
    assert state["enabled"] and not state["automatic"]
    assert (api._controller.data_dir / "AUTO_ENTRY_PAUSE").is_file()
    assert not (api._controller.data_dir / "ENTRY_PAUSE").exists()
    assert not api._test_lifecycle and not writes(api._test_client)
    assert not any(name.startswith("perps_prepare_") for name in names)


def test_exchange_enable_stops_at_unready_account_without_arming(api, monkeypatch):
    monkeypatch.setattr(api._live, "setup_account", lambda: {"ok": False, "issues": ["pending"]})
    response = api.exchange_enable()
    assert not response["ok"] and "30" in response["message"]
    assert not api._live.snapshot()["enabled"] and not api._test_client.calls


def test_stop_during_exchange_enable_readiness_cannot_rearm(api, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    results = []

    def readiness():
        entered.set()
        assert release.wait(2)
        return {"ok": True}

    monkeypatch.setattr(api._live, "setup_account", readiness)
    worker = threading.Thread(target=lambda: results.append(api.exchange_enable()))
    worker.start()
    try:
        assert entered.wait(1)
        assert not api.trading_settings()["editable"]
        assert not api.save_policy({"max_positions": 3})["ok"]
        assert api.stop_autobot()["ok"]
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    assert results and not results[0]["ok"]
    assert not api._live.snapshot()["enabled"] and not api._live.snapshot()["automatic"]
    assert not writes(api._test_client)


def test_enable_paper_starts_analysis_data_and_preserves_manual_entries(api):
    response = api.exchange_enable("paper")
    assert response["ok"]
    assert api._controller.get_snapshot()["running"]
    assert api._test_lifecycle == [("start", "pro", False, "", "")]
    assert (api._controller.data_dir / "AUTO_ENTRY_PAUSE").is_file()
    assert not (api._controller.data_dir / "ENTRY_PAUSE").exists()
    assert api._autobot_state["status"] == "analysis"
    assert not api._live.snapshot()["automatic"] and not api._test_client.calls


def test_start_analysis_is_idempotent_and_disables_existing_walt_auto(api):
    api._live._armed = api._live._automatic = True
    assert api.start_analysis()["ok"]
    assert api.start_analysis()["ok"]
    assert len([call for call in api._test_lifecycle if call[0] == "start"]) == 1
    assert not api._live.snapshot()["automatic"]
    assert not api._live.snapshot()["enabled"] and not writes(api._test_client)


def test_start_paper_promotes_running_analysis_without_new_account_or_worker(api):
    assert api.start_analysis()["ok"]
    account_before = copy.deepcopy(api._controller.get_snapshot()["account"])
    result = api.start_bot("pro", False)
    assert result["ok"]
    assert not (api._controller.data_dir / "AUTO_ENTRY_PAUSE").exists()
    assert not (api._controller.data_dir / "ENTRY_PAUSE").exists()
    assert api._controller.get_snapshot()["account"] == account_before
    assert len([call for call in api._test_lifecycle if call[0] == "start"]) == 1
    assert not api._test_client.calls


def test_running_different_paper_profile_is_not_silently_switched(api):
    api._controller._snapshot.update(running=True, profile="isolated")
    response = api.start_bot("pro", False)
    assert not response["ok"]
    assert api._controller.get_snapshot()["profile"] == "isolated"
    assert not api._test_lifecycle and not api._test_client.calls


@pytest.mark.parametrize("starter", ["start_analysis", "start_bot"])
def test_waiting_analysis_or_paper_start_cannot_restart_after_urgent_stop(
    api, monkeypatch, starter
):
    gate = threading.Lock()
    gate.acquire()
    entered, stopped = threading.Event(), threading.Event()
    original_disable = api._live.disable
    results = []

    class Lifecycle:
        def __enter__(self):
            if threading.current_thread().name == "blocked-start":
                entered.set()
            gate.acquire()

        def __exit__(self, *args):
            gate.release()

    def disable():
        result = original_disable()
        stopped.set()
        return result

    monkeypatch.setattr(api, "_lifecycle_lock", Lifecycle())
    monkeypatch.setattr(api._live, "disable", disable)
    start = threading.Thread(
        target=lambda: results.append(
            api.start_analysis() if starter == "start_analysis" else api.start_bot("pro", False)
        ),
        name="blocked-start",
    )
    stop = threading.Thread(target=api.stop_autobot, name="urgent-stop")
    start.start()
    try:
        assert entered.wait(1)
        stop.start()
        assert stopped.wait(1)
    finally:
        gate.release()
        start.join(2)
        if stop.ident is not None:
            stop.join(2)
    assert not start.is_alive() and not stop.is_alive()
    assert results and not results[0]["ok"]
    assert not api._controller.get_snapshot()["running"]
    assert not any(call[0] == "start" for call in api._test_lifecycle)
    assert not writes(api._test_client)


def put_local_previews(api):
    for service in (api._manual, api._exchange):
        service._pending["test-preview"] = {"broker_id": None}


@pytest.mark.parametrize("method", ["stop_bot", "stop_autobot"])
def test_stop_cancels_manual_and_exchange_previews_without_closing_positions(api, method):
    put_local_previews(api)
    api._controller._snapshot["running"] = True
    api._live._armed = api._live._automatic = method == "stop_autobot"
    result = getattr(api, method)()
    assert result["ok"]
    assert not api._manual._pending and not api._exchange._pending
    assert not api._controller.get_snapshot()["running"]
    assert not api._live.snapshot()["automatic"] and not writes(api._test_client)


def test_shutdown_publishes_stop_and_clears_previews_before_slow_telegram_shutdown(
    api, monkeypatch
):
    entered, release = threading.Event(), threading.Event()
    put_local_previews(api)
    api._live._armed = api._live._automatic = True
    api._controller._snapshot["running"] = True

    def blocked_shutdown():
        entered.set()
        assert release.wait(2)

    monkeypatch.setattr(api._remote, "shutdown", blocked_shutdown)
    thread = threading.Thread(target=api._shutdown)
    thread.start()
    try:
        assert entered.wait(1)
        assert not api._live.snapshot()["enabled"] and not api._live.snapshot()["automatic"]
        assert not api._controller.get_snapshot()["running"]
        assert not api._manual._pending and not api._exchange._pending
        assert not writes(api._test_client)
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive()


def test_explicit_orders_read_is_sanitized_and_polling_uses_cache(api):
    assert api.exchange_enable()["ok"]
    api._test_client.orders = [{"id": "order-1", "status": "filled", "confirmationToken": TOKEN}]
    response = api.exchange_orders("ETH")
    assert response["ok"] and response["orders"] == [{"id": "order-1", "status": "filled"}]
    assert TOKEN not in json.dumps(response)
    calls = len(api._test_client.calls)
    state = api.get_state()
    assert state["exchange"]["orders"]["ETH"]["rows"] == response["orders"]
    assert len(api._test_client.calls) == calls
    assert not writes(api._test_client)
